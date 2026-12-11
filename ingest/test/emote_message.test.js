// Emote (sticker) messages, end to end against the REAL library path.
//
// The bug this protects against: an emoji sent as a TikTok sticker arrives as
// `WebcastEmoteChatMessage`, which carries `emoteList` and no text field at all.
// The vendored legacy shim emits it as `emote`
// (vendor/tiktok-live-connector-legacy.mjs:313-314) and nothing in connector.js
// subscribed, so every sticker vanished: no row, no log, no counter. The fix
// normalises an emote into a normal `chat` event so the existing pipeline,
// schema and filters apply unchanged.
//
//   node ingest/test/emote_message.test.js

'use strict';

const assert = require('node:assert');
const path = require('node:path');

const {
  WebcastEmoteChatMessage,
  WebcastChatMessage,
  EmoteModel,
  ImageModel,
  CommonMessageData,
  User,
} = require('tiktok-live-connector');
const { WebcastPushConnection } = require(
  path.join(__dirname, '..', 'vendor', 'tiktok-live-connector-legacy.mjs')
);

const { TikTokConnector } = require(path.join(__dirname, '..', 'src', 'connector.js'));
const { AttemptBudget } = require(path.join(__dirname, '..', 'src', 'attempt_budget.js'));

const CDN = 'https://p16-webcast.tiktokcdn.com/img/';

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

function image(urls) {
  return protoMessage(ImageModel, { urlList: urls });
}

function emote(emoteId, urls) {
  return protoMessage(EmoteModel, {
    emoteId,
    uuid: `uuid-${emoteId}`,
    image: urls === undefined ? undefined : image(urls),
  });
}

function emoteFrame(emoteList) {
  return protoMessage(WebcastEmoteChatMessage, {
    common: protoMessage(CommonMessageData, {
      method: 'WebcastEmoteChatMessage',
      msgId: '7412345678901234569',
      createTime: '1700000000000',
      roomId: '7300000000000000002',
    }),
    user: protoMessage(User, {
      id: '554433',
      idStr: '554433',
      displayId: 'stickerfan',
      nickname: 'Sticker Fan',
    }),
    emoteList,
  });
}

