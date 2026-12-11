// Resolving a guest/co-host name at ingest, from every source the frame offers.
//
// The requirement: a row that CAN be named must never show a blank name. The
// sources, in priority order, are the roster side channel
// (businessContent.cohostContent.listChangeBizContent.userInfos), any User
// object on the same frame, the linkmic list's LinkLayerListUser.user, a name
// seen earlier on this connection, and -- at read time -- our own history.
// Every event carries data.name_source so the provenance is auditable.
//
//   node ingest/test/guest_name_resolution.test.js

'use strict';

const assert = require('node:assert');
const path = require('node:path');
const {
  LinkEventTracker,
  LINK_LAYER,
  MT_JOIN_DIRECT,
  MT_LEAVE,
} = require(path.join(__dirname, '..', 'src', 'link_events.js'));

const ROOM = '7717882160681634591';
const GUEST = '7042445229277840389';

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
function mid() {
  seq += 1;
  return String(7717901454753352000n + BigInt(seq));
}

function joinFrame({ userId, user = null, names = null, msgId = mid() }) {
  const frame = {
    common: { msgId, roomId: ROOM, createTime: String(Date.now() - 1000) },
    messageType: MT_JOIN_DIRECT,
    channelId: ROOM,
    scene: 2,
    joinDirectContent: {
      joiner: {
        user: user || { roomId: ROOM, userId },
        linkmicId: `${ROOM}_${userId}`,
      },
    },
  };
  if (names) {
    frame.businessContent = {
      cohostContent: { listChangeBizContent: { userInfos: names } },
    };
  }
  return frame;
}

function leaveFrame({ userId, msgId = mid() }) {
  return {
    common: { msgId, roomId: ROOM, createTime: String(Date.now() - 1000) },
    messageType: MT_LEAVE,
    channelId: ROOM,
    leaveContent: { leaver: { roomId: ROOM, userId } },
  };
}

function only(tracker, events, type) {
  const matching = events.filter((event) => event.event_type === type);
  assert.strictEqual(matching.length, 1, `exactly one ${type}`);
  return matching[0];
}

(async () => {
  // -- 1. roster side channel names a uid that only appears as an id ---------
  await check('a Player.userId named by the roster map gets the roster name', async () => {
    const tracker = new LinkEventTracker();
    const events = tracker.handle(
      LINK_LAYER,
      joinFrame({
        userId: GUEST,
        names: { [GUEST]: { displayId: 'guest_handle', nickname: 'Guest Name' } },
      })
    );
    const join = only(tracker, events, 'guest_join');
    assert.strictEqual(join.user_id, GUEST);
    assert.strictEqual(join.username, 'guest_handle');
    assert.strictEqual(join.display_name, 'Guest Name');
    assert.strictEqual(join.data.name_source, 'roster');
  });

  // -- 2. a User object on the frame itself ----------------------------------
  await check('a User object on the frame fills the name from the frame', async () => {
    const tracker = new LinkEventTracker();
    const events = tracker.handle(
      LINK_LAYER,
      joinFrame({
        userId: GUEST,
        user: { roomId: ROOM, userId: GUEST, displayId: 'frame_handle', nickname: 'Frame Name' },
      })
    );
    const join = only(tracker, events, 'guest_join');
    assert.strictEqual(join.username, 'frame_handle');
    assert.strictEqual(join.display_name, 'Frame Name');
    assert.strictEqual(join.data.name_source, 'frame');
  });

  // -- 3. a uid seen earlier on this connection ------------------------------
  await check('a name seen earlier on the connection fills a later bare id', async () => {
    const tracker = new LinkEventTracker();
    tracker.handle(
      LINK_LAYER,
      joinFrame({
        userId: GUEST,
        user: { roomId: ROOM, userId: GUEST, displayId: 'remembered', nickname: 'Remembered' },
      })
    );
    const events = tracker.handle(LINK_LAYER, leaveFrame({ userId: GUEST }));
    const leave = only(tracker, events, 'guest_leave');
    assert.strictEqual(leave.user_id, GUEST);
    assert.strictEqual(leave.username, 'remembered');
    assert.strictEqual(leave.data.name_source, 'frame');
  });

  // -- 4. a genuinely unknown uid is emitted, nameless but attributable ------
  await check('an unknown uid is still emitted with an empty name and source none', async () => {
    const tracker = new LinkEventTracker();
    const events = tracker.handle(LINK_LAYER, joinFrame({ userId: '9990001112223334445' }));
    const join = only(tracker, events, 'guest_join');
    assert.strictEqual(join.user_id, '9990001112223334445');
    assert.strictEqual(join.username, '');
    assert.strictEqual(join.data.name_source, 'none');
  });

  // -- 5. the connection map is bounded -------------------------------------
  await check('the connection name map is bounded at 5,000 entries', async () => {
    const tracker = new LinkEventTracker();
    for (let index = 0; index < 5005; index += 1) {
      const uid = `7${String(index).padStart(18, '0')}`;
      tracker.handle(
        LINK_LAYER,
        joinFrame({
          userId: uid,
          user: { roomId: ROOM, userId: uid, displayId: `u${index}` },
        })
      );
    }
    assert.ok(tracker._names.size <= 5000, `bounded (got ${tracker._names.size})`);
  });

  // -- 6. the map survives reconnect but not a stream change -----------------
  await check('names survive reconnect and clear on a stream change', async () => {
    const tracker = new LinkEventTracker();
    tracker.handle(
      LINK_LAYER,
      joinFrame({
        userId: GUEST,
        user: { roomId: ROOM, userId: GUEST, displayId: 'kept' },
      })
    );
    tracker.reset(); // reconnect
    let events = tracker.handle(LINK_LAYER, leaveFrame({ userId: GUEST }));
    assert.strictEqual(only(tracker, events, 'guest_leave').username, 'kept');

    tracker.resetStream(); // next stream, different people
    events = tracker.handle(LINK_LAYER, leaveFrame({ userId: GUEST }));
    const leave = only(tracker, events, 'guest_leave');
    assert.strictEqual(leave.username, '', 'a name from the previous stream must not leak');
    assert.strictEqual(leave.data.name_source, 'none');
  });

  await check('two trackers (two streams) never share a name map', async () => {
    const a = new LinkEventTracker();
    const b = new LinkEventTracker();
    a.handle(
      LINK_LAYER,
      joinFrame({
        userId: GUEST,
        user: { roomId: ROOM, userId: GUEST, displayId: 'only-a' },
      })
    );
    const events = b.handle(LINK_LAYER, leaveFrame({ userId: GUEST }));
    assert.strictEqual(only(b, events, 'guest_leave').username, '');
  });

  const failed = results.filter((result) => !result.ok);
  console.log(`\n${results.length - failed.length}/${results.length} passed`);
  if (failed.length) process.exit(1);
})();
