// Event timestamp tests against the REAL library path (proto v3).
//
// The bug this protects against: every event was stamped with the moment the
// daemon read it (`Date.now() / 1000`), not the moment TikTok sent it. When the
// connector connects after a gap, the initial backlog arrives in one burst and
// the whole hour of history collapsed into a single "just now" second in the
// operator's log (six messages sent over an hour all shared one timestamp).
//
// v3 carries the message's own time in `common.createTime` (string int64,
// MILLISECONDS). The legacy simplifier flattens `common` onto the event, so the
// connector sees it as `data.createTime`. This test drives real v3 frames
// through the library's own decode + simplify path, so a fabricated simplified
// object cannot hide a dropped field.
//
//   node ingest/test/event_timestamp.test.js

'use strict';

const assert = require('node:assert');
const path = require('node:path');

const {
  WebcastChatMessage,
  WebcastGiftMessage,
  WebcastLikeMessage,
  WebcastSocialMessage,
  WebcastSubNotifyMessage,
  CommonMessageData,
  User,
  Text,
} = require('tiktok-live-connector');
const { WebcastPushConnection, simplifyObject } = require('tiktok-live-connector/legacy');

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
    console.log(`FAIL ${name}`);
    console.log(`     ${err && err.message}`);
  }
}

function proto(schema, patch) {
  return Object.assign(schema.decode(new Uint8Array()), patch);
}

// `createTime` is optional so a frame can be built with the field absent, which
// is the "old behaviour must not regress" case.
function common(method, createTime) {
  const data = proto(CommonMessageData, {
    method,
    msgId: '7412345678901234567',
    roomId: '7300000000000000001',
  });
  if (createTime === undefined) delete data.createTime;
  else data.createTime = createTime;
  return data;
}

function user() {
  return proto(User, {
    id: '998877',
    idStr: '998877',
    displayId: 'chatter',
    nickname: 'Chatter',
  });
}

function chatMessage(createTime) {
  return proto(WebcastChatMessage, {
    common: common('WebcastChatMessage', createTime),
    user: user(),
    content: 'hello',
  });
}

function giftMessage(createTime) {
  return proto(WebcastGiftMessage, {
    common: common('WebcastGiftMessage', createTime),
    user: user(),
    giftId: '5655',
    repeatCount: 1,
    // v3 encodes repeatEnd as an int; a boolean does not encode.
    repeatEnd: 0,
  });
}

function likeMessage(createTime) {
  return proto(WebcastLikeMessage, {
    common: common('WebcastLikeMessage', createTime),
    user: user(),
    count: 1,
    total: '1',
  });
}

function followMessage(createTime) {
  return proto(WebcastSocialMessage, {
    common: Object.assign(common('WebcastSocialMessage', createTime), {
      displayText: proto(Text, { key: 'pm_main_follow_message', pieces: [] }),
    }),
    user: user(),
    followCount: '1',
  });
}

function subscribeMessage(createTime) {
  return proto(WebcastSubNotifyMessage, {
    common: common('WebcastSubNotifyMessage', createTime),
    user: user(),
    subMonth: '3',
  });
}

// Replays a frame exactly as the library's fetch layer hands it over: encoded
// payload plus the decoded v3 message, so `processProtoMessageFetchResult` runs
// the real simplify + emit path.
function fetchResultFor(schema, method, message) {
  const payload = Buffer.from(schema.encode(message).finish());
  return {
    messages: [
      {
        method,
        payload,
        decodedData: { type: method, data: schema.decode(payload) },
      },
    ],
  };
}

function fetchResultBatch(entries) {
  return {
    messages: entries.map(({ schema, method, message }) => {
      const payload = Buffer.from(schema.encode(message).finish());
      return {
        method,
        payload,
        decodedData: { type: method, data: schema.decode(payload) },
      };
    }),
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
    connector.tiktokLive.removeAllListeners();
  }
}

const NOW_S = () => Date.now() / 1000;

