'use strict';

// Co-host / multi-guest ("guest box") transitions, derived from the link-layer
// frames TikTok sends to every connected client in a room -- no paid endpoint,
// no privileged role. Two message classes carry them:
//
//   WebcastLinkLayerMessage          messageType 18 (LINKER_GROUP_CHANGE) is a
//                                    full roster of the anchor rooms sharing
//                                    the group channel, each with the person
//                                    linked on that channel. 9/12/6 are the
//                                    explicit leave/join/kick frames.
//   WebcastLinkMicLayoutStateMessage  seat occupancy for the multi-guest box.
//
// What is CONFIDENT and what is INFERRED was measured, not assumed: a live
// capture of room 7717882160681634591 (2026-12-10) produced four GROUP_CHANGE
// frames, one LINKER_CREATE, one LINKER_FINISH and one layout frame in six
// minutes, and the LINKER_FINISH arrived *four seconds after* a roster frame
// that still had both co-hosts linked -- i.e. FINISH fires for a channel being
// torn down while the session continues. So FINISH is never used as cohost_end.
//
//   confident  guest_join   LINKER_JOIN_DIRECT (12) names the joiner
//   confident  guest_leave  LINKER_LEAVE (9) / LINKER_KICK_OUT (6) name them
//   confident  cohost_start a roster frame that lists our room plus at least
//                           one other room
//   inferred   cohost_end   a later roster for the same group channel that no
//                           longer lists our room, or lists fewer than two
//   inferred   guest_join / guest_leave  a room added to / removed from an
//                           established roster, or a seat-occupancy change in
//                           a layout state. Both carry detail.inferred = true
//                           and the before/after occupancy.
//
// A frame that changes nothing emits nothing. Duplicate delivery (msgId seen
// before) emits nothing: the backend keys events on a uuid, so the daemon is
// the only place a reconnect replay can be stopped.

const LINK_LAYER = 'WebcastLinkLayerMessage';
const LINK_MIC_LAYOUT = 'WebcastLinkMicLayoutStateMessage';

// LinkLayerMessageType, proto v3 (node_modules/tiktok-live-proto v3.d.ts:3785).
const MT_CREATE = 1;
const MT_KICK_OUT = 6;
const MT_LEAVE = 9;
const MT_FINISH = 10;
const MT_JOIN_DIRECT = 12;
const MT_GROUP_CHANGE = 18;

const SEEN_LIMIT = 512;
// How long a roster-derived join/leave must hold before it is emitted. Link
// frames arrive in bursts, and a guest re-linking (or a stale roster) can show
// up for a second or two before the truthful roster lands; diffing every
// intermediate frame turns that into "joined, then instantly left" churn on
// stream. The 2026-12-10 capture showed two guests each appearing for ~2 s
// before disappearing, so 5 s clears that with margin while still reporting a
// real arrival promptly. Explicit protocol frames (join_direct/leave/kick_out)
// are not delayed: TikTok said them, so they are recorded as said.
const SETTLE_MS = 5000;
// The per-connection uid -> name map. Bounded so a long session cannot grow it
// without limit; eviction is insertion-order (oldest first). 5,000 covers a
// full co-host rotation several times over.
const NAME_LIMIT = 5000;
// Where a resolved name came from, in priority order. `roster` is the
// businessContent userInfos side channel, `frame` is any User object on the
// frame itself (or a name remembered earlier on this connection), `history` is
// the backend's own event/viewer history at read time, `none` means nothing
// derivable -- never a guess from an id and never the anchor's name.
const NAME_SOURCE_ROSTER = 'roster';
const NAME_SOURCE_FRAME = 'frame';
const NAME_SOURCE_NONE = 'none';

function str(value) {
  return value === null || value === undefined ? '' : String(value);
}

