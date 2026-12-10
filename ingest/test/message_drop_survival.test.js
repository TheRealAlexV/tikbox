// Per-message drop survival tests for the vendored legacy shim.
//
// The room-user throw (see room_user_batch_survival.test.js) is fixed, but
// `processProtoMessageFetchResult` used to run its dispatch loop with no
// per-message protection: any other unfamiliar throw would still discard every
// message queued behind it in that fetch batch, while the process stayed
// healthy. These tests pin the second half of the fix:
//
//   * one throwing message costs that message only -- the messages after it in
//     the same batch are still emitted, in order;
//   * the drop is REPORTED, not swallowed: exactly one `message_dropped`
//     diagnostic on the connection's `error` channel, carrying the message type
//     and an error signature (name + first stack frame), never the payload;
//   * the drop is COUNTED in the exported `messageDropStats`;
//   * a clean batch produces neither a diagnostic nor a counter increment.
//
// "Does not throw" alone would pass with a silent catch, which is exactly the
// failure mode this test exists to rule out.
//
// Set TIKBOX_LEGACY_SOURCE=upstream to run the same checks against the installed
// (unpatched) module -- the red baseline.
//
//   node ingest/test/message_drop_survival.test.js

'use strict';

const assert = require('node:assert');
const path = require('node:path');

const {
  WebcastChatMessage,
  WebcastLikeMessage,
  CommonMessageData,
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

// A frame shaped like the library's fetch layer hands it over.
function frame(method, data) {
  return {
    method,
    payload: Buffer.alloc(0),
    decodedData: { type: method, data },
  };
}

function chatFrame(content) {
  return frame(
    'WebcastChatMessage',
    protoMessage(WebcastChatMessage, {
      common: protoMessage(CommonMessageData, { method: 'WebcastChatMessage' }),
      user: user('1', 'viewer_a'),
      content,
    })
  );
}

function likeFrame(count) {
  return frame(
    'WebcastLikeMessage',
    protoMessage(WebcastLikeMessage, {
      common: protoMessage(CommonMessageData, { method: 'WebcastLikeMessage' }),
      user: user('2', 'viewer_b'),
      count,
      total: count,
    })
  );
}

// A message whose body throws when dispatched, at the same point a real
// simplifier bug would: reading the decoded data. `method` stays readable so
// the diagnostic can name the message type.
function throwingFrame(method) {
  const decodedData = {};
  Object.defineProperty(decodedData, 'data', {
    enumerable: true,
    get() {
      throw new TypeError('synthetic message body failure');
    },
  });
  return { method, payload: Buffer.alloc(0), decodedData };
}

// The real class with only connect() stubbed: decoding, dispatch and the
// legacy simplifier are the real code paths, and nothing touches the network.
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
  const legacyModule = await import(LEGACY_MODULE);
  const WebcastPushConnection = legacyModule.WebcastPushConnection;
  const OfflinePushConnection = offlineSubclass(WebcastPushConnection);

  // A missing export is itself a failure: an uncountable drop is an invisible
  // one. Say that plainly instead of dying on `undefined.dropped`.
  function stats() {
    const s = legacyModule.messageDropStats;
    assert.ok(
      s && typeof s.dropped === 'number' && s.byMethod && typeof s.byMethod === 'object',
      'the shim does not export messageDropStats, so a dropped message would be invisible'
    );
    return s;
  }

  await check(
    'a throwing message in the middle of a batch loses only itself, and reports exactly one drop',
    async () => {
      const before = legacyModule.messageDropStats?.dropped ?? 0;
      const conn = new OfflinePushConnection('someone', {});
      const seen = [];
      const diagnostics = [];
      conn.on('chat', (event) => seen.push(['chat', event.content]));
      conn.on('like', (event) => seen.push(['like', event.count]));
      conn.on('error', (err) => diagnostics.push(err));

      const batch = {
        messages: [
          chatFrame('before'),
          throwingFrame('WebcastChatMessage'),
          likeFrame(7),
        ],
      };

      let batchError = null;
      try {
        await conn.processProtoMessageFetchResult(batch);
      } catch (err) {
        batchError = err;
      }
      conn.removeAllListeners();

      assert.deepStrictEqual(
        seen,
        [
          ['chat', 'before'],
          ['like', 7],
        ],
        'the messages around the throwing one must still be emitted, in order'
      );
      assert.strictEqual(
        batchError,
        null,
        `one bad message must not escape the batch: ${batchError && batchError.message}`
      );
      assert.strictEqual(
        diagnostics.length,
        1,
        `exactly one message_dropped diagnostic expected, got ${diagnostics.length}`
      );
      const [diagnostic] = diagnostics;
      assert.strictEqual(diagnostic.code, 'message_dropped');
      assert.strictEqual(
        diagnostic.messageType,
        'WebcastChatMessage',
        'the diagnostic must name the message type'
      );
      assert.match(
        diagnostic.signature,
        /^TypeError at \S/,
        'the signature is the error name plus the first stack frame'
      );
      assert.match(
        diagnostic.signature,
        /:\d+:\d+/,
        'the signature must carry a source location from the first frame'
      );
      assert.ok(
        !diagnostic.message.includes('synthetic message body failure'),
        'the error message text (and any payload value) must not be copied into the diagnostic'
      );
      assert.strictEqual(stats().dropped, before + 1, 'the drop counter must advance by one');
      assert.strictEqual(
        stats().byMethod.WebcastChatMessage,
        1,
        'the drop counter must be broken down by message type'
      );
    }
  );

  await check('a clean batch produces no diagnostic and no counter increment', async () => {
    const before = stats().dropped;
    const beforeByMethod = { ...stats().byMethod };
    const conn = new OfflinePushConnection('someone', {});
    const seen = [];
    const diagnostics = [];
    conn.on('chat', (event) => seen.push(['chat', event.content]));
    conn.on('like', (event) => seen.push(['like', event.count]));
    conn.on('error', (err) => diagnostics.push(err));

    await conn.processProtoMessageFetchResult({
      messages: [chatFrame('one'), chatFrame('two'), likeFrame(3)],
    });
    conn.removeAllListeners();

    assert.deepStrictEqual(seen, [
      ['chat', 'one'],
      ['chat', 'two'],
      ['like', 3],
    ]);
    assert.deepStrictEqual(diagnostics, [], 'a clean batch must not report a drop');
    assert.strictEqual(stats().dropped, before, 'a clean batch must not advance the counter');
    assert.deepStrictEqual(
      { ...stats().byMethod },
      beforeByMethod,
      'a clean batch must not change the per-method counts'
    );
  });

  const failed = results.filter((r) => !r.ok);
  console.log(
    `\n${results.length - failed.length}/${results.length} passed` +
      (failed.length ? `, ${failed.length} failed` : '')
  );
  if (failed.length) process.exitCode = 1;
})();
