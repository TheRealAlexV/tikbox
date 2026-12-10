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
//   3. an absorbed throw is a log line and a status note only: 60s of silence
//      after it neither reconnects nor touches the persisted budget;
//   4. an event after an absorbed throw clears the suspect note;
//   5. a genuine library `disconnected` DOES reconnect, through the budget;
//   6. the 15-minute teardown-reconnect floor holds when two teardowns are
//      requested back to back.
//
//   node ingest/test/crash_guard.test.js

'use strict';

const assert = require('node:assert');
const path = require('node:path');
const fs = require('node:fs');
const os = require('node:os');
const { EventEmitter } = require('node:events');

const { CrashGuard, MAX_SIGNATURES } = require(path.join(__dirname, '..', 'src', 'crash_guard.js'));
const {
  TikTokConnector,
  TEARDOWN_RECONNECT_FLOOR_MS,
} = require(path.join(__dirname, '..', 'src', 'connector.js'));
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

// ------------------------------------------------------- connector harness ---
function tmpBudgetPath() {
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), 'tikbox-budget-'));
  return path.join(dir, 'attempts.json');
}

function makeHarness(budgetPath) {
  const instances = [];
  const clock = { now: 1_000_000 };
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
    attemptBudget: new AttemptBudget({ cap: 100, filePath: budgetPath, now: () => clock.now }),
    reconnectIntervalMs: 5_000,
    now: () => clock.now,
    WebcastPushConnection: FakeConnection,
    WebSocket: class {
      on() {}
      close() {}
    },
  });
  return { connector, instances, clock };
}

// Deterministic timers: nothing sleeps, and each scheduled callback is visible.
async function withFakeTimers(fn) {
  const realSetTimeout = global.setTimeout;
  const realClearTimeout = global.clearTimeout;
  const timers = [];
  global.setTimeout = (cb, ms) => {
    timers.push({ fn: cb, ms });
    return timers.length;
  };
  global.clearTimeout = () => {};
  try {
    return await fn(timers);
  } finally {
    global.setTimeout = realSetTimeout;
    global.clearTimeout = realClearTimeout;
  }
}

// ---------------------------------------------------------------- test 3 ----
// An absorbed throw is not evidence that the socket died. A live room goes
// quiet for minutes at a time; silence must never spend money.
async function testSilenceAfterThrowDoesNotReconnect() {
  await withFakeTimers(async (timers) => {
    const budgetPath = tmpBudgetPath();
    const { connector, instances, clock } = makeHarness(budgetPath);
    connector.start();
    await settle();
    assert.strictEqual(connector.getAttemptBudgetStatus().used, 1);
    const fileBefore = fs.readFileSync(budgetPath, 'utf8');

    connector.noteCaughtLibraryError();
    assert.strictEqual(timers.length, 0, 'an absorbed throw scheduled a timer');
    assert.strictEqual(connector.getStatus().state, 'suspect', 'the throw was not reported as suspect');

    // A full minute of silence. Fire anything that might have been scheduled.
    clock.now += 60_000;
    for (const timer of timers.slice()) timer.fn();
    await settle();

    assert.strictEqual(instances.length, 1, 'silence after an absorbed throw reconnected');
    assert.strictEqual(instances[0].disconnected, false, 'silence tore the connection down');
    assert.strictEqual(
      connector.getAttemptBudgetStatus().used,
      1,
      'silence after an absorbed throw consumed budget'
    );
    assert.strictEqual(
      fs.readFileSync(budgetPath, 'utf8'),
      fileBefore,
      'the persisted budget file was touched'
    );

    connector.stop();
  });
}

// ---------------------------------------------------------------- test 4 ----
// A real event proves the connection is alive; the suspect note clears.
async function testEventClearsSuspect() {
  await withFakeTimers(async () => {
    const { connector, clock } = makeHarness(tmpBudgetPath());
    connector.start();
    await settle();

    connector.noteCaughtLibraryError();
    assert.strictEqual(connector.getStatus().state, 'suspect');
    assert.strictEqual(connector.getStatus().suspect, true);

    clock.now += 2_000;
    connector._noteEvent();

    assert.strictEqual(connector.getStatus().state, 'connected', 'an event left the stream suspect');
    assert.strictEqual(connector.getStatus().suspect, false);
    assert.strictEqual(connector.getAttemptBudgetStatus().used, 1, 'a recovered connection reconnected');

    connector.stop();
  });
}