// A User-ish object carries a name when it has a nickname or a displayId. The
// id field on these structs is `userId` (proto v3); `uid` appears on a few
// business structs. Anything without an id or without a name is ignored, so a
// bare Player (roomId/userId only) never produces a name.
function nameFromUserObject(value) {
  if (!value || typeof value !== 'object') return null;
  const userId = str(value.userId) || str(value.uid);
  if (!userId) return null;
  const username = str(value.displayId) || null;
  const displayName = str(value.nickname) || null;
  if (!username && !displayName) return null;
  return { userId, username, displayName };
}

// The vendored shim hands over the DECODED message, and the simplifier has
// already flattened `common` into the top level of that same object (it mutates
// in place): `raw.common` is gone and `msgId` / `createTime` / `roomId` sit on
// the root. Accept both shapes, prefer the nested one when a caller passes a
// pristine proto object.
function envelope(raw) {
  const common = raw.common || raw || {};
  return {
    msgId: str(common.msgId) || null,
    createTime: str(common.createTime),
    roomId: str(common.roomId) || str(raw.channelId) || null,
  };
}

function firstLinkedUser(channelUser) {
  const all = (channelUser && channelUser.allUser) || {};
  const list = Array.isArray(all.linkedList) ? all.linkedList : [];
  const entry = list.find((item) => item && item.user && item.user.userId);
  return entry ? str(entry.user.userId) : '';
}

class LinkEventTracker {
  constructor(options = {}) {
    this._seen = new Set();
    this._seenOrder = [];
    this._seenLimit = options.seenLimit || SEEN_LIMIT;
    // Injectable clock and settle window: tests advance a fake clock instead of
    // sleeping, and production uses wall time with SETTLE_MS.
    this._now = typeof options.now === 'function' ? options.now : Date.now;
    this._settleMs = Number.isFinite(options.settleMs) && options.settleMs >= 0
      ? options.settleMs
      : SETTLE_MS;
    // The group channel our own room is currently hosted in, or null. This is
    // the LATEST OBSERVED session, kept so explicit frames can be attributed to
    // the right group. The settled baseline below is what diffing uses.
    this._ours = null;
    // The last COMMITTED co-host session: { group_id, people, roomIds, ownRoom,
    // snapshot }. Null means no session is confirmed yet. A roster change only
    // moves this when its settle window expires, so an intermediate roster
    // cannot invent joins/leaves.
    this._settled = null;
    // Participant key -> { kind: 'join'|'leave', since, raw, msgId, person,
    // before, after, newRoom, roomGone }. A pending change is emitted only if
    // it is still the observed state when its window expires; a revert cancels
    // it and counts one flap.
    this._pending = new Map();
    // A co-host start/end waiting out its own window. Same rule: forming then
    // reverting inside the window logs nothing.
    this._cohostPending = null;
    this._flapDay = new Date(this._now()).toISOString().slice(0, 10);
    // groupChannelId -> the highest contentVersion seen for it. Two channels can
    // be live at once for the same room (measured), so a roster from channel A
    // must never be diffed against a roster from channel B; and within one
    // channel, an older version is an out-of-order or replayed frame.
    this._versions = new Map();
    // channelId -> last seat occupancy read from a layout state
    this._seats = new Map();
    // userId -> { username, display_name, source }, learned from roster side
    // channels or any User object on a frame. This is the CONNECTION map: it
    // survives a reconnect (same as the rosters) so a replayed roster and a
    // bare join frame can still name someone, and is cleared only when the
    // stream itself changes.
    this._names = new Map();
    this.stats = { frames: 0, duplicates: 0, events: 0, flapped_today: 0 };
  }

  // A reconnect replays nothing on the wire, but the daemon re-subscribes and
  // TikTok re-sends the current ROSTER. Keeping the rosters is what stops that
  // from looking like a fresh cohost_start, so only the msgId memory is cleared.
  reset() {
    this._seen.clear();
    this._seenOrder.length = 0;
  }

