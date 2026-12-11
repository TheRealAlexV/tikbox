// Multi-key rotation: stacked Euler keys are separate allowances.
//
// One Euler key is one allowance (1,500 sign requests/day, 25 concurrent
// sockets). Two staged keys are therefore twice the allowance, but only if the
// daemon rotates onto the second one when the first is in a wait or a counter
// is spent -- and only if the account lock stays per credential, not global,
// so two streams on two keys can be connected at the same time.
//
// Deterministic: injected clock, file-backed budgets in a temp dir, stubbed
// vendor connection. No network, no real time.
//
//   node ingest/test/key_rotation.test.js

'use strict';

const assert = require('node:assert');
const fs = require('node:fs');
const os = require('node:os');
const path = require('node:path');

const { TikTokConnector } = require(path.join(__dirname, '..', 'src', 'connector.js'));
const { parseKeyPool, maskKey } = require(path.join(__dirname, '..', 'src', 'key_pool.js'));
const { AttemptBudget } = require(path.join(__dirname, '..', 'src', 'attempt_budget.js'));

const K1 = 'euler-key-alpha-1111';
const K2 = 'euler-key-beta-2222';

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

// A vendor connection that counts real attempts and records the key it was
// handed. A refused attempt must never construct one.
function makeConnector({ keys, budgetDir, streamId = 'default', now, attemptCap } = {}) {
  const state = { connects: 0, delays: [], lastOptions: null };
  const connector = new TikTokConnector({
    streamId,
    streamerHandle: 'someone',
    backendWsUrl: 'ws://127.0.0.1:8980/ingest',
    eulerApiKeys: keys,
    budgetDir,
    attemptCap,
    now,
  });
  connector.WebcastPushConnection = class {
    constructor(handle, options) {
      state.connects += 1;
      state.lastOptions = options;
    }
    on() {}
    connect() {
      return Promise.resolve({ roomId: '1' });
    }
  };
  connector._scheduleReconnect = (ms) => state.delays.push(ms);
  return { connector, state };
}

