// Gift payload tests against the REAL library path (proto v3).
//
// The bug this protects against: the connector sent gift_name "Gift #<id>",
// diamond_count 0 and gift_type 1 for every live gift, because it read fields
// that the legacy simplifier never puts on the event. The existing tests missed
// it by fabricating a simplified object (`gift_type: 2`, integer ids) instead
// of driving a real protobuf message through the library.
//
// So this test builds a proto-v3 `WebcastGiftMessage` with the actual field
// names (string giftId/groupId/msgId, numeric repeatCount/comboCount/repeatEnd,
// nested gift {name, diamondCount, type, combo}), encodes it, and feeds it into
// the library's own `processProtoMessageFetchResult` on a real
// `WebcastPushConnection` subclass. That runs the real decoder and the real
// `simplifyObject` stripping layer before any connector code sees the event.
// A test that bypasses the stripping layer is how the original bug survived.
//
//   node ingest/test/gift_v3_payload.test.js

'use strict';

const assert = require('node:assert');
const path = require('node:path');

const {
  WebcastGiftMessage,
  CommonMessageData,
  User,
  Gift,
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
    console.log(`FAIL ${name}\n     ${err.message}`);
  }
}

// The generated encoders write every scalar they are given, so a partially
// populated object throws on int64. Decoding an empty buffer yields the
// complete default message, which is then patched with realistic values.
function protoMessage(fn, patch) {
  return Object.assign(fn.decode(new Uint8Array()), patch);
}

// A single live-shaped gift frame: 3rd frame of a 3-gift streak.
function giftFrame(overrides = {}) {
  const message = protoMessage(WebcastGiftMessage, {
    common: protoMessage(CommonMessageData, {
      method: 'WebcastGiftMessage',
      msgId: '7412345678901234567',
      createTime: '1700000000000',
      roomId: '7300000000000000001',
    }),
    giftId: '5655',
    groupId: '1770000000000000001',
    repeatCount: 3,
    comboCount: 3,
    repeatEnd: 0,
    user: protoMessage(User, {
      id: '998877',
      idStr: '998877',
      displayId: 'gifter',
      nickname: 'Gifter',
    }),
    gift: protoMessage(Gift, {
      id: '5655',
      name: 'Rose',
      diamondCount: 5,
      type: 1,
      combo: true,
    }),
  });
  return Object.assign(message, overrides);
}

// Replays a frame exactly as the library's fetch layer hands it over: the
// payload is the encoded bytes, decodedData is the decoded v3 message.
function fetchResultFor(message) {
  const payload = Buffer.from(WebcastGiftMessage.encode(message).finish());
  return {
    messages: [
      {
        method: 'WebcastGiftMessage',
        payload,
        decodedData: { type: 'WebcastGiftMessage', data: WebcastGiftMessage.decode(payload) },
      },
    ],
  };
}

