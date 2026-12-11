// The roster settle window: a join/leave inferred from a link-layer roster is
// only emitted once it has held for SETTLE_MS. Link frames arrive in bursts and
// a guest can appear for a second or two before the truthful roster lands;
// diffing every intermediate frame turns that into join-then-leave churn on
// stream. Explicit protocol frames are NOT delayed: TikTok said them.
//
//   node ingest/test/link_settle.test.js

'use strict';

const assert = require('node:assert');
const path = require('node:path');
const {
  LinkEventTracker,
  SETTLE_MS,
  LINK_LAYER,
} = require(path.join(__dirname, '..', 'src', 'link_events.js'));

const ROOM = '7717882160681634591';
const OWN_UID = '7700000000000000001';
const PEER_ROOM = '7717861137420765973';
const PEER_UID = '7171007044350362650';
const THIRD_ROOM = '7717888826462522126';
const THIRD_UID = '7042445229277840389';
const GUEST_UID = '7042445229277840499';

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

let seq = 0;
function room(roomId, uids) {
  return {
    channelId: roomId,
    groupLinkmicId: `${roomId}_lm`,
    status: 1,
    type: 102,
    allUser: {
      linkedList: uids.map((userId) => ({ user: { userId, roomId } })),
    },
  };
}
function own() {
  return room(ROOM, [OWN_UID]);
}
function peer() {
  return room(PEER_ROOM, [PEER_UID]);
}
function third() {
  return room(THIRD_ROOM, [THIRD_UID]);
}
// PEER's channel also hosts a guest: the seat-occupancy change that the capture
// reported as "joined the guest box (2 -> 3)".
function peerWithGuest() {
  return room(PEER_ROOM, [PEER_UID, GUEST_UID]);
}

function rosterFrame({ rooms, groupId = 'group-a', now }) {
  seq += 1;
  return {
    common: {
      msgId: `settle-${seq}`,
      roomId: ROOM,
      createTime: String(now - 1000),
    },
    messageType: 18,
    channelId: ROOM,
    scene: 2,
    groupChangeContent: {
      groupUser: {
        groupChannelId: groupId,
        user: rooms,
        contentVersion: String(1796963990000 + seq),
      },
    },
  };
}

function joinDirectFrame({ now }) {
  seq += 1;
  return {
    common: { msgId: `direct-${seq}`, roomId: ROOM, createTime: String(now - 1000) },
    messageType: 12,
    channelId: ROOM,
    scene: 2,
    joinDirectContent: {
      joiner: { user: { userId: GUEST_UID, roomId: THIRD_ROOM }, linkmicId: 'lm-guest' },
    },
  };
}

// A tracker over a fake clock. `advance` moves time and drains due changes; no
// test ever sleeps.
function harness() {
  let t = 1000;
  const tracker = new LinkEventTracker({ now: () => t, settleMs: SETTLE_MS });
  return {
    tracker,
    now: () => t,
    frame(rooms, extra = {}) {
      return rosterFrame({ rooms, now: t, ...extra });
    },
    push(rooms, extra = {}) {
      return tracker.handle(LINK_LAYER, this.frame(rooms, extra));
    },
    advance(ms = SETTLE_MS) {
      t += ms;
      return tracker.flush(t);
    },
  };
}

// Drive a confirmed co-host session so a later guest diff has a baseline.
function seedSession(h) {
  const first = h.push([own(), peer()]);
  assert.deepStrictEqual(first, []);
  const out = h.advance(SETTLE_MS);
  assert.strictEqual(out.length, 1, 'cohost_start settles');
  assert.strictEqual(out[0].event_type, 'cohost_start');
}

const types = (events) => events.map((event) => event.event_type);

