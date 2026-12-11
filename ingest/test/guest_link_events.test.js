// Co-host / guest-box events, driven through the VENDORED shim's own
// `processProtoMessageFetchResult`, exactly as a live socket delivers them.
//
// Why the vendored shim and not the upstream class: upstream's simplifier
// flattens one level and drops the nested roster/seat list, and upstream has no
// per-message guard, so a shape it does not know kills the rest of the batch.
// The shim is what the daemon actually runs, so a test that bypasses it proves
// nothing about production.
//
// The frames below are live-shaped: field names, enum values and nesting copied
// from a real capture of room 7717882160681634591 (2026-12-10), not invented.
//
//   node ingest/test/guest_link_events.test.js

'use strict';

const assert = require('node:assert');
const path = require('node:path');
const { pathToFileURL } = require('node:url');

const proto = require('tiktok-live-connector');
const {
  BusinessContent,
  ListChangeBizContent,
  CohostUserInfo,
  WebcastLinkLayerMessage,
  WebcastLinkMicLayoutStateMessage,
  CommonMessageData,
  GroupChangeContent,
  GroupChannelAllUser,
  GroupChannelUser,
  AllListUser,
  LinkLayerListUser,
  Player,
  LeaveContent,
  KickOutContent,
  JoinDirectContent,
  BizSpotInfo,
  PosIdentity,
} = proto;

const { TikTokConnector } = require(path.join(__dirname, '..', 'src', 'connector.js'));
const { AttemptBudget } = require(path.join(__dirname, '..', 'src', 'attempt_budget.js'));

const OWN_ROOM = '7717882160681634591';
const GROUP_ID = '7717901539343780629';
const OWN_UID = '7507917503109563434';

const results = [];
async function check(name, fn) {
  try {
    await fn();
    results.push({ name, ok: true });
    console.log(`ok   ${name}`);
  } catch (err) {
    results.push({ name, ok: false, err });
    console.log(`FAIL ${name}\n     ${err.message}`);
  }
}

// The generated encoders write every scalar they are given, so a partially
// populated object throws on int64. Decoding an empty buffer yields the complete
// default message, which is then patched with realistic values.
function protoMessage(fn, patch) {
  return Object.assign(fn.decode(new Uint8Array()), patch);
}

// A plausible "just arrived" createTime, so the connector's clock guard takes
// the wire value instead of substituting `now`.
// msgId is an int64 on the wire, so a real frame's id is a numeric string and
// the encoder refuses anything else. The counter keeps ids unique per frame.
let msgSeq = 0;
function mid(n) {
  msgSeq = Math.max(msgSeq, n);
  return String(7717901454753352000n + BigInt(n));
}

function recentCreateTime() {
  return String(Date.now() - 5000);
}

function common(method, msgId) {
  return protoMessage(CommonMessageData, {
    method,
    msgId,
    roomId: OWN_ROOM,
    createTime: recentCreateTime(),
  });
}

// One member of a group roster: a ROOM (channelId), the person linked on that
// room's channel, and the GroupStatus that room is in.
function channelUser({ roomId, userId, status = 3, type = 102, linkmicId = null, guests = [] }) {
  // guests: extra people on mic on this room's channel. The first entry is the
  // room's own anchor.
  const linked = [userId, ...guests].map((uid) =>
    protoMessage(LinkLayerListUser, {
      user: protoMessage(Player, { roomId, userId: uid }),
      linkmicId: `${roomId}_${uid}`,
    })
  );
  return protoMessage(GroupChannelUser, {
    channelId: roomId,
    status,
    type,
    allUser: protoMessage(AllListUser, { linkedList: linked }),
    joinTime: '1796963989924000000',
    linkedTime: status === 3 ? '1796963994689709436' : '0',
    groupLinkmicId: linkmicId || `${roomId}_group`,
  });
}