  // A STREAM change is a different room and a different set of people: drop the
  // names, the rosters and the seat baselines too, or a uid seen in one stream
  // would name a stranger in the next. Reconnect keeps them (reset() above).
  resetStream() {
    this.reset();
    this._ours = null;
    this._settled = null;
    this._pending.clear();
    this._cohostPending = null;
    this._versions.clear();
    this._seats.clear();
    this._names.clear();
  }

  /**
   * @param {string} method wire method name
   * @param {object} raw    decoded proto v3 message
   * @returns {Array<object>} normalized event payloads (no stream_id; the
   *   connector stamps that, the timestamp and is_simulated)
   */
  handle(method, raw) {
    if (!raw || typeof raw !== 'object') return [];
    // Anything whose window already expired is emitted before this frame is
    // read, so a late frame can never delay a pending truth.
    const settled = this._settleDue(this._now());
    this.stats.frames += 1;
    const { msgId } = envelope(raw);
    if (msgId && this._remember(method + ':' + msgId) === false) {
      this.stats.duplicates += 1;
      return settled;
    }
    const events = [];
    try {
      if (method === LINK_LAYER) this._layerFrame(raw, msgId, events);
      else if (method === LINK_MIC_LAYOUT) this._layoutFrame(raw, msgId, events);
    } catch (err) {
      // A shape drift costs this frame only, like the shim's per-message guard.
      this.stats.last_error = err && err.message;
      return settled;
    }
    this.stats.events += events.length;
    return settled.concat(events);
  }

  // Emit (and record) every pending change whose settle window has expired.
  // Public so the connector can flush on a timer when no frame follows and so
  // a test can advance an injected clock instead of sleeping.
  flush(now) {
    return this._settleDue(typeof now === 'number' ? now : this._now());
  }

  // Absolute time (ms) at which the next pending change becomes emittable, or
  // null when nothing is pending. The connector arms one timer from this.
  nextDueAt() {
    let due = Infinity;
    if (this._cohostPending) due = Math.min(due, this._cohostPending.since + this._settleMs);
    for (const pending of this._pending.values()) {
      due = Math.min(due, pending.since + this._settleMs);
    }
    return due === Infinity ? null : due;
  }

  _settleDue(now) {
    const events = [];
    // Co-host first: a committed end closes the session, so participant churn
    // from the same observation must not outlive it as its own rows.
    const cohost = this._cohostPending;
    if (cohost && now - cohost.since >= this._settleMs) {
      this._cohostPending = null;
      if (cohost.kind === 'start') {
        const people = this._participants({ rooms: cohost.after.rooms }, cohost.ownRoom);
        const roomIds = new Set(cohost.after.rooms.map((room) => room.room_id));
        this._settled = {
          group_id: cohost.group_id,
          people,
          roomIds,
          ownRoom: cohost.ownRoom,
          snapshot: cohost.after,
        };
        events.push(
          this._event('cohost_start', cohost.raw, cohost.msgId, this._person(cohost.entry && cohost.entry.user_id), {
            link_group_id: cohost.group_id,
            room_id: cohost.ownRoom,
            linkmic_id: cohost.entry && cohost.entry.linkmic_id,
            body: { inferred: false, reason: 'roster', before: cohost.before, after: cohost.after },
          })
        );
      } else {
        this._pending.clear();
        this._settled = null;
        events.push(
          this._event('cohost_end', cohost.raw, cohost.msgId, this._person(cohost.personId), {
            link_group_id: cohost.group_id,
            room_id: cohost.ownRoom,
            linkmic_id: cohost.linkmic_id,
            body: { inferred: true, reason: cohost.reason, before: cohost.before, after: cohost.after },
          })
        );
      }
    }
    if (!this._settled) {
      this.stats.events += events.length;
      return events;
    }
    for (const [key, pending] of this._pending) {
      if (now - pending.since < this._settleMs) continue;
      this._pending.delete(key);
      const person = this._person(pending.person.user_id);
      if (pending.kind === 'join') {
        this._settled.people.set(key, pending.person);
        events.push(
          this._event('guest_join', pending.raw, pending.msgId, person, {
            link_group_id: this._settled.group_id,
            room_id: pending.person.room_id,
            linkmic_id: pending.person.linkmic_id,
            body: {
              inferred: true,
              reason: pending.newRoom ? 'a room joined the box' : 'a guest took a seat',
              before: pending.before,
              after: pending.after,
            },
          })
        );
      } else {
        this._settled.people.delete(key);
        events.push(
          this._event('guest_leave', pending.raw, pending.msgId, person, {
            link_group_id: this._settled.group_id,
            room_id: pending.person.room_id,
            linkmic_id: pending.person.linkmic_id,
            body: {
              inferred: true,
              reason: pending.roomGone ? 'a room left the box' : 'a guest left the seat',
              before: pending.before,
              after: pending.after,
            },
          })
        );
      }
    }
    this.stats.events += events.length;
    return events;
  }

