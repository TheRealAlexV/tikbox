// Follow / share / subscribe against the VENDORED shim (proto v3).
//
// The bug this protects against: the vendored legacy shim (and the upstream
// 2.5.0 dist it was copied from) emitted neither `follow` nor `subscribe` from
// v3 frames. It read `simplifiedObj.displayType`, a v2 field that proto v3's
// `Text` no longer has (field 1 was renamed to `key`, same wire number and
// string type), so `follow 0` in every count was structural, not a quiet room.
// `WebcastSubNotifyMessage` had no case at all.
//
// So this test drives real v3 messages through the vendored shim's own
// `processProtoMessageFetchResult`, with the connector's real handlers on the
// other side: a fabricated simplified object would not catch a discriminator
// that the simplifier never lifts.
//
//   node ingest/test/follow_subscribe.test.js

'use strict';

const assert = require('node:assert');
const path = require('node:path');

const {
  WebcastSocialMessage,
  WebcastSubNotifyMessage,
  CommonMessageData,
  MessageCommonText,
  User,
  SubscribeType,
} = require('tiktok-live-connector');
const {
  WebcastPushConnection,
} = require(path.join(__dirname, '..', 'vendor', 'tiktok-live-connector-legacy.mjs'));

const { TikTokConnector } = require(path.join(__dirname, '..', 'src', 'connector.js'));
const { AttemptBudget } = require(path.join(__dirname, '..', 'src', 'attempt_budget.js'));

const CREATE_TIME_MS = '1700000000000';
const CREATE_TIME_S = 1700000000;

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

// The generated encoders throw on partially populated int64 fields, so start
// from a decoded default message and patch realistic values onto it.
function protoMessage(fn, patch) {
  return Object.assign(fn.decode(new Uint8Array()), patch);
}

function commonFor(method, msgId) {
  return protoMessage(CommonMessageData, {
    method,
    msgId,
    createTime: CREATE_TIME_MS,
    roomId: '7300000000000000001',
  });
}

function user() {
  return protoMessage(User, {
    id: '112233',
    idStr: '112233',
    displayId: 'viewer1',
    nickname: 'Viewer One',
  });
}

// The v3 discriminator is `common.displayText.key`, e.g.
// "pm_main_follow_message_viewer_2" / "pm_main_share_message_viewer_2".
function socialMessage(key) {
  const common = commonFor('WebcastSocialMessage', '7412345678901234501');
  if (key !== undefined) common.displayText = protoMessage(MessageCommonText, { key });
  return protoMessage(WebcastSocialMessage, {
    common,
    user: user(),
    action: '',
    shareType: '',
  });
}

function subNotifyMessage({ subMonth, subscribeType } = {}) {
  const message = protoMessage(WebcastSubNotifyMessage, {
    common: commonFor('WebcastSubNotifyMessage', '7412345678901234502'),
    user: user(),
  });
  if (subMonth !== undefined) message.subMonth = subMonth;
  if (subscribeType !== undefined) message.subscribeType = subscribeType;
  return message;
}

function fetchResultFor(messages) {
  return {
    messages: messages.map(({ method, encoder, message }) => {
      const payload = Buffer.from(encoder.encode(message).finish());
      return {
        method,
        payload,
        decodedData: { type: method, data: encoder.decode(payload) },
      };
    }),
  };
}