// WebcastLinkLayerMessage messageType 18: the server's own membership list for
// the group channel. `names` is the cohost userInfos side channel that carries
// nicknames (a roster entry only names the user by id).
let versionSeq = 0;
function groupChangeFrame({ msgId, rooms, names = {}, groupId = GROUP_ID, linkerMode = 2, version = null }) {
  const userInfos = {};
  for (const [uid, info] of Object.entries(names)) {
    // A real frame carries a full CohostUserInfo per user id; the side channel
    // is a protobuf map, so an encoded message (not a bare literal) is what
    // the encoder accepts.
    userInfos[uid] = protoMessage(CohostUserInfo, {
      displayId: info.displayId,
      nickname: info.nickname,
      userIdStr: uid,
    });
  }
  const message = protoMessage(WebcastLinkLayerMessage, {
    common: common('WebcastLinkLayerMessage', msgId),
    messageType: 18,
    channelId: OWN_ROOM,
    scene: 2,
    linkerMode,
    groupChangeContent: protoMessage(GroupChangeContent, {
      groupUser: protoMessage(GroupChannelAllUser, {
        groupChannelId: groupId,
        user: rooms,
        // The wire bumps contentVersion per roster; a stale one is dropped by
        // the tracker (out-of-order frames must not be diffed).
        contentVersion: version || String(1796963990000 + (versionSeq += 1)),
      }),
    }),
  });
  if (Object.keys(userInfos).length) {
    // overLength must be the string default or the encoder treats undefined as
    // a non-zero int64 and throws.
    message.businessContent = protoMessage(BusinessContent, {
      cohostContent: {
        listChangeBizContent: protoMessage(ListChangeBizContent, { userInfos }),
      },
    });
  }
  return message;
}

function joinDirectFrame({ msgId, userId = '7042445229277840389', roomId = '7717888826462522126' }) {
  const joiner = protoMessage(LinkLayerListUser, {
    user: protoMessage(Player, { roomId, userId }),
    linkmicId: `${roomId}_${userId}`,
  });
  return protoMessage(WebcastLinkLayerMessage, {
    common: common('WebcastLinkLayerMessage', msgId),
    messageType: 12,
    channelId: OWN_ROOM,
    scene: 2,
    linkerMode: 2,
    joinDirectContent: protoMessage(JoinDirectContent, { joiner }),
  });
}

function leaveFrame({ msgId, userId = '7042445229277840389', roomId = '7717888826462522126' }) {
  return protoMessage(WebcastLinkLayerMessage, {
    common: common('WebcastLinkLayerMessage', msgId),
    messageType: 9,
    channelId: OWN_ROOM,
    scene: 2,
    linkerMode: 2,
    leaveContent: protoMessage(LeaveContent, {
      leaver: protoMessage(Player, { roomId, userId }),
      leaveReason: '1',
    }),
  });
}

function kickOutFrame({ msgId, userId = '7042445229277840389', reason = 4 }) {
  return protoMessage(WebcastLinkLayerMessage, {
    common: common('WebcastLinkLayerMessage', msgId),
    messageType: 6,
    channelId: OWN_ROOM,
    scene: 2,
    linkerMode: 2,
    kickOutContent: protoMessage(KickOutContent, {
      offliner: protoMessage(Player, { roomId: OWN_ROOM, userId }),
      kickoutReason: reason,
    }),
  });
}

// messageType 10 LINKER_FINISH. In the live capture this arrived four seconds
// AFTER a roster that still had both co-hosts linked, and the session went on.
// It must therefore never be read as cohost_end.
function finishFrame({ msgId }) {
  return protoMessage(WebcastLinkLayerMessage, {
    common: common('WebcastLinkLayerMessage', msgId),
    messageType: 10,
    channelId: OWN_ROOM,
    scene: 4,
    linkerMode: 2,
    finishContent: { owner: protoMessage(Player, { roomId: OWN_ROOM, userId: OWN_UID }), finishReason: '10013' },
  });
}

function layoutFrame({ msgId, occupied }) {
  const spots = [];
  for (let index = 0; index < occupied; index += 1) {
    spots.push(protoMessage(BizSpotInfo, {
      spotId: index + 1,
      posIdentity: protoMessage(PosIdentity, {
        type: 1,
        value: `${OWN_ROOM}_guest${index}_0`,
      }),
    }));
  }
  return protoMessage(WebcastLinkMicLayoutStateMessage, {
    common: common('WebcastLinkMicLayoutStateMessage', msgId),
    channelId: OWN_ROOM,
    scene: 4,
    bizSpotList: spots,
  });
}