  // A suppressed settle candidate: the state reverted inside the window, or a
  // group re-formed before it settled. Counted so silent suppression is
  // auditable in the status frame instead of looking like a lost event.
  _noteFlap(now) {
    const day = new Date(now).toISOString().slice(0, 10);
    if (day !== this._flapDay) {
      this._flapDay = day;
      this.stats.flapped_today = 0;
    }
    this.stats.flapped_today += 1;
  }

  _remember(key) {
    if (this._seen.has(key)) return false;
    this._seen.add(key);
    this._seenOrder.push(key);
    if (this._seenOrder.length > this._seenLimit) {
      this._seen.delete(this._seenOrder.shift());
    }
    return true;
  }

  _rememberName(userId, entry, source) {
    const id = str(userId);
    if (!id || !entry) return;
    const username = entry.username || null;
    const displayName = entry.displayName || null;
    if (!username && !displayName) return;
    const previous = this._names.get(id);
    // A roster entry is authoritative for this uid; a frame-level User object
    // or an older memory never overwrites it. A frame name still improves on a
    // memory that came from another frame (e.g. fills in the missing half).
    if (
      previous &&
      previous.source === NAME_SOURCE_ROSTER &&
      source !== NAME_SOURCE_ROSTER
    ) {
      return;
    }
    this._names.set(id, {
      username: username || (previous && previous.username) || null,
      display_name: displayName || (previous && previous.display_name) || null,
      source: source === NAME_SOURCE_ROSTER ? NAME_SOURCE_ROSTER : NAME_SOURCE_FRAME,
    });
    while (this._names.size > NAME_LIMIT) {
      const oldest = this._names.keys().next();
      if (oldest.done) break;
      this._names.delete(oldest.value);
    }
  }

  // Depth-bounded walk for "any User object on the same frame". It never keys a
  // name to a person from a different id: only objects that carry BOTH an id
  // and a nickname/displayId are learned, so the roster's userInfos map (keyed
  // by uid, values without a userId) is handled by the explicit branch below.
  _learnUserObjects(node, depth) {
    if (!node || typeof node !== 'object' || depth > 6) return;
    if (Array.isArray(node)) {
      for (const item of node) this._learnUserObjects(item, depth + 1);
      return;
    }
    const candidate = nameFromUserObject(node);
    if (candidate) {
      this._rememberName(candidate.userId, candidate, NAME_SOURCE_FRAME);
    }
    for (const key of Object.keys(node)) {
      if (key.startsWith('_') || key === 'userInfos') continue;
      const value = node[key];
      if (value && typeof value === 'object' && !Buffer.isBuffer(value)) {
        this._learnUserObjects(value, depth + 1);
      }
    }
  }

