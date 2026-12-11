// Sticky per-stream key pinning, and the abuse guards that bound it.
//
// Three keys from one IP behaving like three different users is the failure
// mode that gets accounts suspended. A stream must look like one steady client
// on one credential: it pins a key for 24 h, waits rather than rotating on a
// time wait or a 429, and only moves when the pinned counter is spent or the
// key is locked by another stream -- and even then no more than three times a
// day, more than five minutes apart, inside a pool-wide 60/hour ceiling.
//
// Deterministic: injected clock, file-backed budgets and stickiness in a temp
// dir, stubbed vendor connection. No network, no real time.
//
//   node ingest/test/key_stickiness.test.js

'use strict';

const assert = require('node:assert');
const fs = require('node:fs');
const os = require('node:os');
const path = require('node:path');

const { TikTokConnector } = require(path.join(__dirname, '..', 'src', 'connector.js'));
const { maskKey } = require(path.join(__dirname, '..', 'src', 'key_pool.js'));
const {
  MAX_SWITCHES_PER_DAY,
  SWITCH_COOLDOWN_MS,
  POOL_COOLDOWN_MS,
} = require(path.join(__dirname, '..', 'src', 'key_stickiness.js'));

const K1 = 'euler-key-alpha-1111';
const K2 = 'euler-key-beta-2222';
const K3 = 'euler-key-gamma-3333';
const K4 = 'euler-key-delta-4444';
const K5 = 'euler-key-epsilon-5555';
const MIN = 60_000;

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

function tmpDir(tag) {
  return fs.mkdtempSync(path.join(os.tmpdir(), `tikbox-stick-${tag}-`));
}

function rateLimited() {
  const err = new Error('429 too many requests');
  err.name = 'SignatureRateLimitError';
  err.retryAfter = 900_000;
  return err;
}

// The vendor connection counts real attempts and records the exact options it
// was handed, so the stable-client-identity guard can be asserted from them.
function makeConnector({ keys, dir, streamId = 'default', clock, mode = 'ok', poolCeiling } = {}) {
  const state = { connects: 0, delays: [], options: [], rooms: 0 };
  const connector = new TikTokConnector({
    streamId,
    streamerHandle: 'someone',
    backendWsUrl: 'ws://127.0.0.1:8980/ingest',
    eulerApiKeys: keys,
    budgetDir: dir,
    poolCeiling,
    now: () => clock.t,
  });
  connector.WebcastPushConnection = class {
    constructor(handle, options) {
      state.connects += 1;
      state.options.push(options);
    }
    on() {}
    connect() {
      if (mode === 'rate') return Promise.reject(rateLimited());
      if (mode === 'fail') return Promise.reject(new Error('handshake failed'));
      state.rooms += 1;
      return Promise.resolve({ roomId: '1' });
    }
    disconnect() {}
  };
  connector._scheduleReconnect = (ms, reason) => state.delays.push({ ms, reason });
  return { connector, state };
}

function stickinessFile(dir) {
  return path.join(dir, 'key-stickiness.json');
}

function readStickiness(dir) {
  return JSON.parse(fs.readFileSync(stickinessFile(dir), 'utf8'));
}

