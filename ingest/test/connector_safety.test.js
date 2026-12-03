// Regression tests for two connector defects.
//
// 1. `_lastError` is published as `last_error` in the status frame, which the
//    settings page and /api/ingest/streams render. It must be redacted before
//    it is stored, so no display path can publish a raw signed URL.
// 2. The standalone WebSocket reconnect used a bare setTimeout with no
//    `_stopped` guard, so stop() could not cancel it and a deliberately
//    stopped connector came back three seconds later.
//
//   node ingest/test/connector_safety.test.js

'use strict';

const assert = require('node:assert');
const path = require('node:path');

const { TikTokConnector } = require(path.join(__dirname, '..', 'src', 'connector.js'));
const { AttemptBudget } = require(path.join(__dirname, '..', 'src', 'attempt_budget.js'));

const results = [];
function check(name, fn) {
  try {
    fn();
    results.push({ name, ok: true });
    console.log(`ok   ${name}`);
  } catch (err) {
    results.push({ name, ok: false, err });
    console.log(`FAIL ${name}\n     ${err.message}`);
  }
}

async function checkAsync(name, fn) {
  try {
    await fn();
    results.push({ name, ok: true });
    console.log(`ok   ${name}`);
  } catch (err) {
    results.push({ name, ok: false, err });
    console.log(`FAIL ${name}\n     ${err.message}`);
  }
}

function settle() {
  // Let the connect() promise's .then/.catch run.
  return new Promise((resolve) => setImmediate(resolve));
}

// A realistic signed URL: 64 hex characters under the key the library uses.
const SECRET = '9f3a'.repeat(16);
const SIGNED_URL = `https://api.eulerstream.com/webcast/enter?signApiKey=${SECRET}&room_id=12345`;
const FAILURE_TEXT = `handshake failed (HTTP 401) for ${SIGNED_URL}`;

class FakeWebSocket {
  constructor(url, options) {
    this.url = url;
    this.options = options;
    this.handlers = {};
    FakeWebSocket.instances.push(this);
  }

  on(event, fn) {
    this.handlers[event] = fn;
  }

  close() {
    if (this.handlers.close) this.handlers.close();
  }
}
FakeWebSocket.instances = [];

function makeConnector(overrides = {}) {
  return new TikTokConnector({
    streamerHandle: 'someone',
    backendWsUrl: 'ws://127.0.0.1:1/ingest',
    ingestToken: 'ingest-token-for-tests',
    attemptBudget: new AttemptBudget({ cap: 100 }),
    WebSocket: FakeWebSocket,
    ...overrides,
  });
}

async function main() {
  await checkAsync('a connect error is redacted before it is stored as last_error', async () => {
    class FailingConnection {
      constructor() {}
      on() {}
      connect() {
        return Promise.reject(new Error(FAILURE_TEXT));
      }
      disconnect() {}
    }
    const connector = makeConnector({ WebcastPushConnection: FailingConnection });
    connector.initTikTokConnection();
    await settle();
    if (connector._reconnectTimer) {
      clearTimeout(connector._reconnectTimer);
      connector._reconnectTimer = null;
    }

    assert.ok(connector._lastError, 'no last_error was stored');
    assert.ok(
      !connector._lastError.includes(SECRET),
      `the raw key reached _lastError: ${connector._lastError}`
    );
    assert.ok(
      !connector.getStatus().last_error.includes(SECRET),
      `the raw key reached the status frame: ${connector.getStatus().last_error}`
    );
    assert.ok(
      connector._lastError.includes('handshake failed') &&
        connector._lastError.includes('room_id=12345'),
      `the diagnostic part of the message was lost: ${connector._lastError}`
    );
  });

  check('stop() schedules no standalone WebSocket reconnect', () => {
    FakeWebSocket.instances.length = 0;
    const connector = makeConnector();
    connector.initWebSocket();
    assert.strictEqual(FakeWebSocket.instances.length, 1, 'connector did not open its socket');

    const realSetTimeout = global.setTimeout;
    let scheduled = 0;
    global.setTimeout = () => {
      scheduled += 1;
      return 0;
    };
    try {
      connector.stop();
    } finally {
      global.setTimeout = realSetTimeout;
    }

    assert.strictEqual(
      scheduled,
      0,
      'stop() scheduled a reconnect that can resurrect the socket'
    );
  });

  check('stop() cancels a standalone reconnect already queued by a close', () => {
    FakeWebSocket.instances.length = 0;
    const connector = makeConnector();
    connector.initWebSocket();
    const ws = FakeWebSocket.instances[0];

    const realSetTimeout = global.setTimeout;
    const realClearTimeout = global.clearTimeout;
    let pending = null;
    const cleared = [];
    global.setTimeout = (fn) => {
      pending = fn;
      return 4242;
    };
    global.clearTimeout = (id) => {
      cleared.push(id);
    };
    let fire;
    try {
      ws.handlers.close(); // the socket dropped before stop()
      fire = pending;
      connector.stop(); // ...and stop() must cancel that reconnect
    } finally {
      global.setTimeout = realSetTimeout;
      global.clearTimeout = realClearTimeout;
    }

    assert.ok(fire, 'the close did not queue a reconnect (test setup)');
    assert.deepStrictEqual(cleared, [4242], 'stop() did not clear the queued reconnect timer');
    const opened = FakeWebSocket.instances.length;
    fire(); // a timer that fires in the same tick as stop() must not reconnect
    assert.strictEqual(
      FakeWebSocket.instances.length,
      opened,
      'a stopped connector reopened its socket'
    );
  });

  const failed = results.filter((r) => !r.ok);
  console.log(`\n${results.length - failed.length} passed, ${failed.length} failed`);
  process.exit(failed.length === 0 ? 0 : 1);
}

main().catch((err) => {
  console.error('test harness crashed:', err);
  process.exit(1);
});