  _learnNames(raw) {
    // 1. The roster/cohost side channel: uid -> CohostUserInfo. Highest priority.
    const info =
      raw &&
      raw.businessContent &&
      raw.businessContent.cohostContent &&
      raw.businessContent.cohostContent.listChangeBizContent &&
      raw.businessContent.cohostContent.listChangeBizContent.userInfos;
    if (info && typeof info === 'object') {
      for (const [uid, value] of Object.entries(info)) {
        if (!uid || !value) continue;
        this._rememberName(
          uid,
          {
            username: str(value.displayId) || null,
            displayName: str(value.nickname) || null,
          },
          NAME_SOURCE_ROSTER
        );
      }
    }
    // 2/3. Any User object on this frame (a bare `user`, the linkmic list's
    // LinkLayerListUser.user, a joiner/leaver/owner), whatever its nesting.
    this._learnUserObjects(raw, 0);
  }

  _person(userId) {
    const id = str(userId);
    const known = id ? this._names.get(id) : null;
    return {
      user_id: id || null,
      username: (known && known.username) || '',
      display_name: (known && known.display_name) || null,
      name_source: (known && known.source) || NAME_SOURCE_NONE,
    };
  }

  _event(type, raw, msgId, person, detail) {
    return {
      event_type: type,
      create_time: envelope(raw).createTime,
      user_id: person.user_id || null,
      username: person.username || '',
      display_name: person.display_name || null,
      data: {
        method: LINK_LAYER,
        msg_id: msgId,
        message_type: typeof raw.messageType === 'number' ? raw.messageType : null,
        link_group_id: detail.link_group_id || null,
        scene: typeof raw.scene === 'number' ? raw.scene : null,
        linker_mode: typeof raw.linkerMode === 'number' ? raw.linkerMode : null,
        room_id: detail.room_id || null,
        linkmic_id: detail.linkmic_id || null,
        detail: detail.body || null,
        name_source: person.name_source || NAME_SOURCE_NONE,
      },
    };
  }

  _layerFrame(raw, msgId, events) {
    this._learnNames(raw);
    if (raw.groupChangeContent) this._groupChange(raw, msgId, events);
    if (raw.joinDirectContent) this._jointDirect(raw, msgId, events);
    if (raw.leaveContent) this._leave(raw, msgId, events);
    if (raw.kickOutContent) this._kickOut(raw, msgId, events);
  }

  _roster(channelUser, groupId) {
    const users = channelUser && Array.isArray(channelUser.user) ? channelUser.user : [];
    const rooms = [];
    const byRoom = new Map();
    for (const item of users) {
      if (!item || !item.channelId) continue;
      const all = (item && item.allUser) || {};
      const linked = Array.isArray(all.linkedList) ? all.linkedList : [];
      const users = linked
        .map((entry) => (entry && entry.user ? str(entry.user.userId) : ''))
        .filter(Boolean);
      const entry = {
        room_id: str(item.channelId),
        status: typeof item.status === 'number' ? item.status : null,
        type: typeof item.type === 'number' ? item.type : null,
        linkmic_id: str(item.groupLinkmicId) || null,
        user_id: users[0] || null,
        // Everyone on mic on this room's channel. A guest box is exactly a room
        // whose list holds more than its anchor (measured: up to 3), so this is
        // what a seat filling actually changes.
        users,
      };
      rooms.push(entry);
      byRoom.set(entry.room_id, entry);
    }
    return { group_id: str(groupId) || null, rooms, byRoom };
  }

  // Everyone on mic, keyed so a diff is by person, not by room. Our own room's
  // first linked user is the anchor (the stream we are watching) and is left
  // out: a host sitting in their own box is not a guest. Guests ON our channel
  // are kept, because that is the multi-guest box case.
  _participants(roster, ownRoom) {
    const map = new Map();
    for (const room of roster.rooms) {
      room.users.forEach((uid, index) => {
        if (room.room_id === ownRoom && index === 0) return;
        map.set(uid, { user_id: uid, room_id: room.room_id, linkmic_id: room.linkmic_id });
      });
      // A room whose entry carried no user id still exists: key it by room so a
      // seat that appears without a name is not silently dropped.
      if (!room.users.length) {
        map.set(`room:${room.room_id}`, {
          user_id: null,
          room_id: room.room_id,
          linkmic_id: room.linkmic_id,
        });
      }
    }
    return map;
  }