function chatFrame(content) {
  return protoMessage(WebcastChatMessage, {
    common: protoMessage(CommonMessageData, {
      method: 'WebcastChatMessage',
      msgId: '7412345678901234570',
      createTime: '1700000000000',
      roomId: '7300000000000000002',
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

// Replays frames exactly as the library's fetch layer hands them over. The
// decoded object is what dispatchLegacyMessage simplifies; `payload` is only
// forwarded to the rawData event, so a placeholder keeps this encoder-free.
function fetchResult(method, message) {
  return {
    messages: [
      {
        method,
        payload: Buffer.alloc(0),
        decodedData: { type: method, data: message },
      },
    ],
  };
}

const emoteResult = (message) => fetchResult('WebcastEmoteChatMessage', message);
const chatResult = (message) => fetchResult('WebcastChatMessage', message);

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
  await check('two emotes become one chat event with both images', () =>
    withLivePath(async ({ frames, push }) => {
      push.processProtoMessageFetchResult(
        emoteResult(
          emoteFrame([
            emote('1234', [`${CDN}a.png`]),
            emote('5678', [`${CDN}b.png`]),
          ])
        )
      );

      assert.strictEqual(frames.length, 1, 'exactly one frame');
      const frame = frames[0];
      assert.strictEqual(frame.stream_id, 'stream-a');
      assert.strictEqual(frame.event_type, 'chat');
      const data = frame.data;
      assert.strictEqual(data.emote_only, true);
      assert.strictEqual(data.is_command, false);
      assert.strictEqual(data.emotes.length, 2);
      assert.deepStrictEqual(
        data.emotes.map((e) => e.id),
        ['1234', '5678']
      );
      for (const entry of data.emotes) {
        assert.match(entry.url, /^https:\/\/p16-webcast\.tiktokcdn\.com\//);
      }
      assert.ok(typeof data.comment === 'string' && data.comment.length > 0);
      assert.ok(data.comment.includes('1234'));
      // Same user mapping as the chat handler, and the message's own send time.
      assert.strictEqual(frame.user_id, '554433');
      assert.strictEqual(frame.username, 'stickerfan');
      assert.strictEqual(frame.display_name, 'Sticker Fan');
      assert.strictEqual(frame.timestamp, 1700000000);
    })
  );

  await check('an emote with no list emits [emote] and counts the degradation', () =>
    withLivePath(async ({ connector, frames, push }) => {
      push.processProtoMessageFetchResult(emoteResult(emoteFrame([])));

      assert.strictEqual(frames.length, 1, 'one frame, no throw');
      assert.strictEqual(frames[0].data.comment, '[emote]');
      assert.deepStrictEqual(frames[0].data.emotes, []);
      assert.strictEqual(frames[0].data.emote_only, true);
      const status = connector.getStatus();
      assert.strictEqual(status.emote_malformed, 1);
      assert.strictEqual(status.emote_events, 1);
    })
  );

  await check('an emote with an emote but no image degrades, keeping its id', () =>
    withLivePath(async ({ connector, frames, push }) => {
      push.processProtoMessageFetchResult(
        emoteResult(emoteFrame([emote('4444', undefined)]))
      );

      assert.strictEqual(frames.length, 1);
      assert.strictEqual(frames[0].data.comment, '[emote 4444]');
      assert.deepStrictEqual(frames[0].data.emotes, []);
      assert.strictEqual(connector.getStatus().emote_malformed, 1);
    })
  );

  await check('http and foreign-host URLs are dropped, fallback kept', () =>
    withLivePath(async ({ connector, frames, push }) => {
      push.processProtoMessageFetchResult(
        emoteResult(
          emoteFrame([
            emote('1234', ['http://p16-webcast.tiktokcdn.com/a.png']),
            emote('5678', ['https://evil.example.com/b.png']),
          ])
        )
      );

      assert.strictEqual(frames.length, 1);
      assert.deepStrictEqual(frames[0].data.emotes, []);
      assert.ok(frames[0].data.comment.includes('1234'));
      assert.ok(frames[0].data.comment.includes('5678'));
      const status = connector.getStatus();
      assert.strictEqual(status.emote_url_rejected, 2);
      assert.strictEqual(status.emote_malformed, 1);
    })
  );

  await check('a look-alike host (eviltiktokcdn.com) is refused', () =>
    withLivePath(async ({ frames, push }) => {
      push.processProtoMessageFetchResult(
        emoteResult(
          emoteFrame([emote('1234', ['https://eviltiktokcdn.com/a.png'])])
        )
      );

      assert.strictEqual(frames.length, 1);
      assert.deepStrictEqual(frames[0].data.emotes, []);
    })
  );

  await check('emote_events counts emotes only, never normal chat', () =>
    withLivePath(async ({ connector, frames, push }) => {
      push.processProtoMessageFetchResult(emoteResult(emoteFrame([emote('1234', [`${CDN}a.png`])])));
      assert.strictEqual(connector.getStatus().emote_events, 1);

      push.processProtoMessageFetchResult(chatResult(chatFrame('hello')));
      assert.strictEqual(connector.getStatus().emote_events, 1, 'chat did not count');
      assert.strictEqual(frames.length, 2);
      assert.strictEqual(frames[1].data.comment, 'hello');
      assert.strictEqual(frames[1].data.emote_only, undefined);
    })
  );

  await check('a throwing payload is absorbed and still emits [emote]', () =>
    withLivePath(async ({ connector, frames, push }) => {
      // A getter that throws is the worst case: field access itself fails.
      const hostile = { uniqueId: 'hostile' };
      Object.defineProperty(hostile, 'createTime', {
        get() {
          throw new Error('boom');
        },
      });

      assert.doesNotThrow(() => push.emit('emote', hostile));
      assert.strictEqual(frames.length, 1);
      assert.strictEqual(frames[0].data.comment, '[emote]');
      assert.deepStrictEqual(frames[0].data.emotes, []);
      assert.strictEqual(connector.getStatus().emote_malformed, 1);
    })
  );

  await check('a throwing emote in a batch does not stop the next message', () =>
    withLivePath(async ({ frames, push }) => {
      const hostileData = { uniqueId: 'hostile' };
      Object.defineProperty(hostileData, 'emoteList', {
        get() {
          throw new Error('boom');
        },
      });
      const batch = {
        messages: [
          {
            method: 'WebcastEmoteChatMessage',
            payload: Buffer.alloc(0),
            decodedData: { type: 'WebcastEmoteChatMessage', data: hostileData },
          },
          ...chatResult(chatFrame('after the emote')).messages,
        ],
      };

      assert.doesNotThrow(() => push.processProtoMessageFetchResult(batch));
      const chat = frames.filter((f) => f.data && f.data.comment === 'after the emote');
      assert.strictEqual(chat.length, 1, 'the chat queued behind it survived');
    })
  );

  const failed = results.filter((r) => !r.ok);
  console.log(
    `\n${results.length - failed.length}/${results.length} passed` +
      (failed.length ? `, ${failed.length} failed` : '')
  );
  if (failed.length) process.exitCode = 1;
})();
