// Process-level resilience for crashes inside tiktok-live-connector.
//
// The disease: v2.5.0's legacy message handler calls
// `getTopViewerAttributes(webcastObject.ranksList)` and `ranksList` is
// undefined when a WebcastRoomUserSeqMessage carries no ranks. The throw is
// synchronous, inside the library's own WebSocket message listener, so it
// reaches Node as an uncaughtException and kills the process. systemd restarts
// it, which is a fresh signed TikTok connect against a 5/minute budget; a few
// cycles park the signer for 900s and the stream goes dark.
//
// What this file proves:
//   1. an uncaught throw from a fake library emitter is absorbed by the
//      process-level handler, counted, and schedules no exit;
//   2. signatures are bounded and only the first occurrence logs at warn;
//   3. after an absorbed throw, events going quiet tears the suspect
//      connection down and reconnects through the normal attempt-budget path.
//
//   node ingest/test/crash_guard.test.js

'use strict';

const assert = require('node:assert');
const path = require('node:path');
const { EventEmitter } = require('node:events');

const { CrashGuard, MAX_SIGNATURES } = require(path.join(__dirname, '..', 'src', 'crash_guard.js'));
const { TikTokConnector, QUIET_WINDOW_MS } = require(path.join(__dirname, '..', 'src', 'connector.js'));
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
  return new Promise((resolve) => setImmediate(resolve));
}

// The exact shape observed on the box: first frame is the throw site inside
// the library, and the message text carries no state we should ever log.
function libraryError(frameLine = 'legacy.js:140:20') {
  const err = new Error("Cannot read properties of undefined (reading 'map')");
  err.name = 'TypeError';
  err.stack = [
    "TypeError: Cannot read properties of undefined (reading 'map')",
    `    at getTopViewerAttributes (/home/alex/TikBox/node_modules/tiktok-live-connector/dist/${frameLine})`,
    '    at /home/alex/TikBox/node_modules/tiktok-live-connector/dist/legacy.js:187:24',
    '    at Array.forEach (<anonymous>)',
    '    at WebcastPushConnection.processProtoMessageFetchResult (/home/alex/TikBox/node_modules/tiktok-live-connector/dist/legacy.js:186:24)',
  ].join('\n');
  return err;
}

function fakeLogger() {
  const lines = { warn: [], debug: [], error: [] };
  return {
    lines,
    warn: (...args) => lines.warn.push(args.join(' ')),
    debug: (...args) => lines.debug.push(args.join(' ')),
    error: (...args) => lines.error.push(args.join(' ')),
  };
}

// A fake process: only `on` is needed, and `exit` is injected separately so a
// regression that calls it is observable instead of killing the test runner.
function fakeProcess() {
  const proc = new EventEmitter();
  proc.exit = [];
  return proc;
}

// A fake library socket: the message path is an EventEmitter listener, and a
// throw inside it is routed to the process the same way Node routes it.
class FakeLibrarySocket extends EventEmitter {
  deliver(payload) {
    this.emit('message', payload);
  }
}

function deliverThroughProcess(socket, proc, payload) {
  try {
    socket.deliver(payload);
  } catch (err) {
    proc.emit('uncaughtException', err);
  }
}

// ---------------------------------------------------------------- test 1 ----
function testAbsorber() {
  const logger = fakeLogger();
  const proc = fakeProcess();
  const exits = [];
  const guard = new CrashGuard({ logger, exit: (code) => exits.push(code) });
  guard.install(proc);

  const socket = new FakeLibrarySocket();
  socket.on('message', () => {
    throw libraryError();
  });

  // Must not propagate to the caller and must not exit: an active live room
  // keeps running after the library's own handler blew up.
  deliverThroughProcess(socket, proc, { method: 'WebcastRoomUserSeqMessage' });

  const stats = guard.stats();
  assert.strictEqual(stats.absorbed, 1, 'the throw was not absorbed');
  assert.strictEqual(stats.fatal, 0, 'a library throw was treated as fatal');
  assert.deepStrictEqual(exits, [], 'an exit was scheduled for a library throw');
  assert.strictEqual(logger.lines.warn.length, 1, 'first occurrence must log at warn');
  const line = logger.lines.warn[0];
  assert.match(line, /TypeError/, 'signature must carry the error name');
  assert.match(line, /getTopViewerAttributes/, 'signature must carry the first stack frame');
  assert.match(line, /legacy\.js:140:20/, 'signature must carry the throw location');
  assert.doesNotMatch(line, /reading 'map'/, 'the message value must never be logged');
  assert.strictEqual(stats.signatures.length, 1);

  // A repeat is counted, not re-warned.
  deliverThroughProcess(socket, proc, {});
  const repeated = guard.stats();
  assert.strictEqual(repeated.absorbed, 2, 'the repeat was not counted');
  assert.strictEqual(logger.lines.warn.length, 1, 'a repeat logged at warn again');
  assert.strictEqual(logger.lines.debug.length, 1, 'a repeat did not log at debug');
  assert.match(logger.lines.debug[0], /count=2/);
}