  _snapshot(roster, ownRoom) {
    const participants = this._participants(roster, ownRoom);
    return {
      occupancy: participants.size,
      group_id: roster.group_id,
      rooms: roster.rooms.map((room) => ({
        room_id: room.room_id,
        status: room.status,
        type: room.type,
        linkmic_id: room.linkmic_id,
        users: room.users,
      })),
    };
  }

  _groupChange(raw, msgId, events) {
    const content = raw.groupChangeContent || {};
    const channelUser = content.groupUser || {};
    const ownRoom = envelope(raw).roomId;
    const roster = this._roster(channelUser, channelUser.groupChannelId || raw.channelId);
    const groupId = roster.group_id;
    if (!groupId) return;

    // "Hosted" means OUR room is one of the rooms in a group with at least one
    // other room. TikTok re-issues a NEW groupChannelId when the box re-forms
    // (measured: nine distinct ids in fourteen minutes of one room), so the
    // session is tracked by our presence, not by the channel id -- otherwise
    // one continuous co-host session reports a start every time somebody swaps.
    const hosted = roster.byRoom.has(ownRoom) && roster.rooms.length >= 2;
    // Out-of-order / replayed roster for a channel already seen: the wire can
    // deliver an older version after a newer one, and diffing that would
    // report phantom arrivals and departures.
    const version = str(channelUser.contentVersion);
    if (version) {
      const last = this._versions.get(groupId);
      if (last && Number(last) >= Number(version)) return;
      this._versions.set(groupId, version);
    }
    const prev = this._ours;
    const before = prev ? prev.snapshot : { occupancy: 0, group_id: null, rooms: [] };
    const after = this._snapshot(roster, ownRoom);
    const entry = roster.byRoom.get(ownRoom) || null;

    if (!hosted) {
      // A roster that does not host us ends a session only when it is the group
      // we were in, or when it shows our room alone: a roster for some other
      // group says nothing about ours.
      const aboutOurs = roster.byRoom.has(ownRoom);
      const wasOurs = this._settled
        ? this._settled.group_id === groupId
        : prev
          ? prev.group_id === groupId
          : false;
      if (this._cohostPending && this._cohostPending.kind === 'start' && (wasOurs || aboutOurs)) {
        // The group started forming and fell apart inside the window: nothing
        // happened, so log nothing.
        this._cohostPending = null;
        this._noteFlap(this._now());
      } else if (this._settled && (wasOurs || aboutOurs)) {
        this._observeCohostEnd(raw, msgId, {
          group_id: this._settled.group_id,
          ownRoom,
          before: prev ? prev.snapshot : this._settled.snapshot,
          after,
          reason: wasOurs ? 'our room left the group' : 'group down to one room',
          personId: ((prev && prev.byRoom.get(ownRoom)) || {}).user_id,
          linkmic_id: ((prev && prev.byRoom.get(ownRoom)) || {}).linkmic_id,
        });
      }
      this._ours = null;
      return;
    }

    const session = { group_id: groupId, rooms: roster.rooms, byRoom: roster.byRoom, snapshot: after };
    const now = this._now();

    if (!this._settled) {
      // No confirmed session yet: hold the start until it has held a full
      // window, keeping the latest roster as the baseline it will commit.
      if (this._cohostPending && this._cohostPending.kind === 'start') {
        this._cohostPending.group_id = groupId;
        this._cohostPending.after = after;
        this._cohostPending.entry = entry;
      } else {
        this._cohostPending = {
          kind: 'start',
          since: now,
          raw,
          msgId,
          group_id: groupId,
          ownRoom,
          after,
          entry,
          before,
        };
      }
      this._ours = session;
      return;
    }

    // Room-level churn is only readable WITHIN one group channel: two channels
    // can be live for one room at the same time (measured), so comparing
    // rosters across them would invent departures that never happened. A new
    // channel simply re-baselines.
    if (this._settled.group_id !== groupId) {
      // A new channel while still hosted is a re-form, not a new session.
      // Re-baseline silently instead of reporting everyone left and rejoined.
      this._pending.clear();
      this._settled = {
        group_id: groupId,
        people: this._participants(roster, ownRoom),
        roomIds: new Set(roster.rooms.map((room) => room.room_id)),
        ownRoom,
        snapshot: after,
      };
      this._ours = session;
      return;
    }

    this._reconcileParticipants(now, raw, msgId, roster, ownRoom, after, before);
    this._ours = session;
  }

