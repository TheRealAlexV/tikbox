// Free attempts must be free, and a keyed budget must keep its key.
//
// Two self-inflicted accounting defects measured against the vendor:
//   * seedFromRateLimits() called webcast/rate_limits with no key, so a keyed
//     1,500/day allowance was silently clamped to the anonymous ~93/day;
//   * tryConsume() charged before every attempt, outcome-blind, so an offline
//     room's recheck -- which costs the vendor nothing (the offline check runs
//     before the signed fetch) -- burned the local day budget.
//
// The gate stays: charge before the attempt, then refund exactly once when the
// attempt turned out to be free (`not_live`), and never refund a connection.
//
// Deterministic: injected clock, a local mock rate_limits server, stubbed
// vendor connection. No real time passes and nothing touches the network.
//
//   node ingest/test/budget_refund.test.js

'use strict';

const assert = require('node:assert');
const fs = require('node:fs');
const http = require('node:http');
const os = require('node:os');
const path = require('node:path');

const {
  AttemptBudget,
  KEYED_CAP,
} = require(path.join(__dirname, '..', 'src', 'attempt_budget.js'));
const {
  TikTokConnector,
  computeBackoffDelayMs,
  DEFAULT_OFFLINE_RECHECK_MS,
} = require(path.join(__dirname, '..', 'src', 'connector.js'));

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

// A real HTTP server so the request the budget builds is observed as sent:
// a stub fetch could hide a missing header.
function startLimitsServer(handler) {
  const seen = [];
  const server = http.createServer((req, res) => {
    seen.push({ url: req.url, headers: req.headers });
    handler(req, res);
  });
  return new Promise((resolve) => {
    server.listen(0, '127.0.0.1', () => {
      const { port } = server.address();
      resolve({
        url: `http://127.0.0.1:${port}/webcast/rate_limits`,
        seen,
        close: () => new Promise((done) => server.close(done)),
      });
    });
  });
}

// A connector whose vendor socket never touches the network. `connects` counts
// real attempts, and `pend` lets a test hold a connect() open to supersede it.
function makeConnector({ budget, now, connect } = {}) {
  const state = { connects: 0, delays: [] };
  const connector = new TikTokConnector({
    streamId: 'default',
    streamerHandle: 'someone',
    backendWsUrl: 'ws://127.0.0.1:8980/ingest',
    attemptBudget: budget,
    now,
  });
  connector.WebcastPushConnection = class {
    constructor() {}
    on() {}
    connect() {
      state.connects += 1;
      return connect ? connect(state.connects) : Promise.resolve({ roomId: '1' });
    }
  };
  connector._scheduleReconnect = (ms) => state.delays.push(ms);
  return { connector, state };
}

