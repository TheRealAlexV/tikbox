// Like payload tests against the REAL library path (proto v3).
//
// The bug this protects against: the connector stored `like_count: 1` and
// `total_likes: 0` on every live like, so the like counter counted MESSAGES, not
// likes. Live proof: 2,836 like rows, SUM(like_count) = 2836, every value 1,
// MAX(total_likes) = 0.
//
// tiktok-live-connector@2.5.0 decodes proto v3, where `WebcastLikeMessage`
// carries `count` (int32, the increment for this message) and `total` (int64,
// sent on the wire as a string, the cumulative room total). The library README
// names them `likeCount` / `totalLikeCount`; the 2.5.0 legacy shim has no `like`
// case in `simplifyObject`, so those names never exist on the event. The test
// below drives a real v3 message through the library's own decode + simplify
// path, so a fabricated simplified object cannot hide the divergence again.
//
//   node ingest/test/like_v3_count.test.js

'use strict';

const assert = require('node:assert');
const path = require('node:path');

const { WebcastLikeMessage, CommonMessageData, User } = require('tiktok-live-connector');
const { WebcastPushConnection } = require('tiktok-live-connector/legacy');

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

// The generated encoders write every scalar they are given, so a partially
// populated object throws on int64. Decoding an empty buffer yields the
// complete default message, which is then patched with realistic values.
function protoMessage(fn, patch) {
  return Object.assign(fn.decode(new Uint8Array()), patch);
}

// One live like frame: this message carries 7 likes, room total 12,345.
function likeFrame(overrides = {}) {
  const message = protoMessage(WebcastLikeMessage, {
    common: protoMessage(CommonMessageData, {
      method: 'WebcastLikeMessage',
      msgId: '7412345678901234567',
      createTime: '1700000000000',
      roomId: '7300000000000000001',
    }),
    count: 7,
    // v3 sends int64 as a string on the wire; the decoder keeps it a string.
    total: '12345',
    user: protoMessage(User, {
      id: '998877',
      idStr: '998877',
      displayId: 'liker',
      nickname: 'Liker',
    }),
  });
  return Object.assign(message, overrides);
}

// Replays a frame exactly as the library's fetch layer hands it over: the
// payload is the encoded bytes, decodedData is the decoded v3 message.
function fetchResultFor(message) {
  const payload = Buffer.from(WebcastLikeMessage.encode(message).finish());
  return {
    messages: [
      {
        method: 'WebcastLikeMessage',
        payload,
        decodedData: { type: 'WebcastLikeMessage', data: WebcastLikeMessage.decode(payload) },
      },
    ],
  };
}

async function withLiveLikePath(fn) {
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

// Emits a like through the real decode path, then through the connector's own
// handler, and returns the single frame that reached the backend.
async function likeFrameThroughLive(fn) {
  return withLiveLikePath(async ({ frames, push }) => {
    push.processProtoMessageFetchResult(fetchResultFor(fn()));
    await new Promise((resolve) => setImmediate(resolve));
    assert.strictEqual(frames.length, 1, 'exactly one like frame must reach the backend');
    return frames[0];
  });
}

(async () => {
  await check('the stripping layer keeps count/total and has no likeCount/totalLikeCount', () => {
    const payload = Buffer.from(WebcastLikeMessage.encode(likeFrame()).finish());
    const decoded = WebcastLikeMessage.decode(payload);
    const { simplifyObject } = require('tiktok-live-connector/legacy');
    const simplified = simplifyObject('WebcastLikeMessage', decoded);
    assert.strictEqual(simplified.count, 7);
    assert.strictEqual(simplified.total, '12345');
    assert.ok(!('likeCount' in simplified), 'simplifyObject now renames to likeCount, update the connector');
    assert.ok(!('totalLikeCount' in simplified), 'simplifyObject now renames to totalLikeCount');
  });

  await check('a live v3 like frame stores the real increment and room total', async () => {
    const frame = await likeFrameThroughLive(() => likeFrame());
    assert.strictEqual(frame.event_type, 'like');
    assert.strictEqual(frame.data.like_count, 7);
    assert.strictEqual(frame.data.total_likes, 12345);
  });

  await check('a frame carrying only the README names still works', async () => {
    // A build whose simplifier renames the fields instead of passing them
    // through: `count` / `total` are absent, only the README names exist.
    const frame = await withLiveLikePath(async ({ frames, push }) => {
      const incoming = fetchResultFor(likeFrame());
      const data = incoming.messages[0].decodedData.data;
      delete data.count;
      delete data.total;
      data.likeCount = 5;
      data.totalLikeCount = '900';
      push.processProtoMessageFetchResult(incoming);
      await new Promise((resolve) => setImmediate(resolve));
      assert.strictEqual(frames.length, 1);
      return frames[0];
    });
    assert.strictEqual(frame.data.like_count, 5);
    assert.strictEqual(frame.data.total_likes, 900);
  });

  await check('count 0 is a documented no-op frame, not a silent "like"', async () => {
    const frame = await likeFrameThroughLive(() => likeFrame({ count: 0, total: '42' }));
    // 0 is the wire's way of saying "this message added nothing". It is stored
    // as 0 on purpose: the simulator and overlay already read a non-positive
    // like_count as "adds nothing", so SUM(like_count) stays exact. It is never
    // silently turned into a like.
    assert.strictEqual(frame.data.like_count, 0);
    assert.strictEqual(frame.data.total_likes, 42);
  });

  await check('an unreadable count falls back to 1 instead of storing garbage', async () => {
    // The proto encoder refuses a non-numeric int32, so the garbage is injected
    // on the decoded object: what the connector's coercion sees is the point.
    const frame = await withLiveLikePath(async ({ frames, push }) => {
      const incoming = fetchResultFor(likeFrame());
      incoming.messages[0].decodedData.data.count = 'not-a-number';
      incoming.messages[0].decodedData.data.total = 'wat';
      push.processProtoMessageFetchResult(incoming);
      await new Promise((resolve) => setImmediate(resolve));
      assert.strictEqual(frames.length, 1);
      return frames[0];
    });
    assert.strictEqual(frame.data.like_count, 1);
    assert.strictEqual(frame.data.total_likes, 0);
  });

  const failed = results.filter((r) => !r.ok);
  console.log(
    `\n${results.length - failed.length}/${results.length} passed` +
      (failed.length ? `, ${failed.length} failed` : '')
  );
  if (failed.length) process.exitCode = 1;
})();