// Builds a connector whose TikTok connection is the real library class, with
// only `connect()` stubbed so nothing touches the network or the signer budget
// beyond the in-memory one injected here.
async function withLiveGiftPath(fn) {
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
  await check('the stripping layer really does drop name/cost/type from the event', () => {
    const message = giftFrame();
    const simplified = simplifyObject('WebcastGiftMessage', WebcastGiftMessage.decode(
      Buffer.from(WebcastGiftMessage.encode(message).finish())
    ));

    // These are the fields the old code read. They do not exist in v3.
    assert.strictEqual(simplified.giftName, undefined);
    assert.strictEqual(simplified.diamondCount, undefined);
    assert.strictEqual(simplified.giftType, undefined);
    assert.strictEqual(simplified.gift.gift_type, undefined);
    // What does survive.
    assert.strictEqual(simplified.giftId, '5655');
    assert.strictEqual(simplified.groupId, '1770000000000000001');
    assert.strictEqual(simplified.repeatCount, 3);
    assert.strictEqual(simplified.comboCount, 3);
    assert.strictEqual(simplified.repeatEnd, false);
    assert.strictEqual(simplified.msgId, '7412345678901234567');
  });

  await check('a live v3 gift frame is sent with its real name, cost and streak id', async () => {
    await withLiveGiftPath(async ({ frames, push }) => {
      push.processProtoMessageFetchResult(fetchResultFor(giftFrame()));

      assert.strictEqual(frames.length, 1, 'exactly one gift frame must reach the backend');
      const frame = frames[0];
      assert.strictEqual(frame.stream_id, 'stream-a');
      assert.strictEqual(frame.event_type, 'gift');
      assert.strictEqual(frame.is_simulated, false);

      const data = frame.data;
      assert.strictEqual(data.gift_id, 5655);
      assert.strictEqual(data.gift_name, 'Rose');
      assert.strictEqual(data.diamond_count, 5);
      assert.strictEqual(data.repeat_count, 3);
      assert.strictEqual(data.combo_count, 3);
      assert.strictEqual(data.repeat_end, false);
      assert.strictEqual(data.group_id, '1770000000000000001');
      assert.strictEqual(data.msg_id, '7412345678901234567');
      assert.strictEqual(data.is_streak, true);
    });
  });

  await check('a single (repeatEnd) gift is not reported as a streak', async () => {
    await withLiveGiftPath(async ({ frames, push }) => {
      push.processProtoMessageFetchResult(
        fetchResultFor(giftFrame({ repeatCount: 1, comboCount: 1, repeatEnd: 1 }))
      );

      const data = frames[0].data;
      assert.strictEqual(data.repeat_end, true);
      assert.strictEqual(data.repeat_count, 1);
      assert.strictEqual(data.is_streak, false);
      // The streak id is still forwarded: a single gift is a streak of one.
      assert.strictEqual(data.group_id, '1770000000000000001');
      assert.strictEqual(data.diamond_count, 5);
    });
  });

  await check('a gift frame without the v3 gift struct sends unknown, never a guess', async () => {
    await withLiveGiftPath(async ({ frames, push }) => {
      push.processProtoMessageFetchResult(fetchResultFor(giftFrame({ gift: undefined })));

      const data = frames[0].data;
      // diamond_count is null ("unknown"), not 0 ("free").
      assert.strictEqual(data.diamond_count, null);
      assert.strictEqual(data.gift_name, 'Gift #5655');
      assert.strictEqual(data.group_id, '1770000000000000001');
    });
  });

  await check('nothing in the payload derives from the v3 Gift.type field', async () => {
    // `Gift.type` is a real v3 field but it is not the legacy `giftType`
    // (1 normal / 2 streak) the old code assumed; gift_type must not come back.
    const sent = [];
    for (const type of [1, 2, 3]) {
      await withLiveGiftPath(async ({ frames, push }) => {
        push.processProtoMessageFetchResult(
          fetchResultFor(giftFrame({ gift: protoMessage(Gift, { name: 'Rose', diamondCount: 5, type }) }))
        );
        sent.push(frames[0].data);
      });
    }

    for (const data of sent) {
      assert.strictEqual('gift_type' in data, false, 'gift_type must not be fabricated');
      assert.notStrictEqual(data.gift_type, 2);
    }
    const [a, b, c] = sent.map((d) => JSON.stringify(d));
    assert.strictEqual(a, b, 'Gift.type 1 vs 2 must not change the payload');
    assert.strictEqual(b, c, 'Gift.type 1 vs 3 must not change the payload');
  });

  await check('no test source relies on gift_type: 2 for correctness', () => {
    // The old fixtures asserted gift_type 2 meaning "streak". That value was
    // never produced by the library, so any test depending on it is invalid.
    const fs = require('node:fs');
    const files = fs
      .readdirSync(__dirname)
      .filter((f) => f.endsWith('.test.js') && f !== 'gift_v3_payload.test.js');
    for (const file of files) {
      const source = fs.readFileSync(path.join(__dirname, file), 'utf8');
      assert.strictEqual(
        /gift_type\s*:\s*2/.test(source),
        false,
        `${file} still fabricates gift_type: 2`
      );
    }
  });

  const failed = results.filter((r) => !r.ok);
  console.log(
    `\n${results.length - failed.length}/${results.length} passed` +
      (failed.length ? `, ${failed.length} failed` : '')
  );
  if (failed.length) process.exitCode = 1;
})();
