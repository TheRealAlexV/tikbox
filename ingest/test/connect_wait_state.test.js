// A wait is not an exhaustion, and one room's wait is not every room's wait.
//
// Two confirmed defects:
//   * tryConsume() refusing with `next-attempt-not-allowed-yet` (a pure time
//     wait) set _budgetExhausted, so the operator page said "Budget spent" for
//     a stream that had never made a single attempt;
//   * next_allowed_at lived in the account-scoped budget file, so a 3600s wait
//     written by one offline room refused every other stream on the credential
//     before their first attempt.
//
// Deterministic: injected clocks, in-memory or temp-file budgets, stubbed
// vendor connection.
//
//   node ingest/test/connect_wait_state.test.js

'use strict';

const assert = require('node:assert');
const fs = require('node:fs');
const os = require('node:os');
const path = require('node:path');

const { TikTokConnector, classifyConnectError } = require(
  path.join(__dirname, '..', 'src', 'connector.js')
);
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

// A connector whose vendor socket never touches the network. `connects`
// counts real attempts so a refused attempt can be proven not to have reached
// the vendor.
function makeConnector({ budget, streamId = 'default', now } = {}) {
  const state = { connects: 0, delays: [] };
  const connector = new TikTokConnector({
    streamId,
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
      return Promise.resolve({ roomId: '1' });
    }
  };
  connector._scheduleReconnect = (ms) => state.delays.push(ms);
  return { connector, state };
}

async function main() {
  const tmpDir = fs.mkdtempSync(path.join(os.tmpdir(), 'tikbox-wait-state-'));
  let clock = 1_767_000_000_000;
  const now = () => clock;

  await checkAsync('a time-wait refusal is a wait state, not budget_exhausted', async () => {
    const budget = new AttemptBudget({ now });
    // Exactly what an offline room's failure ladder writes, in milliseconds.
    budget.deferFor(3_600_000);
    const { connector, state } = makeConnector({ budget, streamId: 'judy', now });
    connector.initTikTokConnection();
    await settle();
    const status = connector.getStatus();
    assert.strictEqual(status.budget_exhausted, false, 'a wait spends no counter');
    assert.notStrictEqual(status.state, 'budget_exhausted');
    assert.strictEqual(status.state, 'waiting');
    assert.ok(status.next_allowed_at > clock, 'the wait is carried on the status');
    assert.strictEqual(state.delays.length, 1, 'the refused attempt is rescheduled');
  });

  await checkAsync('a counter at zero does produce budget_exhausted', async () => {
    const budget = new AttemptBudget({ cap: 1, now });
    budget.tryConsume(); // the one allowed attempt
    const { connector, state } = makeConnector({ budget, streamId: 'spent', now });
    connector.initTikTokConnection();
    await settle();
    const status = connector.getStatus();
    assert.strictEqual(status.budget_exhausted, true);
    assert.strictEqual(status.state, 'budget_exhausted');
    assert.strictEqual(status.remaining_day, 0);
    assert.strictEqual(state.connects, 0, 'an exhausted budget never reaches the vendor');
  });

  await checkAsync("stream A's 3600s wait does not block stream B's first attempt", async () => {
    const file = path.join(tmpDir, 'shared-key.json');
    const budgetA = new AttemptBudget({ filePath: file, streamId: 'a', now });
    const budgetB = new AttemptBudget({ filePath: file, streamId: 'b', now });
    // Room A goes offline and the ladder defers its next try by an hour.
    assert.strictEqual(budgetB.tryConsume().allowed, true);
    budgetA.deferFor(3_600_000);
    // B is a different room on the same credential, and has never attempted.
    const { connector, state } = makeConnector({ budget: budgetB, streamId: 'b', now });
    connector.initTikTokConnection();
    await settle();
    assert.strictEqual(state.connects, 1, 'room B must open its own socket');
    assert.deepStrictEqual(state.delays, [], 'room B must not inherit room A\'s wait');
    assert.notStrictEqual(connector.getStatus().state, 'waiting');
    assert.strictEqual(
      new AttemptBudget({ filePath: file, streamId: 'a', now }).status().next_allowed_at,
      clock + 3_600_000,
      "room A's wait survives the shared file"
    );
  });

  await checkAsync('a legacy top-level next_allowed_at in the file is ignored', async () => {
    const file = path.join(tmpDir, 'legacy-key.json');
    fs.writeFileSync(
      file,
      JSON.stringify({ attempts: [], next_allowed_at: clock + 3_600_000, server_budget: null })
    );
    const budget = new AttemptBudget({ filePath: file, streamId: 'fresh', now });
    assert.strictEqual(
      budget.tryConsume().allowed,
      true,
      'an unattributable legacy wait must not resurrect a global block'
    );
  });

  check(
    '"The requested user isn\'t online :(" classifies as offline, not unknown',
    () => {
      assert.strictEqual(
        classifyConnectError(new Error("The requested user isn't online :(")),
        'not_live'
      );
      assert.strictEqual(
        classifyConnectError(new Error("The requested user isn\u2019t online :(")),
        'not_live'
      );
      assert.strictEqual(classifyConnectError(new Error('user is not online')), 'not_live');
      assert.strictEqual(classifyConnectError(new Error('socket hang up')), 'unknown');
    }
  );

  fs.rmSync(tmpDir, { recursive: true, force: true });
  const failed = results.filter((r) => !r.ok);
  console.log(`\n${results.length - failed.length} passed, ${failed.length} failed`);
  process.exit(failed.length === 0 ? 0 : 1);
}

main().catch((err) => {
  console.error('test harness crashed:', err);
  process.exit(1);
});