// Builds a connector whose TikTok connection is the VENDORED shim, with only
// `connect()` stubbed so nothing touches the network or the signer budget.
async function withLinkPath(fn) {
  const shim = await import(pathToFileURL(path.join(__dirname, '..', 'vendor', 'tiktok-live-connector-legacy.mjs')).href);
  const frames = [];
  // Roster-derived joins/leaves are settled over a window now. Drive a fake
  // clock, never a real sleep: each push advances past the window and drains
  // the tracker, so a frame's observed change is asserted as settled. The
  // flap behaviour itself is exercised directly in link_settle.test.js.
  let clockMs = 0;
  const connector = new TikTokConnector({
    streamerHandle: 'someone',
    backendWsUrl: 'ws://127.0.0.1:8980/ingest',
    streamId: 'stream-a',
    attemptBudget: new AttemptBudget({ cap: 100 }),
    sharedSocket: { send: (frame) => frames.push(frame) },
    now: () => clockMs,
  });

  class OfflinePushConnection extends shim.WebcastPushConnection {
    connect() {
      return Promise.resolve({ roomId: OWN_ROOM });
    }
  }
  connector.WebcastPushConnection = OfflinePushConnection;

  connector.initTikTokConnection();
  await new Promise((resolve) => setImmediate(resolve));

  const push = (message, method) => {
    const payload = Buffer.from((method === 'WebcastLinkLayerMessage' ? WebcastLinkLayerMessage : WebcastLinkMicLayoutStateMessage).encode(message).finish());
    connector.tiktokLive.processProtoMessageFetchResult({
      messages: [
        {
          method,
          payload,
          decodedData: {
            type: method,
            data: (method === 'WebcastLinkLayerMessage' ? WebcastLinkLayerMessage : WebcastLinkMicLayoutStateMessage).decode(payload),
          },
        },
      ],
    });
    clockMs += 5000;
    connector.flushLinkEvents();
  };

  try {
    return await fn({ connector, frames, push });
  } finally {
    connector._stopped = true;
    connector.tiktokLive.removeAllListeners();
  }
}

const LAYER = 'WebcastLinkLayerMessage';
const LAYOUT = 'WebcastLinkMicLayoutStateMessage';

const OWN = channelUser({ roomId: OWN_ROOM, userId: OWN_UID, status: 1, type: 102 });
const PEER = channelUser({ roomId: '7717861137420765973', userId: '7171007044350362650', status: 3, type: 104 });
const THIRD = channelUser({ roomId: '7717888826462522126', userId: '7042445229277840389', status: 1, type: 102 });