async function main() {
  const tmpDir = fs.mkdtempSync(path.join(os.tmpdir(), 'tikbox-key-rotation-'));
  let clock = 1_767_000_000_000;
  const now = () => clock;

  check('the pool dedupes and keeps order: EULER_API_KEY is first, list order after', () => {
    const pool = parseKeyPool({ EULER_API_KEY: K2, EULER_API_KEYS: `${K1}, ${K2} ,` });
    assert.deepStrictEqual(pool, [K2, K1]);
    assert.deepStrictEqual(parseKeyPool({ EULER_API_KEYS: `${K1},${K2}` }), [K1, K2]);
    assert.deepStrictEqual(parseKeyPool({}), []);
  });

  check('a masked id never contains the key value', () => {
    const masked = maskKey(K1);
    assert.ok(!masked.includes(K1), 'never the raw value');
    assert.ok(masked.startsWith('eule') && masked.endsWith('1111'), 'first and last four');
    const short = maskKey('shortkey');
    assert.ok(!short.includes('shortkey'), 'a key too short to mask is hashed');
  });

  await checkAsync('a key in a time wait rotates the stream onto the next key', async () => {
    const { connector, state } = makeConnector({ keys: [K1, K2], budgetDir: tmpDir, now });
    const budgets = connector.credentialBudgets();
    assert.strictEqual(budgets.length, 2, 'one budget per key');
    assert.notStrictEqual(budgets[0].filePath, budgets[1].filePath, 'one counter file per key');
    budgets[0].deferFor(3_600_000);

    connector.initTikTokConnection();
    assert.strictEqual(state.connects, 1, 'the second key connected');
    assert.strictEqual(state.lastOptions.signApiKey, K2, 'the vendor saw the second key');
    assert.strictEqual(connector.eulerApiKey, K2, 'the active key is the second one');
    assert.strictEqual(connector.getStatus().key_id, maskKey(K2));
    assert.strictEqual(connector.getStatus().keys_total, 2);
  });

  await checkAsync('all keys waiting: no connection, state waiting, earliest deadline wins', async () => {
    const waitDir = fs.mkdtempSync(path.join(os.tmpdir(), 'tikbox-key-wait-'));
    const { connector, state } = makeConnector({ keys: [K1, K2], budgetDir: waitDir, now: () => clock + 7_200_000 });
    const budgets = connector.credentialBudgets();
    budgets[0].deferFor(3_600_000);
    budgets[1].deferFor(600_000);
    const probe = () => clock + 7_200_000;

    connector._clock = probe;
    connector.initTikTokConnection();
    assert.strictEqual(state.connects, 0, 'no vendor attempt was made');
    const status = connector.getStatus();
    assert.strictEqual(status.state, 'waiting');
    assert.strictEqual(status.budget_exhausted, false, 'a wait spends no counter');
    assert.strictEqual(
      status.next_allowed_at,
      clock + 7_200_000 + 600_000,
      'the earliest of the two key waits'
    );
    assert.ok(state.delays.length >= 1, 'the refused attempt is rescheduled');
    fs.rmSync(waitDir, { recursive: true, force: true });
  });

  await checkAsync('every key counter-exhausted: budget_exhausted is true', async () => {
    const capDir = fs.mkdtempSync(path.join(os.tmpdir(), 'tikbox-key-cap-'));
    const { connector, state } = makeConnector({
      keys: [K1, K2],
      budgetDir: capDir,
      now,
      attemptCap: 1,
    });
    for (const budget of connector.credentialBudgets()) {
      assert.strictEqual(budget.tryConsume().allowed, true, 'spend the only attempt');
    }
    connector.initTikTokConnection();
    assert.strictEqual(state.connects, 0, 'no vendor attempt was made');
    const status = connector.getStatus();
    assert.strictEqual(status.budget_exhausted, true);
    assert.strictEqual(status.state, 'budget_exhausted');
    fs.rmSync(capDir, { recursive: true, force: true });
  });

  await checkAsync('two streams on two different keys connect at the same time', async () => {
    const lockDir = fs.mkdtempSync(path.join(os.tmpdir(), 'tikbox-key-lock-'));
    const a = makeConnector({ keys: [K1, K2], budgetDir: lockDir, streamId: 'a', now });
    const b = makeConnector({ keys: [K1, K2], budgetDir: lockDir, streamId: 'b', now });

    a.connector.initTikTokConnection();
    b.connector.initTikTokConnection();
    await new Promise((resolve) => setImmediate(resolve));

    assert.strictEqual(a.state.connects, 1, 'stream a connected');
    assert.strictEqual(b.state.connects, 1, 'stream b connected, not refused');
    assert.strictEqual(a.connector.eulerApiKey, K1, 'a holds key 1');
    assert.strictEqual(b.connector.eulerApiKey, K2, 'b rotated onto key 2');
    assert.strictEqual(a.connector.getStatus().state, 'connected');
    assert.strictEqual(b.connector.getStatus().state, 'connected');
    fs.rmSync(lockDir, { recursive: true, force: true });
  });

  await checkAsync('a key already held by another stream is skipped, not consumed', async () => {
    const lockDir = fs.mkdtempSync(path.join(os.tmpdir(), 'tikbox-key-skip-'));
    const holder = new AttemptBudget({
      filePath: path.join(lockDir, 'k1.json'),
      streamId: 'other',
      now,
    });
    assert.strictEqual(holder.acquireAccount('other'), true);

    const { connector, state } = makeConnector({ keys: [K1], budgetDir: lockDir, now });
    // Same credential file as the holder: key K1 hashes the same either way.
    connector.credentialBudgets()[0].filePath = holder.filePath;
    connector.initTikTokConnection();
    assert.strictEqual(state.connects, 0, 'the locked key was not used');
    assert.strictEqual(connector.getStatus().state, 'account_in_use');
    // The lock is per credential, so the other stream's budget was untouched.
    assert.strictEqual(holder.status().next_allowed_at, null);
    holder.releaseAccount('other');
    fs.rmSync(lockDir, { recursive: true, force: true });
  });

  await checkAsync('no log line or status field carries a full key', async () => {
    const rawLog = [];
    const methods = ['log', 'info', 'warn', 'error', 'debug'];
    const saved = {};
    for (const m of methods) {
      saved[m] = console[m];
      console[m] = (...args) => rawLog.push(args.map(String).join(' '));
    }
    try {
      const logDir = fs.mkdtempSync(path.join(os.tmpdir(), 'tikbox-key-log-'));
      const { connector, state } = makeConnector({ keys: [K1, K2], budgetDir: logDir, now });
      connector.credentialBudgets()[0].deferFor(3_600_000);
      connector.credentialBudgets()[1].deferFor(3_600_000);
      connector.initTikTokConnection();
      assert.strictEqual(state.connects, 0);
      const status = JSON.stringify(connector.getStatus());
      for (const key of [K1, K2]) {
        assert.ok(!status.includes(key), 'no raw key in the status');
        for (const line of rawLog) {
          assert.ok(!line.includes(key), `no raw key in a log line: ${line.slice(0, 60)}`);
        }
      }
      assert.ok(status.includes(maskKey(K1)), 'the masked key id is reported');
      assert.ok(
        rawLog.some((line) => line.includes(maskKey(K1))),
        'the refusal log names the masked keys'
      );
      fs.rmSync(logDir, { recursive: true, force: true });
    } finally {
      for (const m of methods) console[m] = saved[m];
    }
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