(async () => {
  await check('a join reverted 2 s later emits nothing and counts one flap', async () => {
    const h = harness();
    seedSession(h);
    const baseline = h.tracker.stats.flapped_today;

    const onJoin = h.push([own(), peer(), third()]);
    assert.deepStrictEqual(onJoin, [], 'the join is not emitted yet');
    assert.deepStrictEqual(h.advance(2000), [], 'still inside the window');

    const onRevert = h.push([own(), peer()]);
    assert.deepStrictEqual(onRevert, [], 'a revert emits nothing');

    const settled = h.advance(SETTLE_MS);
    assert.deepStrictEqual(settled, [], 'nothing settles after the revert');
    assert.strictEqual(
      h.tracker.stats.flapped_today,
      baseline + 1,
      'the suppressed flap is counted'
    );
  });

  await check('a join held 6 s emits one guest_join with the settled occupancy', async () => {
    const h = harness();
    seedSession(h);

    h.push([own(), peer(), third()]);
    const out = h.advance(6000);
    assert.deepStrictEqual(types(out), ['guest_join']);
    assert.strictEqual(out[0].data.detail.inferred, true);
    assert.strictEqual(out[0].data.detail.reason, 'a room joined the box');
    assert.strictEqual(out[0].data.detail.before.occupancy, 1);
    assert.strictEqual(out[0].data.detail.after.occupancy, 2);
  });

  await check('a join at t=0 then a leave at t=8 s emits exactly two rows', async () => {
    const h = harness();
    seedSession(h);

    h.push([own(), peer(), third()]);
    // Eight seconds pass (which also settles the join), then the guest leaves.
    const joined = h.advance(8000);
    h.push([own(), peer()]);
    const left = h.advance(SETTLE_MS);
    const all = joined.concat(left);
    assert.deepStrictEqual(types(all), ['guest_join', 'guest_leave']);
    assert.strictEqual(left[0].data.detail.reason, 'a room left the box');
  });

  await check('three toggles inside the window then a stable join emits one guest_join', async () => {
    const h = harness();
    seedSession(h);

    h.push([own(), peer(), third()]); // join
    h.advance(1000);
    h.push([own(), peer()]); // leave (flap)
    h.advance(1000);
    h.push([own(), peer(), third()]); // join
    h.advance(1000);
    h.push([own(), peer()]); // leave (flap)
    h.advance(1000);
    h.push([own(), peer(), third()]); // join, now stable

    const out = h.advance(SETTLE_MS);
    assert.deepStrictEqual(types(out), ['guest_join'], 'only the final truth is logged');
    assert.ok(h.tracker.stats.flapped_today >= 2, 'the reverts were counted');
  });

  await check('an explicit join_direct at t=0 is emitted immediately, with no window', async () => {
    const h = harness();
    const out = h.tracker.handle(LINK_LAYER, joinDirectFrame({ now: h.now() }));
    assert.deepStrictEqual(types(out), ['guest_join']);
    assert.strictEqual(out[0].user_id, GUEST_UID);
    assert.strictEqual(out[0].data.detail.inferred, false);
    assert.strictEqual(out[0].data.detail.reason, 'join_direct');
    // Nothing is left waiting when the clock advances.
    assert.deepStrictEqual(h.advance(SETTLE_MS * 3), []);
  });

  await check('a co-host roster forming then reverting inside the window logs no cohost_start', async () => {
    const h = harness();
    assert.deepStrictEqual(h.push([own(), peer()]), []);
    assert.deepStrictEqual(h.advance(2000), [], 'still forming');
    // Our room alone: the group fell apart before it ever held.
    assert.deepStrictEqual(h.push([own()]), []);

    const out = h.advance(SETTLE_MS);
    assert.deepStrictEqual(out, [], 'no start, and no end either');
    assert.strictEqual(h.tracker.stats.flapped_today, 1);
  });

  // Keep SETTLE_MS referenced explicitly so a future edit that shortens the
  // window to zero fails this file rather than silently disabling the feature.
  await check('the shipped settle window is 5 s', async () => {
    assert.strictEqual(SETTLE_MS, 5000);
  });

  const failed = results.filter((r) => !r.ok);
  console.log(`\n${results.length - failed.length}/${results.length} passed`);
  if (failed.length) process.exit(1);
})();
