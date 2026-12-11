// Balanced key selection and wasted-attempt accounting.
//
// Round-robin alone lets one key sit idle while another drains to zero. The
// pool must pick the key with the most capacity left today, and fall back to
// rotation order when capacities tie. `attempts_wasted` must count attempts
// that failed to produce a connection, not successful ones.
//
//   node ingest/test/key_balance.test.js

'use strict';

const assert = require('node:assert');
const fs = require('node:fs');
const os = require('node:os');
const path = require('node:path');

const {
  TikTokConnector,
  defaultAttemptBudgetPath,
} = require(path.join(__dirname, '..', 'src', 'connector.js'));
const { maskKey } = require(path.join(__dirname, '..', 'src', 'key_pool.js'));

const K1 = 'euler-key-alpha-1111';
const K2 = 'euler-key-beta-2222';
const HOUR = 3_600_000;

const results = [];
function check(name, fn) {
  try {
    fn();
    results.push({ name, ok: true });
    console.log(`ok   ${name}`);
  } catch (err) {
    results.push({ name, ok: false, err });
    console.log(`FAIL ${name}`);
    console.log(`     ${err.message}`);
  }
}

async function checkAsync(name, fn) {
  try {
    await fn();
    results.push({ name, ok: true });
    console.log(`ok   ${name}`);
  } catch (err) {
    results.push({ name, ok: false, err });
    console.log(`FAIL ${name}`);
    console.log(`     ${err.message}`);
  }
}

function makeConnector({ keys, budgetDir, streamId = 'default', now, failWith } = {}) {
  const state = { connects: 0, delays: [], lastOptions: null };
  const connector = new TikTokConnector({
    streamId,
    streamerHandle: 'someone',
    backendWsUrl: 'ws://127.0.0.1:8980/ingest',
    eulerApiKeys: keys,
    budgetDir,
    now,
  });
  connector.WebcastPushConnection = class {
    constructor(handle, options) {
      state.connects += 1;
      state.lastOptions = options;
    }
    on() {}
    connect() {
      if (failWith) return Promise.reject(new Error(failWith));
      return Promise.resolve({ roomId: '1' });
    }
  };
  connector._scheduleReconnect = (ms) => state.delays.push(ms);
  return { connector, state };
}

async function main() {
  const tmpDir = fs.mkdtempSync(path.join(os.tmpdir(), 'tikbox-key-balance-'));
  const clock = 1_767_000_000_000;
  const now = () => clock;

  await checkAsync('the key with the most remaining today is chosen over rotation order', async () => {
    const dir = fs.mkdtempSync(path.join(os.tmpdir(), 'tikbox-key-most-'));
    // K2 has spent 600 of its 1,500 daily attempts. Spread them so the minute
    // and hour windows stay clear: only the day window is short.
    const attempts = [];
    for (let i = 0; i < 600; i += 1) {
      attempts.push(clock - 23 * HOUR + i * (21 * HOUR) / 600);
    }
    const file = defaultAttemptBudgetPath(K2, dir);
    fs.mkdirSync(path.dirname(file), { recursive: true });
    fs.writeFileSync(
      file,
      JSON.stringify({ attempts, next_allowed_at_by_stream: {}, server_budget: null }),
      'utf8'
    );

    const { connector, state } = makeConnector({ keys: [K1, K2], budgetDir: dir, now });
    // Start the walk on the poorer key: ranking must still pick the richer one.
    connector._credentialIndex = 1;
    connector.initTikTokConnection();
    assert.strictEqual(state.connects, 1, 'a connection was attempted');
    assert.strictEqual(state.lastOptions.signApiKey, K1, 'the key with 1,500 left won');
    const status = connector.getStatus();
    assert.strictEqual(status.key_id, maskKey(K1));
    // The winning key charged this attempt, so its day counter is 1,499.
    assert.strictEqual(status.remaining_day, 1499);
    fs.rmSync(dir, { recursive: true, force: true });
  });

  await checkAsync('equal remaining keeps round-robin order from the last key', async () => {
    const dir = fs.mkdtempSync(path.join(os.tmpdir(), 'tikbox-key-equal-'));
    const a = makeConnector({ keys: [K1, K2], budgetDir: dir, now });
    a.connector._credentialIndex = 0;
    a.connector.initTikTokConnection();
    assert.strictEqual(a.state.lastOptions.signApiKey, K1, 'from index 0 the first key wins');

    // A different stream id: a pinned stream keeps its key across attempts
    // (that is the stickiness contract), so ranking order is observed on a
    // stream that has no pin yet.
    const b = makeConnector({ keys: [K1, K2], budgetDir: dir, streamId: 'second', now });
    b.connector._credentialIndex = 1;
    b.connector.initTikTokConnection();
    assert.strictEqual(b.state.lastOptions.signApiKey, K2, 'from index 1 the second key wins');
    fs.rmSync(dir, { recursive: true, force: true });
  });

  await checkAsync('a third stream on two fresh keys does not camp on the first key', async () => {
    const dir = fs.mkdtempSync(path.join(os.tmpdir(), 'tikbox-key-three-'));
    const a = makeConnector({ keys: [K1, K2], budgetDir: dir, streamId: 'a', now });
    const b = makeConnector({ keys: [K1, K2], budgetDir: dir, streamId: 'b', now });
    a.connector.initTikTokConnection();
    b.connector.initTikTokConnection();
    await new Promise((resolve) => setImmediate(resolve));
    assert.strictEqual(a.connector.eulerApiKey, K1);
    assert.strictEqual(b.connector.eulerApiKey, K2, 'the second stream took the free key');
    assert.strictEqual(a.connector.getStatus().state, 'connected');
    assert.strictEqual(b.connector.getStatus().state, 'connected');
    fs.rmSync(dir, { recursive: true, force: true });
  });

  await checkAsync('attempts_wasted counts a not_live failure and not a successful connect', async () => {
    const dir = fs.mkdtempSync(path.join(os.tmpdir(), 'tikbox-key-waste-'));
    const failing = makeConnector({
      keys: [K1],
      budgetDir: dir,
      now,
      failWith: 'user is not live',
    });
    failing.connector.initTikTokConnection();
    await new Promise((resolve) => setImmediate(resolve));
    await new Promise((resolve) => setImmediate(resolve));
    const failedStatus = failing.connector.getStatus();
    assert.strictEqual(failedStatus.attempts_wasted, 1, 'the not_live attempt is waste');
    assert.strictEqual(failedStatus.attempts_wasted_by_class.not_live, 1);
    assert.strictEqual(failedStatus.last_failure_class, 'not_live');

    const ok = makeConnector({ keys: [K1], budgetDir: dir, now });
    ok.connector.initTikTokConnection();
    await new Promise((resolve) => setImmediate(resolve));
    const okStatus = ok.connector.getStatus();
    assert.strictEqual(okStatus.attempts_wasted, 0, 'a connection is not waste');
    assert.deepStrictEqual(okStatus.attempts_wasted_by_class, {});
    fs.rmSync(dir, { recursive: true, force: true });
  });

  fs.rmSync(tmpDir, { recursive: true, force: true });

  const failed = results.filter((r) => !r.ok);
  console.log(`\n${results.length - failed.length} passed, ${failed.length} failed`);
  process.exit(failed.length === 0 ? 0 : 1);
}

main().catch((err) => {
  console.error('test harness crashed:', err);
  process.exit(1);
});
