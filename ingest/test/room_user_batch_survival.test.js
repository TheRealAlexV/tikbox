// Room-user batch-survival tests against a REAL proto-v3 fetch batch.
//
// The bug this protects against: tiktok-live-connector@2.5.0's legacy shim
// reads `ranksList` (the proto v2 field) off a v3 WebcastRoomUserSeqMessage and
// calls `.map` on the resulting `undefined` (dist/legacy.js:140). That throw
// happens inside `processProtoMessageFetchResult`'s `messages.forEach`, whose
// loop has no per-message catch, so the rest of that fetch batch is never
// emitted. On a live room the room-user frame arrives about every 3 s, so likes
// and chats queued behind it were silently discarded ~17 times a minute.
//
// "Does not throw" is therefore only half the assertion: the batch must still
// deliver the chat and like messages that follow the room-user frame.
//
// The connection class is the vendored, patched copy in ../vendor. Set
// TIKBOX_LEGACY_SOURCE=upstream to run the same checks against the installed
// (unpatched) module and watch them fail -- that is the red case this test was
// written from.
//
//   node ingest/test/room_user_batch_survival.test.js

'use strict';

const assert = require('node:assert');
const fs = require('node:fs');
const path = require('node:path');

const {
  WebcastRoomUserSeqMessage,
  WebcastChatMessage,
  WebcastLikeMessage,
  CommonMessageData,
  Contributor,
  User,
} = require('tiktok-live-connector');

const LEGACY_SOURCES = {
  vendored: path.join(__dirname, '..', 'vendor', 'tiktok-live-connector-legacy.mjs'),
  upstream: 'tiktok-live-connector/legacy',
};
const LEGACY_SOURCE = process.env.TIKBOX_LEGACY_SOURCE || 'vendored';
const LEGACY_MODULE = LEGACY_SOURCES[LEGACY_SOURCE];
if (!LEGACY_MODULE) {
  throw new Error(
    `TIKBOX_LEGACY_SOURCE must be one of ${Object.keys(LEGACY_SOURCES).join(', ')}`
  );
}

// Protobuf-js decodes into a complete default message; patch real values on.
function protoMessage(fn, patch) {
  return Object.assign(fn.decode(new Uint8Array()), patch);
}

function user(id, displayId) {
  return protoMessage(User, { id, displayId, nickname: displayId });
}

function roomUserFrame(patch) {
  return protoMessage(WebcastRoomUserSeqMessage, {
    common: protoMessage(CommonMessageData, { method: 'WebcastRoomUserSeqMessage' }),
    ...patch,
  });
}

// A frame exactly as the library's fetch layer hands it over: encoded bytes
// plus the decoded v3 message.
function frame(method, cls, message) {
  const payload = Buffer.from(cls.encode(message).finish());
  return {
    method,
    payload,
    decodedData: { type: method, data: cls.decode(payload) },
  };
}

async function loadConnectionClass() {
  const mod = await import(LEGACY_MODULE);
  return mod.WebcastPushConnection;
}

// The real class with only connect() stubbed: decoding and the legacy
// simplifier are the real code paths, and nothing touches the network.
function offlineSubclass(WebcastPushConnection) {
  return class OfflinePushConnection extends WebcastPushConnection {
    connect() {
      return Promise.resolve({ roomId: '1' });
    }
  };
}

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

(async () => {
  const WebcastPushConnection = await loadConnectionClass();
  const OfflinePushConnection = offlineSubclass(WebcastPushConnection);

  await check(
    'a room-user frame with no ranks does not throw and the rest of the batch still emits',
    () => {
      const conn = new OfflinePushConnection('someone', {});
      const seen = [];
      conn.on('roomUser', (event) => seen.push(['roomUser', event.topViewers]));
      conn.on('chat', (event) => seen.push(['chat', event.content]));
      conn.on('like', (event) => seen.push(['like', event.count]));

      const batch = {
        messages: [
          frame('WebcastRoomUserSeqMessage', WebcastRoomUserSeqMessage, roomUserFrame({})),
          frame(
            'WebcastChatMessage',
            WebcastChatMessage,
            protoMessage(WebcastChatMessage, {
              common: protoMessage(CommonMessageData, { method: 'WebcastChatMessage' }),
              user: user('1', 'viewer_a'),
              content: 'queued behind the room-user frame',
            })
          ),
          frame(
            'WebcastLikeMessage',
            WebcastLikeMessage,
            protoMessage(WebcastLikeMessage, {
              common: protoMessage(CommonMessageData, { method: 'WebcastLikeMessage' }),
              user: user('2', 'viewer_b'),
              count: 5,
              total: 7,
            })
          ),
        ],
      };

      assert.doesNotThrow(
        () => conn.processProtoMessageFetchResult(batch),
        'the room-user frame without ranks must not throw out of the batch loop'
      );
      assert.deepStrictEqual(
        seen.map((entry) => entry[0]),
        ['roomUser', 'chat', 'like'],
        'the chat and like messages behind the room-user frame were dropped'
      );
      assert.deepStrictEqual(seen[0][1], [], 'topViewers should be an empty list, not undefined');
      assert.strictEqual(seen[1][1], 'queued behind the room-user frame');
      assert.strictEqual(seen[2][1], 5);

      conn.removeAllListeners();
    }
  );

  await check('a room-user frame that does carry ranks still produces top-viewer data', () => {
    const conn = new OfflinePushConnection('someone', {});
    let roomUser = null;
    conn.on('roomUser', (event) => {
      roomUser = event;
    });

    const rankedFrame = roomUserFrame({
      ranks: [
        protoMessage(Contributor, { user: user('10', 'top_one'), score: '9000', rank: '1' }),
        protoMessage(Contributor, { user: user('11', 'top_two'), score: '4000', rank: '2' }),
      ],
      total: '42',
    });

    assert.doesNotThrow(() =>
      conn.processProtoMessageFetchResult({
        messages: [frame('WebcastRoomUserSeqMessage', WebcastRoomUserSeqMessage, rankedFrame)],
      })
    );

    assert.ok(roomUser, 'roomUser event was not emitted');
    assert.strictEqual(roomUser.topViewers.length, 2, 'both ranked viewers should survive');
    assert.deepStrictEqual(
      roomUser.topViewers.map((viewer) => viewer.user.uniqueId),
      ['top_one', 'top_two']
    );
    // The raw rank list is folded into topViewers on both schemas.
    assert.strictEqual(roomUser.ranks, undefined, 'raw ranks should not leak alongside topViewers');
    assert.strictEqual(roomUser.ranksList, undefined);

    conn.removeAllListeners();
  });

  await check('the daemon wires the vendored connection, not the installed shim', () => {
    const source = fs.readFileSync(path.join(__dirname, '..', 'src', 'index.js'), 'utf8');
    assert.match(
      source,
      /require\(['"]\.\.\/vendor\/tiktok-live-connector-legacy\.mjs['"]\)/,
      'src/index.js no longer imports the vendored legacy connection'
    );
    assert.match(
      source,
      /WebcastPushConnection:\s*PatchedWebcastPushConnection/,
      'src/index.js no longer injects the patched connection class'
    );
  });

  const failed = results.filter((r) => !r.ok);
  console.log(
    `\n${results.length - failed.length}/${results.length} passed` +
      (failed.length ? `, ${failed.length} failed` : '')
  );
  if (failed.length) process.exitCode = 1;
})();
