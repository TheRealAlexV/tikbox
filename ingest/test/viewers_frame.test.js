// Concurrent-viewer frames off the already-open TikTok socket.
//
// `roomUser` is a WebcastRoomUserSeqMessage that arrives about every 3 s on a
// live room. Proto v3 carries `total` (field 3, the concurrent viewer count --
// v2 called it viewerCount, same wire tag), `totalUser` (cumulative distinct
// users) and `anonymous` (guests). The data already arrives on the socket, so
// forwarding it costs no connect budget, but it must ride the existing backend
// socket as its own frame type -- never as an event row.
//
// This drives a real v3 message through the library's own decode + simplify
// path (vendored, patched legacy connection) so the field names cannot drift
// under a fabricated event object.
//
//   node ingest/test/viewers_frame.test.js

'use strict';

const assert = require('node:assert');
const path = require('node:path');

const {
  WebcastRoomUserSeqMessage,
  CommonMessageData,
} = require('tiktok-live-connector');

const { TikTokConnector } = require(path.join(__dirname, '..', 'src', 'connector.js'));
const { AttemptBudget } = require(path.join(__dirname, '..', 'src', 'attempt_budget.js'));

const LEGACY_MODULE = path.join(
  __dirname,
  '..',
  'vendor',
  'tiktok-live-connector-legacy.mjs'
);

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

// Protobuf-js decodes into a complete default message; patch real values on.
function protoMessage(fn, patch) {
  return Object.assign(fn.decode(new Uint8Array()), patch);
}

function roomUserFrame(overrides = {}) {
  const message = protoMessage(WebcastRoomUserSeqMessage, {
    common: protoMessage(CommonMessageData, {
      method: 'WebcastRoomUserSeqMessage',
      msgId: '7412345678901234570',
      createTime: '1700000000000',
      roomId: '7300000000000000001',
    }),
    // The wire encodes int64 as a string; the library hands it through as one.
    total: '1234',
    totalUser: '20000',
    anonymous: '12',
    ...overrides,
  });
  const payload = Buffer.from(WebcastRoomUserSeqMessage.encode(message).finish());
  return {
    messages: [
      {
        method: 'WebcastRoomUserSeqMessage',
        payload,
        decodedData: {
          type: 'WebcastRoomUserSeqMessage',
          data: WebcastRoomUserSeqMessage.decode(payload),
        },
      },
    ],
  };
}

// A connector wired to a capturing fake backend socket, driven by the real
// vendored connection class with only connect() stubbed.
async function withLiveRoomUserPath(fn) {
  const { WebcastPushConnection } = await import(LEGACY_MODULE);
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
    connector.tiktokLive.removeAllListeners();
  }
}

(async () => {
  await check('a roomUser frame becomes one viewers frame, not an event', async () => {
    await withLiveRoomUserPath(async ({ frames, push }) => {
      push.processProtoMessageFetchResult(roomUserFrame());
      await new Promise((resolve) => setImmediate(resolve));

      assert.strictEqual(frames.length, 1, 'exactly one frame must reach the backend');
      const frame = frames[0];
      assert.strictEqual(frame.type, 'viewers');
      assert.strictEqual(frame.stream_id, 'stream-a');
      assert.strictEqual(frame.viewers, 1234);
      assert.strictEqual(frame.total_users, 20000);
      assert.strictEqual(frame.anonymous, 12);
      assert.strictEqual(typeof frame.timestamp, 'number');
      // Not an event row: no event_type means the backend's event path never
      // sees it, so `events` cannot grow by one per viewer tick.
      assert.strictEqual(frame.event_type, undefined);
    });
  });

  await check('a genuine zero count is forwarded as 0', async () => {
    await withLiveRoomUserPath(async ({ frames, push }) => {
      push.processProtoMessageFetchResult(roomUserFrame({ total: '0' }));
      await new Promise((resolve) => setImmediate(resolve));

      assert.strictEqual(frames.length, 1);
      assert.strictEqual(frames[0].viewers, 0);
    });
  });

  for (const bad of ['not-a-number', 'NaN', '', undefined, null]) {
    await check(`garbage/absent total (${String(bad)}) is skipped, not stored as 0`, async () => {
      await withLiveRoomUserPath(async ({ frames, push }) => {
        // The handler reads the simplified object the library emits. The wire
        // is an int64 (always numeric), but the guard must hold for any shape
        // the simplifier hands over, so drive the listener directly here.
        push.emit('roomUser', { total: bad, totalUser: '20000', anonymous: '12' });
        await new Promise((resolve) => setImmediate(resolve));
        assert.strictEqual(frames.length, 0, 'no viewers frame may be sent');
      });
    });
  }

  await check('missing optional counts are forwarded as null, never NaN', async () => {
    await withLiveRoomUserPath(async ({ frames, push }) => {
      push.emit('roomUser', { total: '1234' });
      await new Promise((resolve) => setImmediate(resolve));

      assert.strictEqual(frames.length, 1);
      assert.strictEqual(frames[0].viewers, 1234);
      assert.strictEqual(frames[0].total_users, null);
      assert.strictEqual(frames[0].anonymous, null);
      assert.ok(Number.isFinite(frames[0].viewers));
    });
  });

  const failed = results.filter((r) => !r.ok);
  console.log(
    `\n${results.length - failed.length}/${results.length} passed` +
      (failed.length ? `, ${failed.length} failed` : '')
  );
  if (failed.length) process.exitCode = 1;
})();