// ---------------------------------------------------------------- test 5 ----
// The library reports a dead socket itself; that reconnect is the paid path
// and must pass through the persisted attempt budget.
async function testGenuineDisconnectReconnectsThroughBudget() {
  await withFakeTimers(async (timers) => {
    const budgetPath = tmpBudgetPath();
    const { connector, instances, clock } = makeHarness(budgetPath);
    connector.start();
    await settle();
    assert.strictEqual(connector.getAttemptBudgetStatus().used, 1);

    clock.now += 1_000;
    instances[0].handlers.disconnected({ code: 4000, reason: '' });
    assert.strictEqual(timers.length, 1, 'a genuine disconnect scheduled no reconnect');

    // Honour the wait the failure ladder persisted (first step: 60s) before
    // the timer re-enters the budget gate.
    clock.now += 60_001;
    timers.shift().fn();
    await settle();

    assert.strictEqual(
      connector.getAttemptBudgetStatus().used,
      2,
      'the reconnect skipped the attempt budget'
    );
    const persisted = JSON.parse(fs.readFileSync(budgetPath, 'utf8'));
    assert.strictEqual(persisted.attempts.length, 2, 'the reconnect was not persisted');

    connector.stop();
  });
}

// ---------------------------------------------------------------- test 6 ----
// The escape hatch: even if a future caller asks to tear down, at most one
// teardown-triggered reconnect per 15 minutes per stream, through the budget.
async function testTeardownReconnectFloor() {
  await withFakeTimers(async (timers) => {
    const budgetPath = tmpBudgetPath();
    const { connector, instances, clock } = makeHarness(budgetPath);
    connector.start();
    await settle();

    assert.strictEqual(
      connector.requestTeardownReconnect('first'),
      true,
      'the first teardown was refused'
    );
    assert.strictEqual(timers.length, 1, 'the first teardown scheduled no reconnect');

    // Back to back: the floor refuses the second before it reaches the budget.
    assert.strictEqual(
      connector.requestTeardownReconnect('second'),
      false,
      'a second teardown inside the 15-minute floor was allowed'
    );
    assert.strictEqual(timers.length, 1, 'the refused teardown scheduled another reconnect');

    clock.now += timers[0].ms + 1;
    timers.shift().fn();
    await settle();
    assert.strictEqual(connector.getAttemptBudgetStatus().used, 2);
    const persisted = JSON.parse(fs.readFileSync(budgetPath, 'utf8'));
    assert.strictEqual(
      persisted.attempts.length,
      2,
      'the escape-hatch reconnect did not go through the persisted budget'
    );

    // Once the floor has elapsed, a later teardown is allowed again.
    clock.now += TEARDOWN_RECONNECT_FLOOR_MS;
    assert.strictEqual(
      connector.requestTeardownReconnect('after the floor'),
      true,
      'the floor never expires'
    );
    assert.strictEqual(timers.length, 1);

    connector.stop();
  });
}

async function main() {
  check('uncaught throw from the library message path is absorbed and counted', testAbsorber);
  check('stored error signatures are capped', testSignatureCap);
  await checkAsync(
    'absorbed throw + 60s silence does not reconnect or spend budget',
    testSilenceAfterThrowDoesNotReconnect
  );
  await checkAsync('an event after an absorbed throw clears the suspect note', testEventClearsSuspect);
  await checkAsync(
    'genuine library disconnect reconnects through the budget',
    testGenuineDisconnectReconnectsThroughBudget
  );
  await checkAsync('teardown reconnect is floored at 15 minutes per stream', testTeardownReconnectFloor);

  const failed = results.filter((r) => !r.ok);
  console.log(`\n${results.length - failed.length} passed, ${failed.length} failed`);
  process.exit(failed.length === 0 ? 0 : 1);
}

main().catch((err) => {
  console.error('test harness crashed:', err);
  process.exit(1);
});