async function withSocialPath(fn) {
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
  await check('a v3 follow marker emits exactly one follow frame', () =>
    withSocialPath(async ({ frames, push }) => {
      push.processProtoMessageFetchResult(
        fetchResultFor([
          { method: 'WebcastSocialMessage', encoder: WebcastSocialMessage, message: socialMessage('pm_main_follow_message_viewer_2') },
        ])
      );
      const events = frames;
      assert.strictEqual(events.length, 1, 'expected exactly one event frame');
      const data = events[0];
      assert.strictEqual(data.event_type, 'follow');
      assert.strictEqual(data.username, 'viewer1');
      assert.strictEqual(data.timestamp, CREATE_TIME_S);
    })
  );

  await check('a v3 share marker emits one share frame, not follow', () =>
    withSocialPath(async ({ frames, push }) => {
      push.processProtoMessageFetchResult(
        fetchResultFor([
          { method: 'WebcastSocialMessage', encoder: WebcastSocialMessage, message: socialMessage('pm_main_share_message_viewer_2') },
        ])
      );
      const events = frames;
      assert.strictEqual(events.length, 1, 'expected exactly one event frame');
      const data = events[0];
      assert.strictEqual(data.event_type, 'share');
      assert.strictEqual(data.username, 'viewer1');
      assert.strictEqual(data.timestamp, CREATE_TIME_S);
    })
  );

  await check('a social frame with no marker emits no event and is counted', () =>
    withSocialPath(async ({ connector, frames, push }) => {
      const statusBefore = connector.getStatus().social_unclassified;
      push.processProtoMessageFetchResult(
        fetchResultFor([{ method: 'WebcastSocialMessage', encoder: WebcastSocialMessage, message: socialMessage(undefined) }])
      );
      const events = frames;
      assert.strictEqual(events.length, 0, 'an unknown marker must not be guessed');
      assert.strictEqual(
        connector.getStatus().social_unclassified,
        statusBefore + 1,
        'expected social_unclassified to increment'
      );
    })
  );

  await check('an unknown social marker is counted, never guessed', () =>
    withSocialPath(async ({ connector, frames, push }) => {
      push.processProtoMessageFetchResult(
        fetchResultFor([{ method: 'WebcastSocialMessage', encoder: WebcastSocialMessage, message: socialMessage('pm_main_something_else') }])
      );
      assert.strictEqual(frames.length, 0);
      assert.strictEqual(connector.getStatus().social_unclassified, 1);
    })
  );

  await check('a sub notify frame emits one subscribe frame with its tier', () =>
    withSocialPath(async ({ frames, push }) => {
      push.processProtoMessageFetchResult(
        fetchResultFor([
          {
            method: 'WebcastSubNotifyMessage',
            encoder: WebcastSubNotifyMessage,
            message: subNotifyMessage({ subMonth: '3', subscribeType: SubscribeType.AUTO }),
          },
        ])
      );
      const events = frames;
      assert.strictEqual(events.length, 1, 'expected exactly one event frame');
      const data = events[0];
      assert.strictEqual(data.event_type, 'subscribe');
      assert.strictEqual(data.username, 'viewer1');
      assert.strictEqual(data.data.tier, '3');
      assert.strictEqual(data.timestamp, CREATE_TIME_S);
    })
  );

  await check('malformed social and sub-notify payloads do not throw or stop the batch', () =>
    withSocialPath(async ({ connector, frames, push }) => {
      push.processProtoMessageFetchResult({
        messages: [
          // No common, no user, nothing the shim can classify.
          { method: 'WebcastSocialMessage', payload: Buffer.alloc(0), decodedData: { type: 'WebcastSocialMessage', data: {} } },
          // A displayText object with a non-string key must not throw either.
          {
            method: 'WebcastSocialMessage',
            payload: Buffer.alloc(0),
            decodedData: { type: 'WebcastSocialMessage', data: { common: { displayText: { key: null } } } },
          },
          { method: 'WebcastSubNotifyMessage', payload: Buffer.alloc(0), decodedData: { type: 'WebcastSubNotifyMessage', data: {} } },
          // A well-formed follow after the malformed ones must still land.
          fetchResultFor([
            {
              method: 'WebcastSocialMessage',
              encoder: WebcastSocialMessage,
              message: socialMessage('pm_main_follow_message_viewer_2'),
            },
          ]).messages[0],
        ],
      });
      const follows = frames.filter((f) => f.event_type === 'follow');
      assert.strictEqual(follows.length, 1, 'the valid frame after the malformed ones must still emit');
      assert.strictEqual(follows[0].username, 'viewer1');
      assert.strictEqual(connector.getStatus().social_unclassified, 2);
    })
  );

  const failed = results.filter((r) => !r.ok);
  console.log(
    `\n${results.length - failed.length}/${results.length} passed` +
      (failed.length ? `, ${failed.length} failed` : '')
  );
  if (failed.length) process.exitCode = 1;
})();
