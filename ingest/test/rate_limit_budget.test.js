// Multi-window signing budget + server-obeying backoff.
//
// The measured limit (2026-12-09) is Euler Stream's sign server, not TikTok:
// anonymous accounts get 5/min, 30/hour, 100/day keyed on IP, and a rejected
// attempt still spends budget. A restart resets nothing, so the counters have
// to survive one. The 429 body carries `retryAfter` (ms) and `resetTime` (unix
// ms); the daemon must wait at least that long instead of guessing.
//
// Deterministic: the clock is injected and no real time passes.
//
//   node ingest/test/rate_limit_budget.test.js

'use strict';

const assert = require('node:assert');
const fs = require('node:fs');
const os = require('node:os');
const path = require('node:path');

const {
  AttemptBudget,
  DEFAULT_CAP,
  DEFAULT_MINUTE_CAP,
  DEFAULT_HOUR_CAP,
  WINDOW_MS,
} = require(path.join(__dirname, '..', 'src', 'attempt_budget.js'));
const {
  computeBackoffDelayMs,
  classifyConnectError,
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

const tmpDir = fs.mkdtempSync(path.join(os.tmpdir(), 'tikbox-rate-budget-'));
const file = path.join(tmpDir, 'nested', 'budget.json');

const T0 = 1_760_000_000_000;
const clock = { t: T0 };
const now = () => clock.t;

// Advance only as far as the budget says to, so a day's worth of attempts is
// simulated without waiting and without overshooting a window.
function consumeUntil(budget, reason) {
  let allowed = 0;
  for (let i = 0; i < 1000; i += 1) {
    const r = budget.tryConsume();
    if (r.allowed) {
      allowed += 1;
      clock.t += 61_000; // 3/min: one attempt per minute after the first three
      continue;
    }
    if (r.reason === reason) return { allowed, refusal: r };
    assert.ok(r.retryAfterMs >= 0, 'a refusal must estimate when to try again');
    clock.t += Math.max(1_000, r.retryAfterMs);
  }
  throw new Error(`never refused for ${reason} after ${allowed} attempts`);
}

check('the day cap matches the measured server budget, not the vendor 1500', () => {
  assert.strictEqual(DEFAULT_CAP, 100);
  assert.strictEqual(DEFAULT_MINUTE_CAP, 3);
  assert.strictEqual(DEFAULT_HOUR_CAP, 30);
  const b = new AttemptBudget({ now });
  assert.strictEqual(b.cap, 100);
  assert.strictEqual(b.minuteCap, 3);
  assert.strictEqual(b.hourCap, 30);
});

check('retryAfter 20000 waits 20 s when the forced floor is 0, not 900 s', () => {
  const delay = computeBackoffDelayMs(1, 'rate_limited', {
    retryAfterMs: 20_000,
    floorMs: 0,
    now: T0,
  });
  assert.strictEqual(delay, 20_000);
});

check('retryAfter 3600000 waits an hour', () => {
  const delay = computeBackoffDelayMs(1, 'rate_limited', {
    retryAfterMs: 3_600_000,
    floorMs: 0,
    now: T0,
  });
  assert.strictEqual(delay, 3_600_000);
});

check('the 900 s floor still applies by default, but never shortens the server wait', () => {
  assert.ok(computeBackoffDelayMs(1, 'rate_limited', { retryAfterMs: 1_000 }) >= 900_000);
  assert.ok(computeBackoffDelayMs(1, 'rate_limited', { retryAfterMs: 7_200_000 }) >= 7_200_000);
});

check('a later resetTime wins over retryAfter', () => {
  const delay = computeBackoffDelayMs(1, 'rate_limited', {
    retryAfterMs: 20_000,
    resetTime: T0 + 1_800_000,
    floorMs: 0,
    now: T0,
  });
  assert.strictEqual(delay, 1_800_000);
});

check('a SignatureRateLimitError is classified from its own fields', () => {
  const err = new Error('Rate Limited (account_minute)');
  err.name = 'SignatureRateLimitError';
  err.retryAfter = 20_000;
  err.resetTime = T0 + 30_000;
  assert.strictEqual(classifyConnectError(err), 'rate_limited');
  assert.strictEqual(
    classifyConnectError(new Error('Too many connections started, try again later.')),
    'rate_limited'
  );
});

check('a fourth attempt inside a rolling minute is refused', () => {
  clock.t = T0;
  const b = new AttemptBudget({ now, filePath: path.join(tmpDir, 'minute.json') });
  for (let i = 0; i < 3; i += 1) assert.strictEqual(b.tryConsume().allowed, true);
  const fourth = b.tryConsume();
  assert.strictEqual(fourth.allowed, false);
  assert.strictEqual(fourth.reason, 'minute-attempt-budget-exhausted');
  assert.ok(fourth.retryAfterMs > 0 && fourth.retryAfterMs <= 60_000);
});

check('the 31st attempt inside an hour is refused', () => {
  clock.t = T0;
  const b = new AttemptBudget({ now, filePath: path.join(tmpDir, 'hour.json') });
  const { allowed, refusal } = consumeUntil(b, 'hour-attempt-budget-exhausted');
  assert.strictEqual(allowed, 30);
  assert.strictEqual(refusal.reason, 'hour-attempt-budget-exhausted');
});

check('the 101st attempt inside a day is refused', () => {
  clock.t = T0;
  const b = new AttemptBudget({ now, filePath: path.join(tmpDir, 'day.json') });
  const { allowed, refusal } = consumeUntil(b, 'daily-attempt-budget-exhausted');
  assert.strictEqual(allowed, 100);
  assert.strictEqual(refusal.reason, 'daily-attempt-budget-exhausted');
});

check('the budget survives a simulated restart', () => {
  clock.t = T0;
  const p = path.join(tmpDir, 'restart.json');
  const before = new AttemptBudget({ now, filePath: p });
  for (let i = 0; i < 3; i += 1) {
    assert.strictEqual(before.tryConsume().allowed, true);
    clock.t += 61_000;
  }
  clock.t = T0 + 5_000; // restart moments later: the same minute is still spent
  const after = new AttemptBudget({ now, filePath: p });
  assert.strictEqual(after.status().used, 3);
  const again = after.tryConsume();
  assert.strictEqual(again.allowed, false, 'a restart handed back a fresh minute');
  assert.strictEqual(again.used, 3);
});

check('two streams share one budget, not two', () => {
  clock.t = T0;
  const p = path.join(tmpDir, 'shared.json');
  const budgets = [new AttemptBudget({ now, filePath: p }), new AttemptBudget({ now, filePath: p })];
  let allowed = 0;
  for (let i = 0; i < 1000 && allowed < DEFAULT_CAP; i += 1) {
    const r = budgets[i % 2].tryConsume();
    if (r.allowed) {
      allowed += 1;
      clock.t += 61_000;
    } else {
      clock.t += Math.max(1_000, r.retryAfterMs);
    }
  }
  assert.strictEqual(allowed, DEFAULT_CAP, 'the shared day cap must be 100 across both streams');
  const next = budgets[0].tryConsume();
  assert.strictEqual(next.allowed, false);
  assert.strictEqual(next.reason, 'daily-attempt-budget-exhausted');
  assert.strictEqual(JSON.parse(fs.readFileSync(p, 'utf8')).attempts.length, DEFAULT_CAP);
});

check('a persisted next_allowed_at in the future blocks even the first attempt after a restart', () => {
  clock.t = T0;
  const p = path.join(tmpDir, 'next-allowed.json');
  const before = new AttemptBudget({ now, filePath: p });
  before.deferFor(3_600_000);
  clock.t = T0 + 30_000;
  const after = new AttemptBudget({ now, filePath: p });
  const first = after.tryConsume();
  assert.strictEqual(first.allowed, false);
  assert.strictEqual(first.reason, 'next-attempt-not-allowed-yet');
  assert.strictEqual(first.retryAfterMs, 3_570_000);
  clock.t = T0 + 3_600_001;
  assert.strictEqual(after.tryConsume().allowed, true);
});

check('a 429 wait is persisted so a restart cannot ignore it', () => {
  clock.t = T0;
  const p = path.join(tmpDir, 'rate-limit-persist.json');
  const before = new AttemptBudget({ now, filePath: p });
  const delay = computeBackoffDelayMs(1, 'rate_limited', {
    retryAfterMs: 20_000,
    floorMs: 0,
    now: clock.t,
  });
  before.deferFor(delay);
  const after = new AttemptBudget({ now, filePath: p });
  assert.strictEqual(after.status().next_allowed_at, T0 + 20_000);
  assert.strictEqual(after.tryConsume().allowed, false);
});

check('two connectors on one account: the second is refused the account', () => {
  const p = path.join(tmpDir, 'account.json');
  const a = new AttemptBudget({ now, filePath: p });
  const b = new AttemptBudget({ now, filePath: p });
  assert.strictEqual(a.acquireAccount('default'), true);
  assert.strictEqual(b.acquireAccount('second'), false, 'two sockets for one account');
  assert.strictEqual(b.accountOwner(), 'default');
  a.releaseAccount('default');
  assert.strictEqual(b.acquireAccount('second'), true);
});

check('the server snapshot gates a stale or missing local file', async () => {
  clock.t = T0;
  const p = path.join(tmpDir, 'seed.json');
  const b = new AttemptBudget({ now, filePath: p });
  const fakeFetch = async () => ({
    ok: true,
    json: async () => ({
      rate_limits: {
        minute: { remaining: 5, reset_at: T0 + 60_000 },
        hour: { remaining: 30, reset_at: T0 + 3_600_000 },
        day: { remaining: 0, reset_at: T0 + 7_000_000 },
      },
    }),
  });
  const seeded = await b.seedFromRateLimits(fakeFetch);
  assert.strictEqual(seeded.ok, true);
  const first = b.tryConsume();
  assert.strictEqual(first.allowed, false, 'zero server day budget must block despite an empty file');
  assert.strictEqual(first.reason, 'day-server-budget-exhausted');
});

check('an unreachable rate_limits endpoint starts conservative: one attempt, then a 429 teaches the wait', async () => {
  clock.t = T0;
  const p = path.join(tmpDir, 'seed-fail.json');
  const b = new AttemptBudget({ now, filePath: p });
  const seeded = await b.seedFromRateLimits(async () => {
    throw new Error('ECONNREFUSED');
  });
  assert.strictEqual(seeded.ok, false);
  assert.strictEqual(b.tryConsume().allowed, true, 'one attempt is allowed when blind');
  const second = b.tryConsume();
  assert.strictEqual(second.allowed, false, 'optimistic retries must not be allowed');
});

fs.rmSync(tmpDir, { recursive: true, force: true });

const failed = results.filter((r) => !r.ok);
console.log(`\n${results.length - failed.length} passed, ${failed.length} failed`);
process.exit(failed.length === 0 ? 0 : 1);
