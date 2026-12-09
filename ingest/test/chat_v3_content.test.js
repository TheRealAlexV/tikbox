// Chat payload tests against the REAL library path (proto v3).
//
// The bug this protects against: tiktok-live-connector@2.5.0 decodes proto v3,
// where `WebcastChatMessage` carries the text in `content` and has no `comment`
// field at all (`comment` is the v1 name). The legacy simplifier copies fields
// through and never renames `content`, so the connector's `data.comment` was
// undefined on every live frame: 0 of 127 stored chat rows had text, and
// `is_command` was missing from every row because JSON.stringify drops
// undefined. Feeding a fabricated simplified object would miss this, so this
// test builds a real v3 message and runs the library's own decode + simplify
// path before the connector handler sees it.
//
//   node ingest/test/chat_v3_content.test.js

'use strict';

const assert = require('node:assert');
const path = require('node:path');

const {
  WebcastChatMessage,
  CommonMessageData,
  User,
} = require('tiktok-live-connector');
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

// The generated encoders throw on partially populated int64 fields, so start
// from a decoded default message and patch realistic values onto it.
function protoMessage(fn, patch) {
  return Object.assign(fn.decode(new Uint8Array()), patch);
}

function chatFrame(content) {
  return protoMessage(WebcastChatMessage, {
    common: protoMessage(CommonMessageData, {
      method: 'WebcastChatMessage',
      msgId: '7412345678901234568',
      createTime: '1700000000000',
      roomId: '7300000000000000001',
    }),
    user: protoMessage(User, {
      id: '998877',
      idStr: '998877',
      displayId: 'chatter',
      nickname: 'Chatter',
    }),
    content,
  });
}

// Replays a frame exactly as the library's fetch layer hands it over.
function fetchResultFor(message) {
  const payload = Buffer.from(WebcastChatMessage.encode(message).finish());
  return {
    messages: [
      {
        method: 'WebcastChatMessage',
        payload,
        decodedData: { type: 'WebcastChatMessage', data: WebcastChatMessage.decode(payload) },
      },
    ],
  };
}

async function withLiveChatPath(fn) {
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
  await check('v3 content reaches data.comment and is_command is false', () =>
    withLiveChatPath(async ({ frames, push }) => {
      push.processProtoMessageFetchResult(fetchResultFor(chatFrame('hello')));
      assert.strictEqual(frames.length, 1, 'expected exactly one outbound chat frame');
      const data = frames[0].data;
      assert.strictEqual(data.comment, 'hello');
      assert.strictEqual(data.is_command, false);
      assert.strictEqual(data.command, null);
    })
  );

  await check('a v3 command frame parses into command and command_args', () =>
    withLiveChatPath(async ({ frames, push }) => {
      push.processProtoMessageFetchResult(fetchResultFor(chatFrame('!spin now')));
      assert.strictEqual(frames.length, 1);
      const data = frames[0].data;
      assert.strictEqual(data.command, 'spin');
      assert.strictEqual(data.command_args, 'now');
      assert.strictEqual(data.is_command, true);
    })
  );

  await check('a legacy frame that still sends comment keeps working', () =>
    withLiveChatPath(async ({ frames, push }) => {
      // v1-shaped event, emitted directly: the fallback path.
      push.emit('chat', {
        comment: '!legacy ok',
        uniqueId: 'chatter',
        nickname: 'Chatter',
        userId: '998877',
      });
      assert.strictEqual(frames.length, 1);
      const data = frames[0].data;
      assert.strictEqual(data.comment, '!legacy ok');
      assert.strictEqual(data.command, 'legacy');
      assert.strictEqual(data.command_args, 'ok');
      assert.strictEqual(data.is_command, true);
    })
  );

  const failed = results.filter((r) => !r.ok);
  console.log(
    `\n${results.length - failed.length}/${results.length} passed` +
      (failed.length ? `, ${failed.length} failed` : '')
  );
  if (failed.length) process.exitCode = 1;
})();
