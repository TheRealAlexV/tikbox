// Gift recipient tests — the guest-to-guest case.
//
// The bug this protects against: every gift row recorded only the SENDER. On a
// stream where boxed guests gifted each other, a gift from guest A to guest B
// was stored exactly like a gift to the anchor, so "who received it" was lost.
//
// Proto v3 carries the recipient on `WebcastGiftMessage.toUser`
// (tiktok-live-proto dist/node/v3.d.ts:6976); there is no `toUserId`,
// `giftReceiver` or `receiverUserId` field on that message. The vendored shim
// lifts it (Patch 5) and the connector reads the raw decode first.
//
// The three assertions that matter:
//   1. toUser distinct from the sender reaches the backend verbatim;
//   2. a gift with NO recipient sends null (never the sender) and still emits;
//   3. a malformed recipient does not cost the message.
//
//   node ingest/test/gift_recipient.test.js

'use strict';

const assert = require('node:assert');
const path = require('node:path');

const {
  WebcastGiftMessage,
  CommonMessageData,
  User,
  Gift,
} = require('tiktok-live-connector');

const {
  WebcastPushConnection,
  simplifyObject,
} = require(path.join(__dirname, '..', 'vendor', 'tiktok-live-connector-legacy.mjs'));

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
function proto(fn, patch) {
  return Object.assign(fn.decode(new Uint8Array()), patch);
}

function common() {
  return proto(CommonMessageData, {
    method: 'WebcastGiftMessage',
    msgId: '7412345678901234567',
    roomId: '7300000000000000001',
    createTime: '1700000000000',
  });
}

function user(id, displayId, nickname) {
  return proto(User, { id, idStr: id, displayId, nickname });
}

// One live-shaped gift frame. `toUser` is omitted entirely when not given,
// which is what TikTok sends for a gift with no recorded recipient.
function giftFrame(toUser) {
  const message = proto(WebcastGiftMessage, {
    common: common(),
    giftId: '5655',
    repeatCount: 1,
    comboCount: 1,
    repeatEnd: 1,
    user: user('111', 'sender_one', 'Sender One'),
    gift: proto(Gift, { id: '5655', name: 'Rose', diamondCount: 5, type: 1, combo: true }),
  });
  if (toUser) message.toUser = toUser;
  return message;
}

// Replays a frame exactly as the library's fetch layer hands it over.
function fetchResultFor(message) {
  return {
    messages: [
      {
        method: 'WebcastGiftMessage',
        payload: Buffer.from(WebcastGiftMessage.encode(message).finish()),
        decodedData: {
          type: 'WebcastGiftMessage',
          data: WebcastGiftMessage.decode(WebcastGiftMessage.encode(message).finish()),
        },
      },
    ],
  };
}

// A connector whose TikTok connection is the VENDORED (patched) library class,
// with only `connect()` stubbed: no network, no signer spend. The patch under
// test lives in that vendored copy, so this must not use
// `tiktok-live-connector/legacy`.
async function withGiftPath(fn) {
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
  await check('a recipient distinct from the sender reaches the backend verbatim', async () => {
    await withGiftPath(async ({ frames, push }) => {
      push.processProtoMessageFetchResult(
        fetchResultFor(giftFrame(user('222', 'guest_bee', 'Guest Bee')))
      );

      assert.strictEqual(frames.length, 1, 'exactly one gift frame must reach the backend');
      const frame = frames[0];
      // The sender is unchanged...
      assert.strictEqual(frame.user_id, '111');
      assert.strictEqual(frame.username, 'sender_one');
      // ...and the recipient is a different person, not a copy of the sender.
      assert.strictEqual(frame.to_user_id, '222');
      assert.strictEqual(frame.to_username, 'guest_bee');
      assert.strictEqual(frame.to_display_name, 'Guest Bee');
      assert.notStrictEqual(frame.to_user_id, frame.user_id);
    });
  });

  await check('a gift with no recipient sends null for all three and still emits', async () => {
    await withGiftPath(async ({ frames, push }) => {
      push.processProtoMessageFetchResult(fetchResultFor(giftFrame(null)));

      assert.strictEqual(frames.length, 1, 'the gift must not be dropped for lacking a recipient');
      const frame = frames[0];
      assert.strictEqual(frame.to_user_id, null);
      assert.strictEqual(frame.to_username, null);
      assert.strictEqual(frame.to_display_name, null);
      // The sender is never substituted for the recipient.
      assert.strictEqual(frame.user_id, '111');
      assert.strictEqual(frame.username, 'sender_one');
    });
  });

  await check('a recipient User with no identity is null, not the sender, and keeps the gift', async () => {
    // Wire-realistic corruption: the `toUser` field decodes to a User whose
    // identity strings are all empty.
    await withGiftPath(async ({ frames, push }) => {
      push.processProtoMessageFetchResult(
        fetchResultFor(giftFrame(proto(User, { id: '', idStr: '', displayId: '', nickname: '' })))
      );

      assert.strictEqual(frames.length, 1);
      assert.strictEqual(frames[0].to_user_id, null);
      assert.strictEqual(frames[0].to_username, null);
      assert.strictEqual(frames[0].to_display_name, null);
      assert.strictEqual(frames[0].user_id, '111');
    });
  });

  await check('a non-object toUser does not throw out of the simplifier', () => {
    const decoded = WebcastGiftMessage.decode(
      Buffer.from(WebcastGiftMessage.encode(giftFrame(user('222', 'guest_bee', 'Guest Bee'))).finish())
    );
    // Simulate a shape drift where toUser arrives as a scalar.
    decoded.toUser = 'not-a-user';
    const simplified = simplifyObject('WebcastGiftMessage', decoded);
    assert.strictEqual(simplified.toUserId, undefined);
    assert.strictEqual(simplified.toUser, undefined, 'the bulky User object is dropped');
    assert.strictEqual(simplified.userId, '111', 'the message itself survives');
  });

  await check('the vendored shim lifts the recipient and drops the User object', () => {
    const simplified = simplifyObject(
      'WebcastGiftMessage',
      WebcastGiftMessage.decode(
        Buffer.from(WebcastGiftMessage.encode(giftFrame(user('222', 'guest_bee', 'Guest Bee'))).finish())
      )
    );
    assert.strictEqual(simplified.toUserId, '222');
    assert.strictEqual(simplified.toUsername, 'guest_bee');
    assert.strictEqual(simplified.toNickname, 'Guest Bee');
    assert.strictEqual(simplified.toUser, undefined);
    assert.strictEqual(simplified.uniqueId, 'sender_one');
  });

  const failed = results.filter((r) => !r.ok);
  console.log(
    `\n${results.length - failed.length}/${results.length} passed` +
      (failed.length ? `, ${failed.length} failed` : '')
  );
  if (failed.length) process.exitCode = 1;
})();
