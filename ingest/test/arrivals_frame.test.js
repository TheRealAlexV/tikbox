// Member frames are forwarded to the backend as one durable `arrival` frame per
// message: which surface the viewer entered from (`clientEnterSource`), the
// enter type, and the follower relation. This is the wire half of
// `stream_arrivals`; the backend half is tests/test_arrivals.py.
//
// The invariant this file guards hardest: an arrival is NOT an event. It must
// produce exactly one frame of type `arrival`, never an `events` row, and a
// malformed frame must be counted and skipped rather than thrown.
//
//   node ingest/test/arrivals_frame.test.js

'use strict';

const assert = require('node:assert');
const path = require('node:path');

const {
  WebcastMemberMessage,
  CommonMessageData,
  User,
  FollowInfo,
} = require('tiktok-live-connector');
const { WebcastPushConnection } = require(
  path.join(__dirname, '..', 'vendor', 'tiktok-live-connector-legacy.mjs')
);

const { TikTokConnector } = require(path.join(__dirname, '..', 'src', 'connector.js'));
const { AttemptBudget } = require(path.join(__dirname, '..', 'src', 'attempt_budget.js'));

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

// Generated encoders throw on partially populated int64 fields, so start from a
// decoded default and patch realistic values onto it.
function protoMessage(fn, patch) {
  return Object.assign(fn.decode(new Uint8Array()), patch);
}

function user(id, followStatus) {
  const patched = {
    id: String(id),
    idStr: String(id),
    displayId: `viewer${id}`,
    nickname: `Viewer ${id}`,
  };
  if (followStatus !== undefined) {
    patched.followInfo = protoMessage(FollowInfo, {
      followerCount: '10',
      followStatus: String(followStatus),
    });
  }
  return protoMessage(User, patched);
}

function memberFrame({ source, clientEnterType, id = 1, followStatus } = {}) {
  const patch = {
    common: protoMessage(CommonMessageData, {
      method: 'WebcastMemberMessage',
      msgId: `74600000000000000${id}`,
      createTime: '1700000000000',
      roomId: '7300000000000000002',
    }),
    user: user(id, followStatus),
    userId: String(id),
  };
  if (source !== undefined) patch.clientEnterSource = source;
  if (clientEnterType !== undefined) patch.clientEnterType = clientEnterType;
  return protoMessage(WebcastMemberMessage, patch);
}

function fetchResult(message) {
  return {
    messages: [
      {
        method: 'WebcastMemberMessage',
        payload: Buffer.alloc(0),
        decodedData: { type: 'WebcastMemberMessage', data: message },
      },
    ],
  };
}

async function withLivePath(fn) {
  const frames = [];
  const connector = new TikTokConnector({
    streamerHandle: 'someone',
    backendWsUrl: 'ws://127.0.0.1:8980/ingest',
    streamId: 'stream-a',
    attemptBudget: new AttemptBudget({ cap: 100 }),
    sharedSocket: { send: (frame) => frames.push(frame) },
  });

  class OfflinePushConnection extends WebcastPushConnection {
    connect() {
      return Promise.resolve({ roomId: '1' });
    }
  }
  connector.WebcastPushConnection = OfflinePushConnection;

  connector.initTikTokConnection();
  await new Promise((resolve) => setImmediate(resolve));

  try {
    return await fn({ connector, frames, push: connector.tiktokLive });
  } finally {
    connector._stopped = true;
  }
}

(async () => {
  await check('an encoded member frame yields exactly one arrival and no event', () =>
    withLivePath(async ({ frames, push }) => {
      push.processProtoMessageFetchResult(
        fetchResult(memberFrame({ source: 'homepage_hot-live_cell', clientEnterType: 'click', id: 7, followStatus: 1 }))
      );

      assert.strictEqual(frames.length, 1, 'one member frame -> one frame on the socket');
      const arrival = frames[0];
      assert.strictEqual(arrival.type, 'arrival');
      assert.strictEqual(arrival.stream_id, 'stream-a');
      assert.strictEqual(arrival.source, 'homepage_hot-live_cell');
      assert.strictEqual(arrival.client_type, 'click');
      assert.strictEqual(arrival.user_id, '7');
      assert.strictEqual(arrival.username, 'viewer7');
      assert.strictEqual(arrival.is_follower, true);
      assert.strictEqual(arrival.timestamp, 1700000000);
      // The invariant that matters: no event-shaped frame ever leaves this path.
      assert.ok(
        frames.every((frame) => frame.type === 'arrival'),
        'member path must never emit an event frame'
      );
    })
  );

  await check('a missing clientEnterSource stays null instead of a guessed label', () =>
    withLivePath(async ({ frames, push }) => {
      push.processProtoMessageFetchResult(fetchResult(memberFrame({ id: 2 })));
      assert.strictEqual(frames.length, 1);
      assert.strictEqual(frames[0].source, null);
      assert.strictEqual(frames[0].client_type, null);
    })
  );

  await check('follower / non-follower / absent followInfo map to true / false / null', () =>
    withLivePath(async ({ frames, push }) => {
      push.processProtoMessageFetchResult(
        fetchResult(memberFrame({ source: 'a', id: 1, followStatus: 1 }))
      );
      push.processProtoMessageFetchResult(
        fetchResult(memberFrame({ source: 'a', id: 2, followStatus: 0 }))
      );
      push.processProtoMessageFetchResult(fetchResult(memberFrame({ source: 'a', id: 3 })));

      assert.deepStrictEqual(
        frames.map((frame) => frame.is_follower),
        [true, false, null]
      );
    })
  );

  await check('a malformed member frame sends nothing and counts one malformed', () =>
    withLivePath(async ({ connector, frames, push }) => {
      push.emit('member', null);
      assert.strictEqual(frames.length, 0, 'a malformed frame must not reach the wire');
      const probe = connector.getStatus().member_probe;
      assert.strictEqual(probe.member_malformed, 1);
      assert.strictEqual(probe.member_frames, 0);
    })
  );

  await check('distinct users are counted even when the wire omits the id', () =>
    withLivePath(async ({ connector, push }) => {
      // Real frames do not always carry a top-level userId; the probe used to
      // export {} because every such frame keyed on undefined. It now falls
      // back to the username.
      push.processProtoMessageFetchResult(
        fetchResult({ clientEnterSource: 'others_homepage-following_list', uniqueId: 'viewer-a' })
      );
      push.processProtoMessageFetchResult(
        fetchResult({ clientEnterSource: 'others_homepage-following_list', uniqueId: 'viewer-b' })
      );
      push.processProtoMessageFetchResult(
        fetchResult({ clientEnterSource: 'others_homepage-following_list', uniqueId: 'viewer-a' })
      );

      const probe = connector.getStatus().member_probe;
      assert.strictEqual(probe.distinct_users_by_source['others_homepage-following_list'], 2);
    })
  );

  const failed = results.filter((r) => !r.ok);
  console.log(
    `\n${results.length - failed.length}/${results.length} passed` +
      (failed.length ? `, ${failed.length} failed` : '')
  );
  if (failed.length) process.exitCode = 1;
})();