async function main() {
  await checkAsync('a stream pins a key and stays on it across ten attempts', async () => {
    const dir = tmpDir('pin');
    const clock = { t: 1_700_000_000_000 };
    const { connector, state } = makeConnector({ keys: [K1, K2], dir, clock });
    // Pin first at equal capacity, then make the *other* key look far more
    // attractive: the pin must still win.
    connector.initTikTokConnection();
    await new Promise((resolve) => setImmediate(resolve));
    assert.strictEqual(connector.eulerApiKey, K1);
    connector.credentialBudgets()[0].cap = 20;
    connector.credentialBudgets()[1].cap = 500;
    for (let i = 0; i < 9; i += 1) {
      connector.initTikTokConnection();
      await new Promise((resolve) => setImmediate(resolve));
      clock.t += MIN;
    }
    assert.strictEqual(state.connects, 10, `expected ten attempts, saw ${state.connects}`);
    assert.deepStrictEqual(
      state.options.map((options) => options.signApiKey),
      Array(10).fill(K1),
      'every attempt signed with the pinned key'
    );
    const status = connector.getStatus();
    assert.strictEqual(status.key_id, maskKey(K1));
    assert.strictEqual(status.switches_today, 0, 'staying put is not a switch');
    assert.strictEqual(status.key_pin_age_s, 540, 'the pin is nine minutes old');
    fs.rmSync(dir, { recursive: true, force: true });
  });

  await checkAsync('a time wait does not cause a switch', async () => {
    const dir = tmpDir('wait');
    const clock = { t: 1_700_000_000_000 };
    const { connector, state } = makeConnector({ keys: [K1, K2], dir, clock });
    connector.initTikTokConnection();
    await new Promise((resolve) => setImmediate(resolve));
    assert.strictEqual(connector.eulerApiKey, K1);

    // A 429-style wait on the pinned key: the ladder waits, it does not rotate.
    connector.credentialBudgets()[0].deferFor(15 * MIN);
    const before = state.connects;
    connector.initTikTokConnection();
    assert.strictEqual(state.connects, before, 'a waiting key is not retried early');
    const status = connector.getStatus();
    assert.ok(/wait|not allowed/i.test(status.last_error || ''), `expected a wait, got ${status.last_error}`);
    assert.strictEqual(connector.eulerApiKey, K1, 'still pinned to the waiting key');
    assert.strictEqual(status.switches_today, 0);
    assert.strictEqual(status.key_id, maskKey(K1));
    assert.strictEqual(readStickiness(dir).default.key_id, maskKey(K1));
    fs.rmSync(dir, { recursive: true, force: true });
  });

  await checkAsync('exhaustion causes exactly one switch, and the new key is pinned', async () => {
    const dir = tmpDir('exhaust');
    const clock = { t: 1_700_000_000_000 };
    const { connector, state } = makeConnector({ keys: [K1, K2, K3], dir, clock });
    connector.initTikTokConnection();
    await new Promise((resolve) => setImmediate(resolve));
    assert.strictEqual(connector.eulerApiKey, K1);

    // Spend the pinned key's day: remaining_day == 0 is the one rotation reason.
    connector.credentialBudgets()[0].cap = 1;
    connector.initTikTokConnection();
    await new Promise((resolve) => setImmediate(resolve));
    assert.strictEqual(connector.eulerApiKey, K2, 'rotated off the spent key');
    let stored = readStickiness(dir).default;
    assert.strictEqual(stored.key_id, maskKey(K2), 'the new key is pinned');
    assert.strictEqual(stored.switches.length, 1, 'exactly one switch');
    assert.strictEqual(stored.switches[0].reason, 'exhausted');
    assert.strictEqual(stored.switches[0].from, maskKey(K1));
    assert.strictEqual(stored.switches[0].to, maskKey(K2));

    // And the new pin holds: no second switch on the next attempt.
    connector.initTikTokConnection();
    await new Promise((resolve) => setImmediate(resolve));
    stored = readStickiness(dir).default;
    assert.strictEqual(stored.key_id, maskKey(K2));
    assert.strictEqual(stored.switches.length, 1, 'still exactly one switch');
    assert.strictEqual(connector.getStatus().switches_today, 1);
    fs.rmSync(dir, { recursive: true, force: true });
  });

  await checkAsync('a locked-by-another-stream refusal switches, past the cooldown', async () => {
    const dir = tmpDir('locked');
    const clock = { t: 1_700_000_000_000 };
    const { connector, state } = makeConnector({ keys: [K1, K2, K3], dir, clock });
    connector.initTikTokConnection();
    await new Promise((resolve) => setImmediate(resolve));
    // Switch #1 (exhaustion) so there is a previous switch to cool down from.
    connector.credentialBudgets()[0].cap = 1;
    connector.initTikTokConnection();
    await new Promise((resolve) => setImmediate(resolve));
    assert.strictEqual(connector.eulerApiKey, K2);

    clock.t += 6 * MIN; // past the five-minute churn guard
    const seat = connector.credentialBudgets()[1];
    seat.releaseAccount('default');
    seat.acquireAccount('other-stream');
    connector.initTikTokConnection();
    await new Promise((resolve) => setImmediate(resolve));

    assert.strictEqual(state.options[state.options.length - 1].signApiKey, K3, 'moved to the free key');
    const stored = readStickiness(dir).default;
    assert.strictEqual(stored.key_id, maskKey(K3));
    assert.strictEqual(stored.switches.length, 2);
    assert.strictEqual(stored.switches[1].reason, 'locked');
    fs.rmSync(dir, { recursive: true, force: true });
  });

  await checkAsync(`four switches in a day: the fourth is refused (${MAX_SWITCHES_PER_DAY}-switch ceiling)`, async () => {
    const dir = tmpDir('cap');
    const clock = { t: 1_700_000_000_000 };
    const { connector, state } = makeConnector({ keys: [K1, K2, K3, K4, K5], dir, clock });
    connector.initTikTokConnection();
    await new Promise((resolve) => setImmediate(resolve));

    const budgets = connector.credentialBudgets();
    let index = 0;
    for (let i = 0; i < MAX_SWITCHES_PER_DAY; i += 1) {
      budgets[index].cap = 1;
      clock.t += 10 * MIN;
      connector.initTikTokConnection();
      await new Promise((resolve) => setImmediate(resolve));
      index += 1;
      assert.strictEqual(connector.eulerApiKey, [K1, K2, K3, K4][index], `switch ${i + 1}`);
    }
    assert.strictEqual(connector.getStatus().switches_today, MAX_SWITCHES_PER_DAY);

    // The fourth switch is blocked even though the key is spent and a free key
    // exists: staying put is the lesser risk.
    budgets[index].cap = 1;
    clock.t += 10 * MIN;
    const before = state.connects;
    connector.initTikTokConnection();
    await new Promise((resolve) => setImmediate(resolve));
    assert.strictEqual(state.connects, before, 'no attempt was made on the cap');
    assert.strictEqual(connector.eulerApiKey, K4, 'still on the same key');
    const status = connector.getStatus();
    assert.strictEqual(status.switch_cap_reached, true);
    assert.strictEqual(status.switches_today, MAX_SWITCHES_PER_DAY);
    fs.rmSync(dir, { recursive: true, force: true });
  });

  await checkAsync('a switch within 5 min is refused, but exhaustion overrides that refusal', async () => {
    const dir = tmpDir('churn');
    const clock = { t: 1_700_000_000_000 };
    const { connector, state } = makeConnector({ keys: [K1, K2, K3], dir, clock });
    connector.initTikTokConnection();
    await new Promise((resolve) => setImmediate(resolve));

    // Switch #1 into K2, then immediately try to move again: refused.
    connector.credentialBudgets()[0].cap = 1;
    clock.t += 10 * MIN;
    connector.initTikTokConnection();
    await new Promise((resolve) => setImmediate(resolve));
    assert.strictEqual(connector.eulerApiKey, K2);

    clock.t += 60_000; // one minute later, well inside the cooldown
    const seat = connector.credentialBudgets()[1];
    seat.releaseAccount('default');
    seat.acquireAccount('other-stream');
    const before = state.connects;
    connector.initTikTokConnection();
    await new Promise((resolve) => setImmediate(resolve));
    assert.strictEqual(state.connects, before, 'churn was refused');
    assert.strictEqual(connector.eulerApiKey, K2, 'stayed on the pinned key');
    assert.strictEqual(readStickiness(dir).default.switches.length, 1);

    // Exhaustion still overrides the cooldown: otherwise the stream dies.
    seat.releaseAccount('other-stream');
    connector.credentialBudgets()[1].cap = 1; // one attempt made, so day is spent
    connector.initTikTokConnection();
    await new Promise((resolve) => setImmediate(resolve));
    assert.strictEqual(connector.eulerApiKey, K3, 'exhaustion overrode the cooldown');
    assert.strictEqual(readStickiness(dir).default.switches.length, 2);
    assert.ok(SWITCH_COOLDOWN_MS >= 5 * MIN);
    fs.rmSync(dir, { recursive: true, force: true });
  });

  await checkAsync('the pool ceiling stops the 61st attempt in the hour across three streams', async () => {
    const dir = tmpDir('pool');
    const clock = { t: 1_700_000_000_000 };
    const streams = ['a', 'b', 'c'].map((id) => makeConnector({
      keys: [K1, K2, K3],
      dir,
      streamId: id,
      clock,
    }));
    // One minute per round keeps everything inside a single rolling hour.
    for (let round = 0; round < 20; round += 1) {
      for (const { connector } of streams) {
        connector.initTikTokConnection();
      }
      clock.t += MIN;
    }
    await new Promise((resolve) => setImmediate(resolve));
    const attempts = streams.reduce((sum, s) => sum + s.state.connects, 0);
    assert.strictEqual(attempts, 60, `pool saw ${attempts} attempts, expected 60`);

    const before = attempts;
    streams[0].connector.initTikTokConnection();
    await new Promise((resolve) => setImmediate(resolve));
    const after = streams.reduce((sum, s) => sum + s.state.connects, 0);
    assert.strictEqual(after, before, 'the 61st attempt was refused');
    const status = streams[0].connector.getStatus();
    assert.strictEqual(status.pool_attempts_hour, 60);
    assert.strictEqual(status.pool_ceiling, 60);
    assert.ok(/ceiling/i.test(status.last_error || ''), `expected a ceiling note, got ${status.last_error}`);
    fs.rmSync(dir, { recursive: true, force: true });
  });

  await checkAsync('all keys parked cools the pool down and no attempt runs during it', async () => {
    const dir = tmpDir('cool');
    const clock = { t: 1_700_000_000_000 };
    const { connector, state } = makeConnector({ keys: [K1, K2], dir, clock, mode: 'rate' });
    // One key is already parked; the 429 on the active key parks the last one,
    // which is the IP-level-block signature.
    connector.credentialBudgets()[1].deferFor(20 * MIN);
    connector.initTikTokConnection();
    await new Promise((resolve) => setTimeout(resolve, 10));
    assert.strictEqual(state.connects, 1, 'the attempt that got the 429');
    let status = connector.getStatus();
    assert.strictEqual(status.pool_cooled_down, true, 'the pool cooled down');
    assert.ok(status.pool_cooled_until > clock.t, 'with a deadline');

    clock.t += MIN;
    connector.initTikTokConnection();
    await new Promise((resolve) => setTimeout(resolve, 10));
    assert.strictEqual(state.connects, 1, 'nothing ran during the cool-down');
    status = connector.getStatus();
    assert.strictEqual(status.pool_cooled_down, true);
    assert.ok(POOL_COOLDOWN_MS === 30 * MIN);
    fs.rmSync(dir, { recursive: true, force: true });
  });

  await checkAsync('a corrupt stickiness file is survived', async () => {
    const dir = tmpDir('corrupt');
    const clock = { t: 1_700_000_000_000 };
    fs.writeFileSync(stickinessFile(dir), '{ this is not json', 'utf8');
    const { connector, state } = makeConnector({ keys: [K1, K2], dir, clock });
    connector.initTikTokConnection();
    await new Promise((resolve) => setImmediate(resolve));
    assert.strictEqual(state.connects, 1, 'the daemon still attempted a connection');
    assert.strictEqual(connector.eulerApiKey, K1);
    const stored = readStickiness(dir); // valid JSON again after the repair write
    assert.strictEqual(stored.default.key_id, maskKey(K1));
    fs.rmSync(dir, { recursive: true, force: true });
  });

  await checkAsync('the pin survives a process restart', async () => {
    const dir = tmpDir('restart');
    const clock = { t: 1_700_000_000_000 };
    const first = makeConnector({ keys: [K1, K2], dir, clock });
    first.connector.initTikTokConnection();
    await new Promise((resolve) => setImmediate(resolve));
    const pinnedAt = readStickiness(dir).default.pinned_at;

    // A fresh connector is a restart: same stream, same state dir, same pin.
    clock.t += 60 * MIN;
    const second = makeConnector({ keys: [K1, K2], dir, clock });
    second.connector._credentialIndex = 1; // ranking alone would choose K2
    second.connector.initTikTokConnection();
    await new Promise((resolve) => setImmediate(resolve));
    assert.strictEqual(second.state.options[0].signApiKey, K1, 'the pin outlived the process');
    const status = second.connector.getStatus();
    assert.strictEqual(status.key_pinned_at, pinnedAt, 'pinned_at is the original pin');
    assert.strictEqual(status.key_pin_age_s, 3600);
    assert.strictEqual(status.switches_today, 0);
    fs.rmSync(dir, { recursive: true, force: true });
  });

  await checkAsync('a pin older than 24 h is renewed on the same key, not re-ranked', async () => {
    const dir = tmpDir('renew');
    const clock = { t: 1_700_000_000_000 };
    const { connector, state } = makeConnector({ keys: [K1, K2], dir, clock });
    connector.initTikTokConnection();
    await new Promise((resolve) => setImmediate(resolve));
    const firstPinnedAt = readStickiness(dir).default.pinned_at;

    // Give the other key far more capacity and age the pin past its day: the
    // stream still stays put, with `pinned_at` renewed and no switch recorded.
    connector.credentialBudgets()[0].cap = 20;
    connector.credentialBudgets()[1].cap = 500;
    clock.t += 25 * 60 * MIN;
    connector.initTikTokConnection();
    await new Promise((resolve) => setImmediate(resolve));
    assert.strictEqual(state.options[state.options.length - 1].signApiKey, K1);
    const stored = readStickiness(dir).default;
    assert.strictEqual(stored.key_id, maskKey(K1));
    assert.strictEqual(stored.switches.length, 0, 'renewal is not a switch');
    assert.strictEqual(stored.pinned_at, clock.t, 'pinned_at was reset');
    assert.ok(stored.pinned_at > firstPinnedAt);
    fs.rmSync(dir, { recursive: true, force: true });
  });

  await checkAsync('a pin on a key removed from the pool is re-pinned as retired', async () => {
    const dir = tmpDir('retired');
    const clock = { t: 1_700_000_000_000 };
    const first = makeConnector({ keys: [K1, K2], dir, clock });
    first.connector.initTikTokConnection();
    await new Promise((resolve) => setImmediate(resolve));
    assert.strictEqual(readStickiness(dir).default.key_id, maskKey(K1));

    // K1 was removed from the environment: the pin cannot be honoured, and the
    // reason is retirement, not a spent counter.
    const second = makeConnector({ keys: [K2, K3], dir, clock });
    second.connector.initTikTokConnection();
    await new Promise((resolve) => setImmediate(resolve));
    assert.strictEqual(second.state.options[0].signApiKey, K2);
    const stored = readStickiness(dir).default;
    assert.strictEqual(stored.key_id, maskKey(K2));
    assert.strictEqual(stored.switches.length, 1);
    assert.strictEqual(stored.switches[0].reason, 'retired');
    // Retirement is not churn: it does not spend the three-switch allowance.
    assert.strictEqual(second.connector.getStatus().switches_today, 0);
    fs.rmSync(dir, { recursive: true, force: true });
  });

  await checkAsync('the stickiness file is mode 600 and shaped per stream', async () => {
    const dir = tmpDir('mode');
    const clock = { t: 1_700_000_000_000 };
    const { connector } = makeConnector({ keys: [K1, K2], dir, clock, streamId: 'stream-x' });
    connector.initTikTokConnection();
    await new Promise((resolve) => setImmediate(resolve));
    const mode = fs.statSync(stickinessFile(dir)).mode & 0o777;
    assert.strictEqual(mode, 0o600, `mode was ${mode.toString(8)}`);
    const stored = readStickiness(dir);
    assert.deepStrictEqual(Object.keys(stored), ['stream-x']);
    assert.deepStrictEqual(Object.keys(stored['stream-x']).sort(), ['key_id', 'pinned_at', 'switches']);
    fs.rmSync(dir, { recursive: true, force: true });
  });

  await checkAsync('stable client identity: rotation changes only signApiKey', async () => {
    const dir = tmpDir('identity');
    const clock = { t: 1_700_000_000_000 };
    const { connector, state } = makeConnector({ keys: [K1, K2], dir, clock });
    connector.initTikTokConnection();
    await new Promise((resolve) => setImmediate(resolve));
    connector.credentialBudgets()[0].cap = 1;
    clock.t += 10 * MIN;
    connector.initTikTokConnection();
    await new Promise((resolve) => setImmediate(resolve));
    assert.strictEqual(state.options.length, 2);
    assert.strictEqual(state.options[0].signApiKey, K1);
    assert.strictEqual(state.options[1].signApiKey, K2);

    for (const options of state.options) {
      assert.deepStrictEqual(
        Object.keys(options).sort(),
        ['processInitialData', 'signApiKey'],
        'no per-attempt header or identity option was added'
      );
      assert.strictEqual(options.processInitialData, false);
      for (const forbidden of ['headers', 'userAgent', 'User-Agent', 'sessionId', 'clientParams']) {
        assert.ok(!(forbidden in options), `${forbidden} must never be set per attempt`);
      }
    }
    fs.rmSync(dir, { recursive: true, force: true });
  });

  await checkAsync('status reports every stickiness and abuse-guard field', async () => {
    const dir = tmpDir('status');
    const clock = { t: 1_700_000_000_000 };
    const { connector } = makeConnector({ keys: [K1, K2], dir, clock });
    connector.credentialBudgets()[0].deferFor(15 * MIN);
    connector.initTikTokConnection();
    await new Promise((resolve) => setImmediate(resolve));
    const status = connector.getStatus();
    for (const field of [
      'key_id', 'key_pinned_at', 'key_pin_age_s', 'switches_today', 'switch_cap_reached',
      'keys', 'pool_attempts_hour', 'pool_ceiling', 'pool_cooled_down',
    ]) {
      assert.ok(field in status, `status is missing ${field}`);
    }
    assert.ok(Array.isArray(status.keys) && status.keys.length === 2);
    for (const key of status.keys) {
      assert.deepStrictEqual(
        Object.keys(key).sort(),
        ['anomaly', 'cap', 'key_id', 'parked_until', 'remaining_day', 'used']
      );
      assert.strictEqual(typeof key.anomaly, 'boolean');
    }
    // Guard: a key over 200 attempts in the day is flagged, not blocked.
    const spent = connector.credentialBudgets()[1];
    spent.cap = 400;
    spent.minuteCap = 1_000;
    spent.hourCap = 1_000;
    for (let i = 0; i < 201; i += 1) spent.tryConsume();
    const flagged = connector.getStatus().keys.find((key) => key.key_id === maskKey(K2));
    assert.strictEqual(flagged.anomaly, true, 'a >200/day key is flagged');
    assert.ok(flagged.used > 200);
    fs.rmSync(dir, { recursive: true, force: true });
  });

  const failed = results.filter((r) => !r.ok);
  console.log(`\n${results.length - failed.length} passed, ${failed.length} failed`);
  process.exit(failed.length === 0 ? 0 : 1);
}

main().catch((err) => {
  console.error('test harness crashed:', err);
  process.exit(1);
});