  _observeCohostEnd(raw, msgId, info) {
    if (this._cohostPending && this._cohostPending.kind === 'end') {
      // Still ended: keep the window running from the first observation but
      // carry the latest snapshot so occupancy reflects the settled state.
      this._cohostPending.after = info.after;
      return;
    }
    this._cohostPending = {
      kind: 'end',
      since: this._now(),
      raw,
      msgId,
      group_id: info.group_id,
      ownRoom: info.ownRoom,
      before: info.before,
      after: info.after,
      reason: info.reason,
      personId: info.personId,
      linkmic_id: info.linkmic_id,
    };
  }

  // Diff the observed roster against the last SETTLED one and turn each change
  // into a pending candidate. Nothing is emitted here; only _settleDue commits.
  _reconcileParticipants(now, raw, msgId, roster, ownRoom, after, before) {
    const settled = this._settled;
    const nowPeople = this._participants(roster, ownRoom);
    const roomIds = new Set(roster.rooms.map((room) => room.room_id));

    // 1. A pending change the wire has just contradicted is a flap: drop it and
    //    count it. A pending change that still holds keeps its window open and
    //    refreshes the snapshot it will carry when it commits.
    for (const [key, pending] of this._pending) {
      const present = nowPeople.has(key);
      if (pending.kind === 'join' && !present) {
        this._pending.delete(key);
        this._noteFlap(now);
        continue;
      }
      if (pending.kind === 'leave' && present) {
        this._pending.delete(key);
        this._noteFlap(now);
        continue;
      }
      if (present) {
        pending.person = nowPeople.get(key);
        pending.after = after;
      } else {
        pending.after = after;
      }
    }

    // 2. Open a candidate for every difference against the settled state.
    for (const [key, person] of nowPeople) {
      if (settled.people.has(key) || this._pending.has(key)) continue;
      this._pending.set(key, {
        kind: 'join',
        since: now,
        raw,
        msgId,
        person,
        newRoom: !settled.roomIds.has(person.room_id),
        before,
        after,
      });
    }
    for (const [key, person] of settled.people) {
      if (nowPeople.has(key) || this._pending.has(key)) continue;
      this._pending.set(key, {
        kind: 'leave',
        since: now,
        raw,
        msgId,
        person,
        roomGone: !roomIds.has(person.room_id),
        before,
        after,
      });
    }
  }

  _jointDirect(raw, msgId, events) {
    const content = raw.joinDirectContent || {};
    const joiner = content.joiner || {};
    const userId = str(joiner.user && joiner.user.userId);
    const groupId = this._onlyGroupId(raw);
    const roomId = str(joiner.user && joiner.user.roomId) || null;
    const linkmicId = str(joiner.linkmicId) || null;
    events.push(
      this._event('guest_join', raw, msgId, this._person(userId), {
        link_group_id: groupId,
        room_id: roomId,
        linkmic_id: linkmicId,
        body: { inferred: false, reason: 'join_direct' },
      })
    );
    this._noteExplicitJoin(userId, { room_id: roomId, linkmic_id: linkmicId });
  }

