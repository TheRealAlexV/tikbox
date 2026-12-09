// Shared-credential budget tests: one Euler key, one allowance.
//
// Euler's free tier is 1,500 sign requests/day PER API KEY, but the daemon's cap
// used to be sized per stream (1,200 each). Three streams on the shared fallback
// key therefore believed they had 3 x 1,200 attempts against one 1,500 allowance,
// so the key burned out mid-show and every room started answering 429 at once.
//
// This file proves the behaviour, not the filename:
//   * the pre-fix logic (per-instance in-memory counter) double-counts, and the
//     assertion below records exactly how much;
//   * the fixed path refuses the second connector immediately, with the shared
//     used count and a retry estimate that matches the shared window.
//
//   node ingest/test/budget_shared_credential.test.js

'use strict';

const assert = require('node:assert');
const fs = require('node:fs');
const os = require('node:os');
const path = require('node:path');

const {
  AttemptBudget,
  WINDOW_MS,
} = require(path.join(__dirname, '..', 'src', 'attempt_budget.js'));
const { attemptBudgetPathForCredential } = require(path.join(__dirname, '..', 'src', 'reconciler.js'));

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

const tmpDir = fs.mkdtempSync(path.join(os.tmpdir(), 'tikbox-shared-credential-'));
let clock = 1_760_000_000_000;
const now = () => clock;

// The pre-fix currency: prune, check, push, save, on the instance's own
// in-memory array only. This is what the daemon did before the fix, reproduced
// here so the double-count can be measured rather than described.
function legacyTryConsume(budget) {
  const at = now();
  budget.attempts = budget.attempts.filter((ts) => ts > at - WINDOW_MS);
  if (budget.attempts.length >= budget.cap) {
    const retryAfterMs = budget.attempts[0] + WINDOW_MS - at;
    return { allowed: false, used: budget.attempts.length, remaining: 0, retryAfterMs };
  }
  budget.attempts.push(at);
  budget._save();
  return {
    allowed: true,
    used: budget.attempts.length,
    remaining: budget.cap - budget.attempts.length,
    retryAfterMs: null,
  };
}

check('the pre-fix counter double-counts: a second connector on a spent key is allowed', () => {
  const file = path.join(tmpDir, 'legacy.json');
  const sharedKey = 'shared-fallback-key';
  const pathFor = attemptBudgetPathForCredential(sharedKey, tmpDir);

  // Same credential => same file. Both constructors load an empty file, and
  // pre-fix nothing re-read it, so each instance kept its own fresh allowance.
  const connectorA = new AttemptBudget({ filePath: pathFor, cap: 3, now, minuteCap: Infinity, hourCap: Infinity });
  const connectorB = new AttemptBudget({ filePath: pathFor, cap: 3, now, minuteCap: Infinity, hourCap: Infinity });
  assert.strictEqual(connectorA.filePath, connectorB.filePath, 'one credential, one file');

  for (let i = 0; i < 3; i += 1) {
    assert.strictEqual(legacyTryConsume(connectorA).allowed, true);
  }
  // Disk is at cap; the vendor allowance is gone.
  const onDisk = JSON.parse(fs.readFileSync(pathFor, 'utf8')).attempts.length;
  assert.strictEqual(onDisk, 3);

  const b = legacyTryConsume(connectorB);
  // Record the bug: allowed, with a claim of a fresh per-stream allowance.
  assert.strictEqual(b.allowed, true, 'pre-fix, B must have been wrongly allowed');
  assert.strictEqual(b.used, 1, 'B counted only its own attempts, not the shared ones');
  assert.strictEqual(b.remaining, 2, 'B reported a fresh per-stream allowance');
  // 3 streams sharing the key would have reached 3 x 3 = 9 attempts against a
  // cap of 3 here; at production numbers that is 3 x 1,200 against 1,500.

  fs.rmSync(file, { force: true });
});

