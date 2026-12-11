// Backoff tests for the TikTok connect retry ladder.
//
// The bug this protects against: a flat 5s retry is 17,280 attempts/day per
// stream, which exhausts Euler's free 1,500/day Community budget in about two
// hours and then stops signing for a room that later goes live.
//
// Everything here is deterministic: the ladder is a pure function, and the
// integration test replaces _scheduleReconnect with a recorder so no real
// timer is ever waited on.
//
//   node ingest/test/backoff.test.js

'use strict';

const assert = require('node:assert');
const path = require('node:path');

const {
  TikTokConnector,
  computeBackoffDelayMs,
  classifyConnectError,
  BACKOFF_STEPS_MS,
  NOT_LIVE_STEPS_MS,
  NOT_LIVE_RECHECK_MS,
  RATE_LIMITED_MIN_MS,
  AUTH_FAILURE_MS,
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

// A budget whose clock only moves when a test says so: the ladder's waits are
// persisted on the budget, so a rapid-fire loop must step past them.
const budgetClock = { t: 1_760_000_000_000 };

function makeConnector(connectImpl, options = {}) {
  const connector = new TikTokConnector({
    streamerHandle: 'someone',
    backendWsUrl: 'ws://127.0.0.1:8980/ingest',
    // in memory, no file
    attemptBudget: new AttemptBudget({ cap: 100, now: () => budgetClock.t }),
    ...options,
  });
  const listeners = new Map();
  connector.WebcastPushConnection = class {
    constructor() {}
    on(event, handler) {
      listeners.set(event, handler);
    }
    connect() {
      return connectImpl();
    }
  };
  const delays = [];
  // Recorder for the ladder-only paths. Timer tests opt out so the real
  // _scheduleReconnect (and its override-vs-floor policy) runs.
  if (options.recordSchedule !== false) {
    connector._scheduleReconnect = (ms) => delays.push(ms);
  }
  // Fire a registered connector event, as the library would.
  const emit = (event, ...args) => {
    const handler = listeners.get(event);
    assert.ok(handler, `no listener registered for ${event}`);
    handler(...args);
  };
  return { connector, delays, emit };
}

// Capture the delay handed to the real setTimeout without waiting on it.
async function withCapturedTimeout(fn) {
  const realSetTimeout = global.setTimeout;
  const delays = [];
  global.setTimeout = (cb, ms) => {
    delays.push(ms);
    return { unref() {} };
  };
  try {
    await fn();
  } finally {
    global.setTimeout = realSetTimeout;
  }
  return delays;
}

function settle() {
  // Let the connect() promise's .then/.catch run.
  return new Promise((resolve) => setImmediate(resolve));
}

async function main() {
  check('an offline room probes after 60s, 2min, then a 5 minute steady step', () => {
    const seq = [1, 2, 3, 4].map((n) => computeBackoffDelayMs(n, 'not_live'));
    assert.deepStrictEqual(seq, [60_000, 120_000, 300_000, 300_000]);
    assert.deepStrictEqual(NOT_LIVE_STEPS_MS, [60_000, 120_000, 300_000]);
  });

  check('a free offline probe settles at 5 minutes, not an hour', () => {
    const seq = [5, 6, 7, 50].map((n) => computeBackoffDelayMs(n, 'not_live'));
    assert.deepStrictEqual(seq, [300_000, 300_000, 300_000, 300_000]);
    assert.strictEqual(NOT_LIVE_RECHECK_MS, 300_000);
    // `not_live` costs no vendor request (the offline check runs before the
    // signed fetch), so this step is a discovery-latency knob, not a saver.
  });

  check('an unknown failure follows the same ladder', () => {
    assert.deepStrictEqual(
      [1, 2, 3, 4, 5].map((n) => computeBackoffDelayMs(n)),
      [60_000, 300_000, 900_000, 3_600_000, 3_600_000]
    );
  });

  check('a rate-limited failure never retries faster than 15 minutes', () => {
    assert.deepStrictEqual(
      [1, 2, 3, 4, 9].map((n) => computeBackoffDelayMs(n, 'rate_limited')),
      [900_000, 900_000, 900_000, 900_000, 900_000]
    );
    assert.strictEqual(RATE_LIMITED_MIN_MS, 900_000);
  });

  check('a bad credential backs off to 1 hour instead of spinning', () => {
    assert.strictEqual(computeBackoffDelayMs(1, 'auth'), AUTH_FAILURE_MS);
    assert.strictEqual(computeBackoffDelayMs(9, 'auth'), 3_600_000);
  });

  check('failures are classified into not_live, rate_limited and auth', () => {
    assert.strictEqual(classifyConnectError(new Error('user is not live')), 'not_live');
    assert.strictEqual(classifyConnectError(new Error('User is offline')), 'not_live');
    assert.strictEqual(classifyConnectError(new Error('HTTP 429 Too Many Requests')), 'rate_limited');
    assert.strictEqual(classifyConnectError({ status: 429, message: 'throttled' }), 'rate_limited');
    assert.strictEqual(classifyConnectError(new Error('401 Unauthorized')), 'auth');
    assert.strictEqual(classifyConnectError(new Error('invalid api key')), 'auth');
    assert.strictEqual(classifyConnectError(new Error('socket hang up')), 'unknown');
  });

  await checkAsync('initTikTokConnection escalates through the ladder on repeated failures', async () => {
    const { connector, delays } = makeConnector(() =>
      Promise.reject(new Error('user is not live'))
    );
    for (let i = 0; i < 5; i += 1) {
      connector.initTikTokConnection();
      await settle();
      const last = delays[delays.length - 1];
      if (last) budgetClock.t += last + 1_000;
    }
    assert.deepStrictEqual(delays, [60_000, 120_000, 300_000, 300_000, 300_000]);
    // Every failure here was `not_live`, which costs the vendor nothing, so the
    // charges were refunded: the day budget is untouched.
    const status = connector.getAttemptBudgetStatus();
    assert.strictEqual(status.used, 0);
    assert.strictEqual(status.refunded_today, 5);
  });

  await checkAsync('a successful connect resets the backoff to the fast step', async () => {
    let fail = true;
    const { connector, delays } = makeConnector(() =>
      fail ? Promise.reject(new Error('user is not live')) : Promise.resolve({ roomId: '1' })
    );
    for (let i = 0; i < 3; i += 1) {
      connector.initTikTokConnection();
      await settle();
      const last = delays[delays.length - 1];
      if (last) budgetClock.t += last + 1_000;
    }
    assert.strictEqual(connector._consecutiveFailures, 3);

    fail = false;
    connector.initTikTokConnection();
    await settle();
    assert.strictEqual(connector._consecutiveFailures, 0);
    assert.strictEqual(connector.isConnectedToTiktok, true);

    fail = true;
    connector.initTikTokConnection();
    await settle();
    assert.deepStrictEqual(delays, [60_000, 120_000, 300_000, 60_000]);
  });

  await checkAsync('a rate-limited failure jumps straight to the 15 minute floor', async () => {
    const { connector, delays } = makeConnector(() =>
      Promise.reject(new Error('rate limit exceeded'))
    );
    connector.initTikTokConnection();
    await settle();
    assert.deepStrictEqual(delays, [900_000]);
    assert.strictEqual(connector._lastFailureClass, 'rate_limited');
  });

  await checkAsync('an exhausted budget refuses the attempt before it reaches the vendor', async () => {
    let connects = 0;
    const connector = new TikTokConnector({
      streamerHandle: 'someone',
      backendWsUrl: 'ws://127.0.0.1:8980/ingest',
      attemptBudget: new AttemptBudget({ cap: 1 }),
    });
    connector.WebcastPushConnection = class {
      constructor() {}
      on() {}
      connect() {
        connects += 1;
        return Promise.resolve({ roomId: '1' });
      }
    };
    const delays = [];
    connector._scheduleReconnect = (ms) => delays.push(ms);

    connector.initTikTokConnection();
    await settle();
    connector.initTikTokConnection(); // budget is spent, must not construct or connect
    await settle();

    assert.strictEqual(connects, 1, 'the capped connector still hit TikTok');
    // The refusal waits for the spent day window to roll, not a guessed constant.
    assert.ok(delays[0] > 23 * 60 * 60 * 1000, `expected the day window, saw ${delays[0]}`);
    assert.deepStrictEqual(connector.getAttemptBudgetStatus().remaining, 0);
  });

  await checkAsync('a disconnected carrying a rate-limit reason waits >= 15 min', async () => {
    const { connector, delays, emit } = makeConnector(() => Promise.resolve({ roomId: '1' }));
    connector.initTikTokConnection();
    await settle();
    emit('disconnected', { code: 1006, reason: 'rate limit exceeded' });
    assert.deepStrictEqual(delays, [RATE_LIMITED_MIN_MS]);
    assert.ok(delays[0] >= RATE_LIMITED_MIN_MS, `waited ${delays[0]}ms`);
  });

  await checkAsync('a disconnected with a generic reason keeps the normal ladder', async () => {
    const { connector, delays, emit } = makeConnector(() => Promise.resolve({ roomId: '1' }));
    connector.initTikTokConnection();
    await settle();
    emit('disconnected', { code: 1000, reason: 'socket closed' });
    assert.deepStrictEqual(delays, [BACKOFF_STEPS_MS[0]]);
  });

  await checkAsync('a reason-less disconnected inherits the last connect rejection class', async () => {
    const { connector, delays, emit } = makeConnector(() =>
      Promise.reject(new Error('rate limit exceeded'))
    );
    connector.initTikTokConnection();
    await settle();
    assert.deepStrictEqual(delays, [RATE_LIMITED_MIN_MS], 'connect rejection must hit the floor');
    emit('disconnected'); // no reason: must not fall back to the 15s ladder
    assert.deepStrictEqual(delays, [RATE_LIMITED_MIN_MS, RATE_LIMITED_MIN_MS]);
  });

  await checkAsync('a 5s override with a rate-limited rejection still waits >= 15 min', async () => {
    const { connector } = makeConnector(
      () => Promise.reject(new Error('429 too many requests')),
      { reconnectIntervalMs: 5_000, recordSchedule: false }
    );
    const delays = await withCapturedTimeout(async () => {
      connector.initTikTokConnection();
      await settle();
    });
    assert.strictEqual(delays.length, 1);
    assert.ok(
      delays[0] >= RATE_LIMITED_MIN_MS,
      `waited ${delays[0]}ms, expected >= ${RATE_LIMITED_MIN_MS}ms`
    );
  });

  await checkAsync('a 5s override is honoured for a non-rate-limited class', async () => {
    const { connector } = makeConnector(
      () => Promise.reject(new Error('room is offline')),
      { reconnectIntervalMs: 5_000, recordSchedule: false }
    );
    const delays = await withCapturedTimeout(async () => {
      connector.initTikTokConnection();
      await settle();
    });
    assert.deepStrictEqual(delays, [5_000]);
  });

  const failed = results.filter((r) => !r.ok);
  console.log(`\n${results.length - failed.length} passed, ${failed.length} failed`);
  process.exit(failed.length === 0 ? 0 : 1);
}

main().catch((err) => {
  console.error('test harness crashed:', err);
  process.exit(1);
});