  _leave(raw, msgId, events) {
    const content = raw.leaveContent || {};
    const leaver = content.leaver || {};
    const userId = str(leaver.userId);
    events.push(
      this._event('guest_leave', raw, msgId, this._person(userId), {
        link_group_id: this._onlyGroupId(raw),
        room_id: str(leaver.roomId) || null,
        linkmic_id: null,
        body: { inferred: false, reason: 'leave' },
      })
    );
    this._noteExplicitLeave(userId);
  }

  _kickOut(raw, msgId, events) {
    const content = raw.kickOutContent || {};
    // LinkLayerMessageType's kick-out content names the kicked user in
    // `offliner` (proto v3 KickOutContent); `fromUserId` on the older struct is
    // the operator, so prefer the offliner when the frame has one.
    const offliner = content.offliner || {};
    const userId = str(offliner.userId) || '';
    events.push(
      this._event('guest_leave', raw, msgId, this._person(userId), {
        link_group_id: this._onlyGroupId(raw),
        room_id: str(offliner.roomId) || null,
        linkmic_id: null,
        body: {
          inferred: false,
          reason: 'kick_out',
          kickout_reason:
            typeof content.kickoutReason === 'number' ? content.kickoutReason : null,
        },
      })
    );
    this._noteExplicitLeave(userId);
  }

  // An explicit frame is the truth, not a candidate: fold it into the settled
  // baseline so the next roster diff neither re-emits it nor reports it as a
  // change. Any inferred candidate for the same person is superseded.
  _noteExplicitJoin(userId, seat) {
    const id = str(userId);
    if (!id || !this._settled) return;
    this._pending.delete(id);
    this._settled.people.set(id, {
      user_id: id,
      room_id: seat.room_id || null,
      linkmic_id: seat.linkmic_id || null,
    });
  }

  _noteExplicitLeave(userId) {
    const id = str(userId);
    if (!id) return;
    this._pending.delete(id);
    if (this._settled) this._settled.people.delete(id);
  }

  // A LinkLayer frame is about one channel: its own. When a group roster is
  // live for this channel, that is the best group id to attribute a bare
  // join/leave frame to.
  _onlyGroupId(raw) {
    return this._ours ? this._ours.group_id : null;
  }

  _layoutFrame(raw, msgId, events) {
    this._learnNames(raw);
    const spots = Array.isArray(raw.bizSpotList) && raw.bizSpotList.length
      ? raw.bizSpotList
      : Array.isArray(raw.spotList)
        ? raw.spotList
        : null;
    if (!spots) return;
    const occupied = spots.filter((spot) => {
      const identity = spot && spot.posIdentity;
      return Boolean(identity && str(identity.value));
    }).length;
    const channelId = str(raw.channelId) || envelope(raw).roomId || '';
    if (!channelId) return;
    const prev = this._seats.get(channelId);
    this._seats.set(channelId, occupied);
    // The first layout frame only establishes a baseline: without a previous
    // reading there is no transition to report and inventing one would be a
    // fabricated guest.
    if (prev === undefined || prev === occupied) return;
    const type = occupied > prev ? 'guest_join' : 'guest_leave';
    const body = {
      inferred: true,
      reason: 'layout_state seat occupancy',
      before: { occupancy: prev, rooms: [] },
      after: { occupancy: occupied, rooms: [] },
    };
    const event = this._event(type, raw, msgId, { user_id: null, username: '', display_name: null, name_source: NAME_SOURCE_NONE }, {
      link_group_id: null,
      room_id: channelId,
      linkmic_id: null,
      body,
    });
    event.data.method = LINK_MIC_LAYOUT;
    event.data.message_type = null;
    event.data.scene = typeof raw.scene === 'number' ? raw.scene : null;
    events.push(event);
  }
}

module.exports = {
  LinkEventTracker,
  SETTLE_MS,
  LINK_LAYER,
  LINK_MIC_LAYOUT,
  MT_CREATE,
  MT_KICK_OUT,
  MT_LEAVE,
  MT_FINISH,
  MT_JOIN_DIRECT,
  MT_GROUP_CHANGE,
};
