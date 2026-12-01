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

function makeConnector(connectImpl) {
  const connector = new TikTokConnector({
    streamerHandle: 'someone',
    backendWsUrl: 'ws://127.0.0.1:8980/ingest',
    attemptBudget: new AttemptBudget({ cap: 100 }), // in memory, no file
  });
  connector.WebcastPushConnection = class {
    constructor() {}
    on() {}
    connect() {
      return connectImpl();
    }
  };
  const delays = [];
  connector._scheduleReconnect = (ms) => delays.push(ms);
  return { connector, delays };
}

function settle() {
  // Let the connect() promise's .then/.catch run.
  return new Promise((resolve) => setImmediate(resolve));
}

async function main() {
  check('the first four failures use 15s, 30s, 60s, 120s', () => {
    const seq = [1, 2, 3, 4].map((n) => computeBackoffDelayMs(n, 'not_live'));
    assert.deepStrictEqual(seq, [15_000, 30_000, 60_000, 120_000]);
    assert.deepStrictEqual(seq, BACKOFF_STEPS_MS);
  });

  check('an offline room settles at a 10 minute recheck, not a 5s hammer', () => {
    const seq = [5, 6, 7, 50].map((n) => computeBackoffDelayMs(n, 'not_live'));
    assert.deepStrictEqual(seq, [600_000, 600_000, 600_000, 600_000]);
    assert.strictEqual(NOT_LIVE_RECHECK_MS, 600_000);
    // 5s flat would be 17,280/day. 10 min once settled is at most 144/day.
    assert.ok(86_400_000 / NOT_LIVE_RECHECK_MS <= 144);
  });

  check('an unknown failure follows the same ladder', () => {
    assert.deepStrictEqual(
      [1, 2, 3, 4, 5].map((n) => computeBackoffDelayMs(n)),
      [15_000, 30_000, 60_000, 120_000, 600_000]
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
    }
    assert.deepStrictEqual(delays, [15_000, 30_000, 60_000, 120_000, 600_000]);
    assert.strictEqual(connector.getAttemptBudgetStatus().used, 5);
  });

  await checkAsync('a successful connect resets the backoff to the fast step', async () => {
    let fail = true;
    const { connector, delays } = makeConnector(() =>
      fail ? Promise.reject(new Error('user is not live')) : Promise.resolve({ roomId: '1' })
    );
    for (let i = 0; i < 3; i += 1) {
      connector.initTikTokConnection();
      await settle();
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
    assert.deepStrictEqual(delays, [15_000, 30_000, 60_000, 15_000]);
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
    assert.deepStrictEqual(delays, [NOT_LIVE_RECHECK_MS]);
    assert.deepStrictEqual(connector.getAttemptBudgetStatus().remaining, 0);
  });

  const failed = results.filter((r) => !r.ok);
  console.log(`\n${results.length - failed.length} passed, ${failed.length} failed`);
  process.exit(failed.length === 0 ? 0 : 1);
}

main().catch((err) => {
  console.error('test harness crashed:', err);
  process.exit(1);
});