async function main() {
  let clock = 1_767_000_000_000;
  const now = () => clock;
  const savedLimitsUrl = process.env.TIKBOX_RATE_LIMITS_URL;
  const savedRecheck = process.env.TIKBOX_OFFLINE_RECHECK_MS;

  // --- 1. A keyed seed authenticates and adopts the keyed windows ----------
  await checkAsync('a keyed seed sends x-api-key and adopts the 1,500/day windows', async () => {
    const limits = await startLimitsServer((req, res) => {
      res.writeHead(200, { 'content-type': 'application/json' });
      res.end(
        JSON.stringify({
          rate_limits: {
            minute: { remaining: 4, reset_at: now() + 60_000 },
            hour: { remaining: 59, reset_at: now() + 3_600_000 },
            day: { remaining: 1_499, reset_at: now() + 86_400_000 },
          },
        })
      );
    });
    try {
      process.env.TIKBOX_RATE_LIMITS_URL = limits.url;
      const budget = new AttemptBudget({ now, keyed: true, apiKey: 'euler-key-abc' });
      const seeded = await budget.seedFromRateLimits(globalThis.fetch);
      assert.strictEqual(seeded.ok, true, 'a keyed seed must succeed');
      assert.strictEqual(limits.seen.length, 1);
      assert.strictEqual(
        limits.seen[0].headers['x-api-key'],
        'euler-key-abc',
        'the vendor call must be authenticated with the credential key'
      );
      const status = budget.status();
      assert.strictEqual(status.cap, KEYED_CAP, 'a keyed credential keeps 1,500/day');
      assert.strictEqual(status.server_budget.day.remaining, 1_499, 'the keyed day window is adopted');
      assert.strictEqual(status.seed_error, null);
    } finally {
      if (savedLimitsUrl === undefined) delete process.env.TIKBOX_RATE_LIMITS_URL;
      else process.env.TIKBOX_RATE_LIMITS_URL = savedLimitsUrl;
      await limits.close();
    }
  });

  // --- 2. A failed keyed seed must never look anonymous -------------------
  await checkAsync('a failed keyed seed does not fall back to anonymous windows', async () => {
    const limits = await startLimitsServer((req, res) => {
      res.writeHead(503, { 'content-type': 'text/plain' });
      res.end('unavailable');
    });
    try {
      process.env.TIKBOX_RATE_LIMITS_URL = limits.url;
      delete process.env.TIKBOX_ATTEMPT_CAP;
      const budget = new AttemptBudget({ now, keyed: true, apiKey: 'euler-key-abc' });
      const seeded = await budget.seedFromRateLimits(globalThis.fetch);
      assert.strictEqual(seeded.ok, false);
      const status = budget.status();
      assert.strictEqual(status.cap, KEYED_CAP, 'the local keyed cap governs');
      assert.strictEqual(status.server_budget, null, 'no invented server windows');
      assert.strictEqual(status.remaining_day, KEYED_CAP, 'the day cap is not clamped to an anonymous number');
      assert.notStrictEqual(status.remaining_day, 93);
      assert.ok(status.seed_error, 'the failure is surfaced, not swallowed');
    } finally {
      if (savedLimitsUrl === undefined) delete process.env.TIKBOX_RATE_LIMITS_URL;
      else process.env.TIKBOX_RATE_LIMITS_URL = savedLimitsUrl;
      await limits.close();
    }
  });

  // --- 3. A free probe is refunded ---------------------------------------
  check('a not_live attempt leaves remaining_day unchanged', () => {
    const budget = new AttemptBudget({ now });
    const before = budget.status().remaining_day;
    const verdict = budget.tryConsume();
    assert.strictEqual(verdict.allowed, true);
    assert.ok(verdict.attempt_id, 'the charge carries an id so it can be refunded once');
    assert.strictEqual(budget.status().remaining_day, before - 1, 'the gate charges before the attempt');
    assert.strictEqual(budget.refund(verdict.attempt_id), true);
    const after = budget.status();
    assert.strictEqual(after.remaining_day, before, 'an offline probe costs no local budget');
    assert.strictEqual(after.used, before === budget.cap ? 0 : after.used);
    assert.strictEqual(after.refunded_today, 1);
  });

  // --- 4. A connection is never refunded ---------------------------------
  await checkAsync('a successful connect is not refunded', async () => {
    const budget = new AttemptBudget({ now });
    const { connector } = makeConnector({ budget, now });
    connector.initTikTokConnection();
    await settle();
    assert.strictEqual(connector.isConnectedToTiktok, true);
    const status = connector.getStatus();
    assert.strictEqual(status.attempts_used_today, 1, 'the successful attempt stays charged');
    assert.strictEqual(status.refunded_today, 0);
  });

  // --- 5. Refund exactly once -------------------------------------------
  check('two refunds for one attempt change the count once', () => {
    const budget = new AttemptBudget({ now });
    const verdict = budget.tryConsume();
    assert.strictEqual(budget.refund(verdict.attempt_id), true);
    assert.strictEqual(budget.refund(verdict.attempt_id), false, 'a refund is not repeatable');
    const status = budget.status();
    assert.strictEqual(status.refunded_today, 1);
    assert.strictEqual(status.remaining_day, budget.cap - 0);
  });

  // --- 6. The offline ladder bottoms out in minutes, not an hour ---------
  check('the offline ladder is 60s, 2m, 5m, then 5m steady', () => {
    const seq = [1, 2, 3, 4, 5, 50].map((n) => computeBackoffDelayMs(n, 'not_live'));
    assert.deepStrictEqual(seq, [60_000, 120_000, 300_000, 300_000, 300_000, 300_000]);
    assert.strictEqual(DEFAULT_OFFLINE_RECHECK_MS, 300_000);
    assert.strictEqual(computeBackoffDelayMs(9, 'not_live'), 300_000);
  });

  check('the steady offline recheck is env-overridable', () => {
    const env = { TIKBOX_OFFLINE_RECHECK_MS: '120000' };
    assert.strictEqual(computeBackoffDelayMs(9, 'not_live', { env }), 120_000);
    // The first three steps stay short whatever the steady interval is.
    assert.deepStrictEqual(
      [1, 2, 3].map((n) => computeBackoffDelayMs(n, 'not_live', { env })),
      [60_000, 120_000, 300_000]
    );
  });

  // --- 7. A superseded in-flight attempt leaves no charge behind ---------
  await checkAsync('a superseded in-flight attempt is refunded, not double charged', async () => {
    let releaseFirst;
    const budget = new AttemptBudget({ now });
    const { connector } = makeConnector({
      budget,
      now,
      connect: (n) => {
        if (n === 1) {
          return new Promise((resolve, reject) => {
            releaseFirst = reject;
          });
        }
        return new Promise(() => {}); // second attempt stays in flight
      },
    });
    connector.initTikTokConnection();
    await settle();
    assert.strictEqual(budget.status().used, 1);

    connector.initTikTokConnection(); // supersedes attempt 1, charges attempt 2
    await settle();
    const afterSupersede = budget.status();
    assert.strictEqual(afterSupersede.used, 1, 'the superseded charge is refunded before the new one');
    assert.strictEqual(afterSupersede.refunded_today, 1);

    releaseFirst(new Error('user is not live')); // the stale attempt settles late
    await settle();
    const afterLate = budget.status();
    assert.strictEqual(afterLate.used, 1, 'the stale settlement must not refund the live attempt');
    assert.strictEqual(afterLate.refunded_today, 1, 'and must not refund twice');
  });

  if (savedRecheck === undefined) delete process.env.TIKBOX_OFFLINE_RECHECK_MS;
  else process.env.TIKBOX_OFFLINE_RECHECK_MS = savedRecheck;

  const failed = results.filter((r) => !r.ok);
  console.log(`\n${results.length - failed.length} passed, ${failed.length} failed`);
  process.exit(failed.length === 0 ? 0 : 1);
}

main().catch((err) => {
  console.error('test harness crashed:', err);
  process.exit(1);
});