check('the fix refuses the second connector immediately with the shared used count', () => {
  clock = 1_760_000_000_000;
  const sharedKey = 'shared-fallback-key-fixed';
  const pathFor = attemptBudgetPathForCredential(sharedKey, tmpDir);

  const a = new AttemptBudget({ filePath: pathFor, cap: 3, now, minuteCap: Infinity, hourCap: Infinity });
  const b = new AttemptBudget({ filePath: pathFor, cap: 3, now, minuteCap: Infinity, hourCap: Infinity });

  const first = a.tryConsume();
  const second = a.tryConsume();
  const third = a.tryConsume();
  assert.deepStrictEqual(
    [first.allowed, second.allowed, third.allowed],
    [true, true, true],
    'A spends the shared allowance'
  );

  // 1s later, B tries. The credential has nothing left.
  clock += 1000;
  const refused = b.tryConsume();
  assert.strictEqual(refused.allowed, false, 'B must be refused at once');
  assert.strictEqual(refused.used, 3, 'B reports the shared count, not its own');
  assert.strictEqual(refused.remaining, 0);
  assert.strictEqual(refused.reason, 'daily-attempt-budget-exhausted');
  // attempts[0] is still the first shared attempt, so the estimate is shared too.
  assert.strictEqual(refused.retryAfterMs, WINDOW_MS - 1000, 'retry estimate follows the shared window');

  // And A, which did the spending, also stays refused.
  assert.strictEqual(a.tryConsume().allowed, false);
});

check('three connectors on one key share one allowance end to end', () => {
  clock = 1_760_000_000_000;
  const pathFor = attemptBudgetPathForCredential('three-stream-one-key', tmpDir);
  const budgets = ['s1', 's2', 's3'].map(
    () => new AttemptBudget({ filePath: pathFor, cap: 2, now, minuteCap: Infinity, hourCap: Infinity })
  );

  assert.strictEqual(budgets[0].tryConsume().allowed, true);
  assert.strictEqual(budgets[1].tryConsume().allowed, true);
  // The third connector is stopped by what the first two already spent.
  const third = budgets[2].tryConsume();
  assert.strictEqual(third.allowed, false);
  assert.strictEqual(third.used, 2);
  // Nor can a fourth attempt slip in through anyone else's instance.
  for (const budget of budgets) {
    assert.strictEqual(budget.tryConsume().allowed, false, 'every connector sees the shared exhaustion');
  }
});

check('distinct credentials keep independent allowances', () => {
  clock = 1_760_000_000_000;
  const pathOne = attemptBudgetPathForCredential('distinct-key-one', tmpDir);
  const pathTwo = attemptBudgetPathForCredential('distinct-key-two', tmpDir);
  assert.notStrictEqual(pathOne, pathTwo);

  const one = new AttemptBudget({ filePath: pathOne, cap: 1, now, minuteCap: Infinity, hourCap: Infinity });
  const two = new AttemptBudget({ filePath: pathTwo, cap: 1, now, minuteCap: Infinity, hourCap: Infinity });

  assert.strictEqual(one.tryConsume().allowed, true);
  assert.strictEqual(one.tryConsume().allowed, false, 'key one is spent');
  assert.strictEqual(two.tryConsume().allowed, true, 'key two is untouched');
});

check('a budget status also reflects the shared file, for health output', () => {
  clock = 1_760_000_000_000;
  const pathFor = attemptBudgetPathForCredential('status-shared', tmpDir);
  const writer = new AttemptBudget({ filePath: pathFor, cap: 5, now, minuteCap: Infinity, hourCap: Infinity });
  const reader = new AttemptBudget({ filePath: pathFor, cap: 5, now, minuteCap: Infinity, hourCap: Infinity });

  writer.tryConsume();
  writer.tryConsume();
  assert.strictEqual(reader.status().used, 2);
  assert.strictEqual(reader.status().remaining, 3);
});

check('interleaved connectors in one process never overshoot the shared cap', () => {
  clock = 1_760_000_000_000;
  const cap = 7;
  const pathFor = attemptBudgetPathForCredential('no-overshoot', tmpDir);
  const budgets = Array.from({ length: 5 }, () => new AttemptBudget({ filePath: pathFor, cap, now, minuteCap: Infinity, hourCap: Infinity }));

  let allowed = 0;
  // Round-robin every instance for far more rounds than the cap allows.
  for (let round = 0; round < 6; round += 1) {
    for (const budget of budgets) {
      if (budget.tryConsume().allowed) allowed += 1;
      clock += 1;
    }
  }
  assert.strictEqual(allowed, cap, 'exactly cap attempts across all connectors, never cap + 1');
  assert.strictEqual(JSON.parse(fs.readFileSync(pathFor, 'utf8')).attempts.length, cap);
});

fs.rmSync(tmpDir, { recursive: true, force: true });

const failed = results.filter((r) => !r.ok).length;
console.log(`\n${results.length - failed} passed, ${failed} failed`);
process.exit(failed ? 1 : 0);