(async () => {
  await check('v3 common.createTime stamps the chat event, not the read time', () =>
    withLivePath(async ({ frames, push }) => {
      push.processProtoMessageFetchResult(
        fetchResultFor(WebcastChatMessage, 'WebcastChatMessage', chatMessage('1796948258377'))
      );
      await new Promise((resolve) => setImmediate(resolve));
      assert.strictEqual(frames.length, 1, 'expected exactly one outbound chat frame');
      assert.ok(
        Math.abs(frames[0].timestamp - 1796948258.377) < 0.001,
        `expected 1796948258.377, got ${frames[0].timestamp}`
      );
    })
  );

  await check('createTime "0" is nonsensical: stamped now and counted', () =>
    withLivePath(async ({ connector, frames, push }) => {
      push.processProtoMessageFetchResult(
        fetchResultFor(WebcastChatMessage, 'WebcastChatMessage', chatMessage('0'))
      );
      await new Promise((resolve) => setImmediate(resolve));
      assert.strictEqual(frames.length, 1);
      assert.ok(Math.abs(frames[0].timestamp - NOW_S()) < 5, 'expected now');
      assert.strictEqual(connector.getStatus().timestamp_fallbacks, 1);
    })
  );

  await check('absent createTime is stamped now and counted', () =>
    withLivePath(async ({ connector, frames, push }) => {
      const result = fetchResultFor(
        WebcastChatMessage,
        'WebcastChatMessage',
        chatMessage('1796948258377')
      );
      // An int64 field cannot be encoded absent, so the decoded frame is what
      // carries the absence — which is exactly what the simplifier reads.
      delete result.messages[0].decodedData.data.common.createTime;
      push.processProtoMessageFetchResult(result);
      await new Promise((resolve) => setImmediate(resolve));
      assert.strictEqual(frames.length, 1);
      assert.ok(Math.abs(frames[0].timestamp - NOW_S()) < 5, 'expected now');
      assert.strictEqual(connector.getStatus().timestamp_fallbacks, 1);
    })
  );

  await check('a createTime more than 5 minutes ahead is rejected and counted', () =>
    withLivePath(async ({ connector, frames, push }) => {
      const future = String(Date.now() + 10 * 60_000);
      push.processProtoMessageFetchResult(
        fetchResultFor(WebcastChatMessage, 'WebcastChatMessage', chatMessage(future))
      );
      await new Promise((resolve) => setImmediate(resolve));
      assert.strictEqual(frames.length, 1);
      assert.ok(Math.abs(frames[0].timestamp - NOW_S()) < 5, 'expected now');
      assert.strictEqual(connector.getStatus().timestamp_fallbacks, 1);
    })
  );

  await check('a pre-2016 createTime is rejected and counted', () =>
    withLivePath(async ({ connector, frames, push }) => {
      push.processProtoMessageFetchResult(
        fetchResultFor(WebcastChatMessage, 'WebcastChatMessage', chatMessage('1451606399999'))
      );
      await new Promise((resolve) => setImmediate(resolve));
      assert.strictEqual(frames.length, 1);
      assert.ok(Math.abs(frames[0].timestamp - NOW_S()) < 5, 'expected now');
      assert.strictEqual(connector.getStatus().timestamp_fallbacks, 1);
    })
  );

  await check('a non-numeric createTime is rejected and counted', () =>
    withLivePath(async ({ connector, frames, push }) => {
      const result = fetchResultFor(
        WebcastChatMessage,
        'WebcastChatMessage',
        chatMessage('1796948258377')
      );
      result.messages[0].decodedData.data.common.createTime = 'not-a-time';
      push.processProtoMessageFetchResult(result);
      await new Promise((resolve) => setImmediate(resolve));
      assert.strictEqual(frames.length, 1);
      assert.ok(Math.abs(frames[0].timestamp - NOW_S()) < 5, 'expected now');
      assert.strictEqual(connector.getStatus().timestamp_fallbacks, 1);
    })
  );

  await check('six backlog messages keep six distinct times, in order', () =>
    withLivePath(async ({ frames, push }) => {
      const times = [
        '1796944658000',
        '1796945371000',
        '1796946094000',
        '1796946817000',
        '1796947530000',
        '1796948258377',
      ];
      push.processProtoMessageFetchResult(
        fetchResultBatch(
          times.map((createTime) => ({
            schema: WebcastChatMessage,
            method: 'WebcastChatMessage',
            message: chatMessage(createTime),
          }))
        )
      );
      await new Promise((resolve) => setImmediate(resolve));
      assert.strictEqual(frames.length, 6);
      const stamps = frames.map((f) => f.timestamp);
      assert.strictEqual(new Set(stamps).size, 6, `timestamps collapsed: ${stamps.join(', ')}`);
      for (let i = 1; i < stamps.length; i += 1) {
        assert.ok(stamps[i] > stamps[i - 1], 'stamps must follow send order');
      }
      assert.ok(Math.abs(stamps[0] - 1796944658) < 0.001, `first stamp ${stamps[0]}`);
      assert.ok(Math.abs(stamps[5] - 1796948258.377) < 0.001, `last stamp ${stamps[5]}`);
    })
  );

  await check('gift honours createTime', () =>
    withLivePath(async ({ frames, push }) => {
      push.processProtoMessageFetchResult(
        fetchResultFor(WebcastGiftMessage, 'WebcastGiftMessage', giftMessage('1796948258377'))
      );
      await new Promise((resolve) => setImmediate(resolve));
      assert.strictEqual(frames.length, 1);
      assert.strictEqual(frames[0].event_type, 'gift');
      assert.ok(Math.abs(frames[0].timestamp - 1796948258.377) < 0.001);
    })
  );

  await check('like honours createTime', () =>
    withLivePath(async ({ frames, push }) => {
      push.processProtoMessageFetchResult(
        fetchResultFor(WebcastLikeMessage, 'WebcastLikeMessage', likeMessage('1796948258377'))
      );
      await new Promise((resolve) => setImmediate(resolve));
      assert.strictEqual(frames.length, 1);
      assert.strictEqual(frames[0].event_type, 'like');
      assert.ok(Math.abs(frames[0].timestamp - 1796948258.377) < 0.001);
    })
  );

  // The legacy shim has no `follow` emit branch for v3 (it looks for a
  // `displayType` that WebcastSocialMessage does not carry), so this check runs
  // the real decoded frame through the shim's own `simplifyObject` and hands the
  // result to the real handler. What is under test is that `createTime`
  // survives simplification and stamps the event.
  await check('follow honours createTime', () =>
    withLivePath(async ({ frames, push }) => {
      const decoded = WebcastSocialMessage.decode(
        Buffer.from(WebcastSocialMessage.encode(followMessage('1796948258377')).finish())
      );
      push.emit('follow', simplifyObject('WebcastSocialMessage', decoded));
      assert.strictEqual(frames.length, 1);
      assert.strictEqual(frames[0].event_type, 'follow');
      assert.ok(Math.abs(frames[0].timestamp - 1796948258.377) < 0.001);
    })
  );

  // Same reason as `follow`: the shim never emits `subscribe` for
  // WebcastSubNotifyMessage, so the simplified real frame is handed to the
  // real handler directly.
  await check('subscribe honours createTime', () =>
    withLivePath(async ({ frames, push }) => {
      const decoded = WebcastSubNotifyMessage.decode(
        Buffer.from(WebcastSubNotifyMessage.encode(subscribeMessage('1796948258377')).finish())
      );
      push.emit('subscribe', simplifyObject('WebcastSubNotifyMessage', decoded));
      assert.strictEqual(frames.length, 1);
      assert.strictEqual(frames[0].event_type, 'subscribe');
      assert.ok(Math.abs(frames[0].timestamp - 1796948258.377) < 0.001);
    })
  );

  await check('no fallbacks are counted when every frame carries a valid time', () =>
    withLivePath(async ({ connector, frames, push }) => {
      push.processProtoMessageFetchResult(
        fetchResultBatch([
          { schema: WebcastChatMessage, method: 'WebcastChatMessage', message: chatMessage('1796948258377') },
          { schema: WebcastGiftMessage, method: 'WebcastGiftMessage', message: giftMessage('1796948260000') },
          { schema: WebcastLikeMessage, method: 'WebcastLikeMessage', message: likeMessage('1796948261000') },
        ])
      );
      await new Promise((resolve) => setImmediate(resolve));
      assert.strictEqual(frames.length, 3);
      assert.strictEqual(connector.getStatus().timestamp_fallbacks, 0);
    })
  );

  const failed = results.filter((r) => !r.ok);
  console.log(
    `\n${results.length - failed.length}/${results.length} passed` +
      (failed.length ? `, ${failed.length} failed` : '')
  );
  if (failed.length) process.exitCode = 1;
})();