(async () => {
  // -- confident: a two-room roster is a running co-host session ---------------
  await check('two-room roster emits one confident cohost_start for our own room', async () => {
    await withLinkPath(async ({ frames, push }) => {
      push(groupChangeFrame({ msgId: mid(1), rooms: [OWN, PEER], names: { [OWN_UID]: { displayId: 'tian19980907', nickname: 'Cream puff' } } }), LAYER);

      assert.strictEqual(frames.length, 1, 'exactly one event');
      const frame = frames[0];
      assert.strictEqual(frame.event_type, 'cohost_start');
      assert.strictEqual(frame.stream_id, 'stream-a');
      assert.strictEqual(frame.is_simulated, false);
      assert.strictEqual(frame.user_id, OWN_UID);
      assert.strictEqual(frame.username, 'tian19980907');
      assert.strictEqual(frame.display_name, 'Cream puff');
      assert.ok(Math.abs(frame.timestamp - Date.now() / 1000) < 60, 'timestamp comes from createTime');
      assert.strictEqual(frame.data.link_group_id, GROUP_ID);
      assert.strictEqual(frame.data.msg_id, mid(1));
      assert.strictEqual(frame.data.method, LAYER);
      assert.strictEqual(frame.data.message_type, 18);
      assert.strictEqual(frame.data.detail.inferred, false);
      // occupancy counts people on mic, our own anchor excluded.
      assert.strictEqual(frame.data.detail.after.occupancy, 1);
      assert.strictEqual(frame.data.detail.before.occupancy, 0);
      assert.strictEqual(frame.data.detail.after.rooms.length, 2);
    });
  });

  // -- inferred: a room added to a running roster ------------------------------
  await check('a room added to a running roster emits exactly one inferred guest_join', async () => {
    await withLinkPath(async ({ frames, push }) => {
      push(groupChangeFrame({ msgId: mid(1), rooms: [OWN, PEER] }), LAYER);
      push(groupChangeFrame({ msgId: mid(2), rooms: [OWN, PEER, THIRD] }), LAYER);

      assert.strictEqual(frames.length, 2, 'cohost_start then guest_join, nothing else');
      const join = frames[1];
      assert.strictEqual(join.event_type, 'guest_join');
      assert.strictEqual(join.user_id, '7042445229277840389');
      assert.strictEqual(join.data.room_id, '7717888826462522126');
      assert.strictEqual(join.data.detail.inferred, true);
      assert.strictEqual(join.data.detail.reason, 'a room joined the box');
      assert.strictEqual(join.data.detail.before.occupancy, 1);
      assert.strictEqual(join.data.detail.after.occupancy, 2);
      assert.deepStrictEqual(
        join.data.detail.after.rooms.map((room) => room.room_id).sort(),
        [OWN_ROOM, '7717861137420765973', '7717888826462522126'].sort()
      );
    });
  });

  await check('a room removed from a running roster emits exactly one inferred guest_leave', async () => {
    await withLinkPath(async ({ frames, push }) => {
      push(groupChangeFrame({ msgId: mid(1), rooms: [OWN, PEER] }), LAYER);
      push(groupChangeFrame({ msgId: mid(2), rooms: [OWN, PEER, THIRD] }), LAYER);
      push(groupChangeFrame({ msgId: mid(3), rooms: [OWN, PEER] }), LAYER);

      const leaves = frames.filter((frame) => frame.event_type === 'guest_leave');
      assert.strictEqual(leaves.length, 1);
      assert.strictEqual(leaves[0].user_id, '7042445229277840389');
      assert.strictEqual(leaves[0].data.detail.inferred, true);
      assert.strictEqual(leaves[0].data.detail.reason, 'a room left the box');
      assert.strictEqual(leaves[0].data.detail.before.occupancy, 2);
      assert.strictEqual(leaves[0].data.detail.after.occupancy, 1);
    });
  });

  await check('a guest taking a seat on an existing channel emits one inferred guest_join', async () => {
    await withLinkPath(async ({ frames, push }) => {
      const ownWithGuest = channelUser({
        roomId: OWN_ROOM,
        userId: OWN_UID,
        status: 3,
        type: 102,
        guests: ['7042445229277840389'],
      });
      push(groupChangeFrame({ msgId: mid(41), rooms: [OWN, PEER] }), LAYER);
      push(groupChangeFrame({ msgId: mid(42), rooms: [ownWithGuest, PEER] }), LAYER);

      assert.strictEqual(frames.length, 2, 'cohost_start then the seat filling');
      const join = frames[1];
      assert.strictEqual(join.event_type, 'guest_join');
      assert.strictEqual(join.user_id, '7042445229277840389');
      assert.strictEqual(join.data.room_id, OWN_ROOM, 'the seat is on our own channel');
      assert.strictEqual(join.data.detail.inferred, true);
      assert.strictEqual(join.data.detail.reason, 'a guest took a seat');
      assert.strictEqual(join.data.detail.before.occupancy, 1);
      assert.strictEqual(join.data.detail.after.occupancy, 2);
      // The anchor is never reported as a guest, however the roster is read.
      assert.ok(frames.every((frame) => frame.user_id !== OWN_UID || frame.event_type !== 'guest_join'));
    });
  });

  await check('a guest leaving a seat on an existing channel emits one inferred guest_leave', async () => {
    await withLinkPath(async ({ frames, push }) => {
      const ownWithGuest = channelUser({
        roomId: OWN_ROOM,
        userId: OWN_UID,
        status: 3,
        type: 102,
        guests: ['7042445229277840389'],
      });
      push(groupChangeFrame({ msgId: mid(43), rooms: [ownWithGuest, PEER] }), LAYER);
      push(groupChangeFrame({ msgId: mid(44), rooms: [OWN, PEER] }), LAYER);

      const leaves = frames.filter((frame) => frame.event_type === 'guest_leave');
      assert.strictEqual(leaves.length, 1);
      assert.strictEqual(leaves[0].user_id, '7042445229277840389');
      assert.strictEqual(leaves[0].data.detail.reason, 'a guest left the seat');
    });
  });

  // -- inferred: our own room leaving ends the session ------------------------
  await check('our room dropping out of the roster emits one inferred cohost_end', async () => {
    await withLinkPath(async ({ frames, push }) => {
      push(groupChangeFrame({ msgId: mid(1), rooms: [OWN, PEER] }), LAYER);
      push(groupChangeFrame({ msgId: mid(2), rooms: [PEER] }), LAYER);

      const ends = frames.filter((frame) => frame.event_type === 'cohost_end');
      assert.strictEqual(ends.length, 1);
      assert.strictEqual(ends[0].data.detail.inferred, true);
      assert.strictEqual(ends[0].data.detail.reason, 'our room left the group');
      assert.strictEqual(ends[0].data.detail.before.occupancy, 1);
      // The peer is still on mic after we leave: one participant, not zero.
      assert.strictEqual(ends[0].data.detail.after.occupancy, 1);
      assert.strictEqual(ends[0].data.detail.after.rooms.length, 1);
    });
  });

  // -- the box re-forms: a new group id is not a new session -------------------
  await check('a change of groupChannelId while still hosted is not a second cohost_start', async () => {
    await withLinkPath(async ({ frames, push }) => {
      push(groupChangeFrame({ msgId: mid(31), rooms: [OWN, PEER] }), LAYER);
      push(groupChangeFrame({ msgId: mid(32), rooms: [OWN, THIRD], groupId: '7717903819090266910' }), LAYER);

      const starts = frames.filter((frame) => frame.event_type === 'cohost_start');
      assert.strictEqual(starts.length, 1, 'one session, one start');
      // Two group channels can be live for the same room at once, so a roster
      // from another channel is a NEW BASELINE, not a diff: emitting "three
      // people left" there would be an invention.
      assert.strictEqual(frames.length, 1, 'no guest churn across a channel change');
    });
  });

  await check('a roster for a group we are not in neither starts nor ends our session', async () => {
    await withLinkPath(async ({ frames, push }) => {
      push(groupChangeFrame({ msgId: mid(33), rooms: [OWN, PEER] }), LAYER);
      // Somebody else's box, observed from our room.
      push(groupChangeFrame({ msgId: mid(34), rooms: [THIRD, PEER], groupId: '7717903889211296526' }), LAYER);

      const starts = frames.filter((frame) => frame.event_type === 'cohost_start');
      const ends = frames.filter((frame) => frame.event_type === 'cohost_end');
      assert.strictEqual(starts.length, 1);
      assert.strictEqual(ends.length, 0);
    });
  });

  // -- confident: the explicit join / leave / kick frames ---------------------
  await check('LINKER_JOIN_DIRECT emits one confident guest_join naming the joiner', async () => {
    await withLinkPath(async ({ frames, push }) => {
      push(joinDirectFrame({ msgId: mid(11) }), LAYER);

      assert.strictEqual(frames.length, 1);
      assert.strictEqual(frames[0].event_type, 'guest_join');
      assert.strictEqual(frames[0].user_id, '7042445229277840389');
      assert.strictEqual(frames[0].data.room_id, '7717888826462522126');
      assert.strictEqual(frames[0].data.detail.inferred, false);
      assert.strictEqual(frames[0].data.detail.reason, 'join_direct');
      assert.strictEqual(frames[0].data.message_type, 12);
    });
  });

  await check('LINKER_LEAVE emits one confident guest_leave naming the leaver', async () => {
    await withLinkPath(async ({ frames, push }) => {
      push(leaveFrame({ msgId: mid(12) }), LAYER);

      assert.strictEqual(frames.length, 1);
      assert.strictEqual(frames[0].event_type, 'guest_leave');
      assert.strictEqual(frames[0].user_id, '7042445229277840389');
      assert.strictEqual(frames[0].data.detail.inferred, false);
      assert.strictEqual(frames[0].data.detail.reason, 'leave');
      assert.strictEqual(frames[0].data.message_type, 9);
    });
  });

  await check('LINKER_KICK_OUT emits one confident guest_leave carrying the reason', async () => {
    await withLinkPath(async ({ frames, push }) => {
      push(kickOutFrame({ msgId: mid(13), reason: 4 }), LAYER);

      assert.strictEqual(frames.length, 1);
      assert.strictEqual(frames[0].event_type, 'guest_leave');
      assert.strictEqual(frames[0].user_id, '7042445229277840389');
      assert.strictEqual(frames[0].data.detail.inferred, false);
      assert.strictEqual(frames[0].data.detail.reason, 'kick_out');
      assert.strictEqual(frames[0].data.detail.kickout_reason, 4);
    });
  });

  // -- no transition, no event ------------------------------------------------
  await check('an unchanged roster emits nothing', async () => {
    await withLinkPath(async ({ frames, push }) => {
      push(groupChangeFrame({ msgId: mid(1), rooms: [OWN, PEER] }), LAYER);
      push(groupChangeFrame({ msgId: mid(2), rooms: [OWN, PEER] }), LAYER);
      push(groupChangeFrame({ msgId: mid(3), rooms: [OWN, PEER] }), LAYER);

      assert.strictEqual(frames.length, 1, 'only the initial cohost_start');
      assert.strictEqual(frames[0].event_type, 'cohost_start');
    });
  });

  await check('a lone-room roster (nobody else in the box) emits nothing', async () => {
    await withLinkPath(async ({ frames, push }) => {
      push(groupChangeFrame({ msgId: mid(1), rooms: [OWN] }), LAYER);
      assert.strictEqual(frames.length, 0);
    });
  });

  await check('LINKER_FINISH alone emits no cohost_end (measured mid-session in the live room)', async () => {
    await withLinkPath(async ({ frames, push }) => {
      push(finishFrame({ msgId: mid(14) }), LAYER);
      assert.strictEqual(frames.length, 0);
    });
  });

  // -- dedupe -----------------------------------------------------------------
  await check('the same frame replayed emits one event, not two', async () => {
    await withLinkPath(async ({ frames, push }) => {
      const frame = groupChangeFrame({ msgId: mid(15), rooms: [OWN, PEER] });
      push(frame, LAYER);
      push(frame, LAYER);
      push(frame, LAYER);

      assert.strictEqual(frames.length, 1, 'msgId dedupe must hold across replays');
      assert.strictEqual(frames[0].event_type, 'cohost_start');
    });
  });

  // -- layout-state seat occupancy -------------------------------------------
  await check('the first layout frame is a baseline and emits nothing', async () => {
    await withLinkPath(async ({ frames, push }) => {
      push(layoutFrame({ msgId: mid(21), occupied: 1 }), LAYOUT);
      assert.strictEqual(frames.length, 0);
    });
  });

  await check('a seat filling in the layout state emits one inferred guest_join with before/after', async () => {
    await withLinkPath(async ({ frames, push }) => {
      push(layoutFrame({ msgId: mid(21), occupied: 1 }), LAYOUT);
      push(layoutFrame({ msgId: mid(22), occupied: 3 }), LAYOUT);

      assert.strictEqual(frames.length, 1);
      const frame = frames[0];
      assert.strictEqual(frame.event_type, 'guest_join');
      assert.strictEqual(frame.user_id, null, 'a layout diff names nobody');
      assert.strictEqual(frame.data.method, LAYOUT);
      assert.strictEqual(frame.data.detail.inferred, true);
      assert.strictEqual(frame.data.detail.reason, 'layout_state seat occupancy');
      assert.strictEqual(frame.data.detail.before.occupancy, 1);
      assert.strictEqual(frame.data.detail.after.occupancy, 3);
    });
  });

  await check('a seat emptying in the layout state emits one inferred guest_leave', async () => {
    await withLinkPath(async ({ frames, push }) => {
      push(layoutFrame({ msgId: mid(21), occupied: 3 }), LAYOUT);
      push(layoutFrame({ msgId: mid(22), occupied: 1 }), LAYOUT);

      assert.strictEqual(frames.length, 1);
      assert.strictEqual(frames[0].event_type, 'guest_leave');
      assert.strictEqual(frames[0].data.detail.before.occupancy, 3);
      assert.strictEqual(frames[0].data.detail.after.occupancy, 1);
    });
  });

  await check('an unknown link shape drops that frame only, never the connection', async () => {
    await withLinkPath(async ({ frames, push }) => {
      // A roster entry with no channel id: decodable, but not a room. It must
      // cost this frame only, never the connection or the next frame.
      const broken = protoMessage(WebcastLinkLayerMessage, {
        common: common('WebcastLinkLayerMessage', mid(16)),
        messageType: 18,
        groupChangeContent: protoMessage(GroupChangeContent, {
          groupUser: protoMessage(GroupChannelAllUser, {
            groupChannelId: '7717901539343780620',
            user: [protoMessage(GroupChannelUser, { channelId: '' })],
          }),
        }),
      });
      push(broken, LAYER);
      push(groupChangeFrame({ msgId: mid(1), rooms: [OWN, PEER] }), LAYER);

      assert.strictEqual(frames.length, 1, 'the good frame after the broken one still arrives');
      assert.strictEqual(frames[0].event_type, 'cohost_start');
    });
  });

  const failed = results.filter((result) => !result.ok);
  console.log(`\n${results.length - failed.length}/${results.length} passed`);
  if (failed.length) process.exit(1);
})();