// ---------------------------------------------------------------- test 2 ----
function testSignatureCap() {
  const logger = fakeLogger();
  const exits = [];
  const guard = new CrashGuard({ logger, exit: (code) => exits.push(code), maxSignatures: 3 });
  const proc = fakeProcess();
  guard.install(proc);

  const socket = new FakeLibrarySocket();
  socket.on('message', (err) => {
    throw err;
  });

  for (let i = 0; i < 7; i += 1) {
    const err = libraryError(`legacy.js:${140 + i}:20`);
    try {
      socket.deliver(err);
    } catch (thrown) {
      proc.emit('uncaughtException', thrown);
    }
  }

  const stats = guard.stats();
  assert.strictEqual(stats.absorbed, 7);
  assert.strictEqual(stats.signatures.length, 3, 'stored signatures must be capped');
  assert.ok(guard.maxSignatures <= MAX_SIGNATURES);
  assert.deepStrictEqual(exits, []);
}

// ---------------------------------------------------------------- test 3 ----
async function testQuietReconnectThroughBudget() {
  const delays = [];
  const realSetTimeout = global.setTimeout;
  global.setTimeout = (fn, ms) => {
    delays.push({ fn, ms });
    return delays.length;
  };

  try {
    let now = 1_000_000;
    const instances = [];
    class FakeConnection {
      constructor() {
        instances.push(this);
        this.handlers = {};
        this.disconnected = false;
      }
      on(event, handler) {
        this.handlers[event] = handler;
      }
      connect() {
        return Promise.resolve({ roomId: '123' });
      }
      disconnect() {
        this.disconnected = true;
      }
    }

    const connector = new TikTokConnector({
      streamerHandle: 'someone',
      backendWsUrl: 'ws://127.0.0.1:8980/ingest',
      attemptBudget: new AttemptBudget({ cap: 100 }),
      reconnectIntervalMs: 5_000,
      now: () => now,
      WebcastPushConnection: FakeConnection,
      WebSocket: class {
        on() {}
        close() {}
      },
    });

    connector.start();
    await settle();
    assert.strictEqual(connector.getAttemptBudgetStatus().used, 1);
    assert.strictEqual(instances.length, 1);

    // The library threw inside its message handler. The guard forwards it, and
    // the connector starts a silence watch instead of assuming the socket is
    // healthy.
    connector.noteCaughtLibraryError();
    assert.strictEqual(delays.length, 1, 'no quiet-window watch was scheduled');
    assert.strictEqual(delays[0].ms, QUIET_WINDOW_MS);

    // No event arrives. Time passes beyond the window; the watch fires.
    now += QUIET_WINDOW_MS + 1;
    delays.shift().fn();

    assert.strictEqual(instances[0].disconnected, true, 'suspect connection was not torn down');
    assert.strictEqual(delays.length, 1, 'no reconnect was scheduled through the budget path');
    assert.strictEqual(delays[0].ms, 5_000, 'reconnect ignored the configured/backoff delay');

    // The normal reconnect path is where tryConsume lives.
    delays.shift().fn();
    await settle();
    assert.strictEqual(connector.getAttemptBudgetStatus().used, 2, 'reconnect skipped the attempt budget');
    assert.strictEqual(instances.length, 2, 'a fresh connection was not created');

    connector.stop();
  } finally {
    global.setTimeout = realSetTimeout;
  }
}

// ---------------------------------------------------------------- test 4 ----
async function testEventsResumedKeepsConnection() {
  const delays = [];
  const realSetTimeout = global.setTimeout;
  global.setTimeout = (fn, ms) => {
    delays.push({ fn, ms });
    return delays.length;
  };

  try {
    let now = 2_000_000;
    class FakeConnection {
      constructor() {
        this.handlers = {};
        this.disconnected = false;
      }
      on(event, handler) {
        this.handlers[event] = handler;
      }
      connect() {
        return Promise.resolve({ roomId: '123' });
      }
      disconnect() {
        this.disconnected = true;
      }
    }

    const connector = new TikTokConnector({
      streamerHandle: 'someone',
      backendWsUrl: 'ws://127.0.0.1:8980/ingest',
      attemptBudget: new AttemptBudget({ cap: 100 }),
      reconnectIntervalMs: 5_000,
      now: () => now,
      WebcastPushConnection: FakeConnection,
      WebSocket: class {
        on() {}
        close() {}
      },
    });
    connector.start();
    await settle();

    connector.noteCaughtLibraryError();
    assert.strictEqual(delays.length, 1);

    // A real event arrives after the throw: the connection recovered.
    now += 2_000;
    connector._noteEvent();
    assert.strictEqual(connector.getAttemptBudgetStatus().used, 1, 'a recovered connection reconnected');

    connector.stop();
  } finally {
    global.setTimeout = realSetTimeout;
  }
}

async function main() {
  check('uncaught throw from the library message path is absorbed and counted', testAbsorber);
  check('stored error signatures are capped', testSignatureCap);
  await checkAsync('caught throw followed by silence reconnects through the budget path', testQuietReconnectThroughBudget);
  await checkAsync('events resuming after a caught throw keep the connection', testEventsResumedKeepsConnection);

  const failed = results.filter((r) => !r.ok);
  console.log(`\n${results.length - failed.length} passed, ${failed.length} failed`);
  process.exit(failed.length === 0 ? 0 : 1);
}

main().catch((err) => {
  console.error('test harness crashed:', err);
  process.exit(1);
});
