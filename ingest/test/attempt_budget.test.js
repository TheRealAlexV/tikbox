// Daily connect-attempt budget tests.
//
// The budget is the hard stop that keeps a dead night from spending the whole
// Euler Community allowance (1,500 sign requests/day) before the stream that
// actually matters goes live. It is a rolling 24h count, persisted to disk so a
// restart does not hand back a fresh budget.
//
// Deterministic: the clock is injected, no real time passes.
//
//   node ingest/test/attempt_budget.test.js

'use strict';

const assert = require('node:assert');
const fs = require('node:fs');
const os = require('node:os');
const path = require('node:path');

const {
  AttemptBudget,
  DEFAULT_CAP,
  WINDOW_MS,
} = require(path.join(__dirname, '..', 'src', 'attempt_budget.js'));
const { defaultAttemptBudgetPath } = require(path.join(__dirname, '..', 'src', 'connector.js'));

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

const tmpDir = fs.mkdtempSync(path.join(os.tmpdir(), 'tikbox-budget-'));
const file = path.join(tmpDir, 'nested', 'budget.json');

let clock = 1_760_000_000_000;
const now = () => clock;

check('the default day cap is the measured 100, not the vendor 1500', () => {
  // Euler's anonymous sign server allows 100 sign requests/day per IP; the old
  // 1200 only ever postponed the outage.
  assert.strictEqual(DEFAULT_CAP, 100);
  assert.ok(DEFAULT_CAP <= 1500);
  assert.strictEqual(new AttemptBudget({}).cap, 100);
});

check('a keyed credential gets the Community caps, anonymous keeps the IP caps', () => {
  // 1,500 requests/day is the Community plan the operator holds; the retired
  // 3/30/100 numbers were the anonymous, IP-scoped allowance and refused work
  // the keyed plan allows.
  const keyed = new AttemptBudget({ keyed: true, env: {} });
  assert.strictEqual(keyed.cap, 1500);
  assert.strictEqual(keyed.minuteCap, 5);
  assert.strictEqual(keyed.hourCap, 60);
  const anonymous = new AttemptBudget({ keyed: false, env: {} });
  assert.strictEqual(anonymous.cap, 100);
  assert.strictEqual(anonymous.minuteCap, 3);
  assert.strictEqual(anonymous.hourCap, 30);
  const tuned = new AttemptBudget({
    keyed: true,
    env: {
      TIKBOX_ATTEMPT_CAP: '900',
      TIKBOX_ATTEMPT_MINUTE_CAP: '2',
      TIKBOX_ATTEMPT_HOUR_CAP: '40',
    },
  });
  assert.deepStrictEqual([tuned.cap, tuned.minuteCap, tuned.hourCap], [900, 2, 40]);
});

check('the persisted file lives under data/, never inside node_modules', () => {
  const pKeyless = defaultAttemptBudgetPath('');
  assert.ok(!pKeyless.includes('node_modules'), pKeyless);
  assert.ok(pKeyless.endsWith(path.join('data', 'ingest-attempts-keyless.json')), pKeyless);

  const pWithKey = defaultAttemptBudgetPath('my-secret-euler-key');
  assert.ok(!pWithKey.includes('node_modules'), pWithKey);
  assert.ok(pWithKey.endsWith(path.join('data', 'ingest-attempts-key-147866cb121d.json')), pWithKey);
});

check('attempt cap+1 is refused, with a clear reason and a retry estimate', () => {
  // This case isolates the day window; the minute/hour gates are covered by
  // rate_limit_budget.test.js.
  const budget = new AttemptBudget({ filePath: file, cap: 3, now, minuteCap: Infinity, hourCap: Infinity });
  const allowed = [];
  for (let i = 0; i < 3; i += 1) allowed.push(budget.tryConsume());
  assert.deepStrictEqual(
    allowed.map((r) => [r.allowed, r.used, r.remaining]),
    [
      [true, 1, 2],
      [true, 2, 1],
      [true, 3, 0],
    ]
  );

  const refused = budget.tryConsume();
  assert.strictEqual(refused.allowed, false);
  assert.strictEqual(refused.used, 3);
  assert.strictEqual(refused.remaining, 0);
  assert.strictEqual(refused.reason, 'daily-attempt-budget-exhausted');
  assert.strictEqual(refused.retryAfterMs, WINDOW_MS);
});

check('a restart reloads the spent budget instead of resetting it', () => {
  const reopened = new AttemptBudget({ filePath: file, cap: 3, now, minuteCap: Infinity, hourCap: Infinity });
  assert.strictEqual(reopened.status().used, 3);
  const again = reopened.tryConsume();
  assert.strictEqual(again.allowed, false, 'restart handed back a fresh budget');
  assert.strictEqual(again.reason, 'daily-attempt-budget-exhausted');
});

check('the window rolls: an attempt older than 24h frees a slot', () => {
  clock += WINDOW_MS + 1;
  const later = new AttemptBudget({ filePath: file, cap: 3, now });
  assert.strictEqual(later.status().used, 0, 'stale attempts were not pruned');
  assert.strictEqual(later.tryConsume().allowed, true);
});

check('the rolling window only counts the last 24h, not the total ever', () => {
  clock = 2_000_000_000_000;
  const b = new AttemptBudget({ cap: 2, now });
  assert.strictEqual(b.tryConsume().allowed, true);
  clock += WINDOW_MS / 2;
  assert.strictEqual(b.tryConsume().allowed, true);
  assert.strictEqual(b.tryConsume().allowed, false, 'cap of 2 was not enforced');
  clock += WINDOW_MS / 2 + 1; // first attempt is now outside the window
  const after = b.tryConsume();
  assert.strictEqual(after.allowed, true);
  assert.strictEqual(after.used, 2);
});

check('a cap of 0 or garbage falls back to the default, never to unlimited', () => {
  assert.strictEqual(new AttemptBudget({ cap: 0 }).cap, DEFAULT_CAP);
  assert.strictEqual(new AttemptBudget({ cap: -5 }).cap, DEFAULT_CAP);
  assert.strictEqual(new AttemptBudget({ cap: 'lots' }).cap, DEFAULT_CAP);
});

fs.rmSync(tmpDir, { recursive: true, force: true });

const failed = results.filter((r) => !r.ok);
console.log(`\n${results.length - failed.length} passed, ${failed.length} failed`);
process.exit(failed.length === 0 ? 0 : 1);
