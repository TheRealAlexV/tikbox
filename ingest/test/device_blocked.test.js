// Device handshake refusals (`handshake-msg: DEVICE_BLOCKED`).
//
// What this protects against: TikTok refuses a WebSocket upgrade with
// `DEVICE_BLOCKED` when it dislikes the anonymous device identity (ttwid +
// device_id). It is not the Euler key, the room or the account -- the failing
// attempt and the succeeding one used the same pinned key 60 s apart. Before
// this class existed the daemon treated it as `unknown`, which charged the paid
// daily attempt budget, escalated 60 s -> 5 m -> 15 m -> 60 m (an hour off the
// air over a transient device rejection) and only kept the key pin by accident.
//
// Deterministic: injected clock, file-backed budgets/stickiness in a temp dir,
// stubbed vendor connection, recorder instead of a real timer.
//
//   node ingest/test/device_blocked.test.js

'use strict';

const assert = require('node:assert');
const fs = require('node:fs');
const os = require('node:os');
const path = require('node:path');

const {
  TikTokConnector,
  computeBackoffDelayMs,
  classifyConnectError,
  DEVICE_BLOCKED_STEPS_MS,
  DEVICE_BLOCKED_TOP_MS,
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

const MIN = 60_000;

function tmpDir(tag) {
  return fs.mkdtempSync(path.join(os.tmpdir(), `tikbox-device-${tag}-`));
}

// What tiktok-live-connector 2.5.0 throws for a rejected upgrade: it reads the
// `handshake-msg` header and wraps it in this message.
function deviceBlocked(message) {
  return new Error(
    message || 'Error connecting to WebSocket with message: DEVICE_BLOCKED'
  );
}

function settle() {
  return new Promise((resolve) => setImmediate(resolve));
}

function makeConnector({ keys, dir, clock, connectImpl }) {
  const state = { constructs: 0, delays: [], options: [], handles: [] };
  const connector = new TikTokConnector({
    streamId: 'default',
    streamerHandle: 'someone',
    backendWsUrl: 'ws://127.0.0.1:8980/ingest',
    eulerApiKeys: keys,
    budgetDir: dir,
    now: () => clock.t,
  });
  connector.WebcastPushConnection = class {
    constructor(handle, options) {
      state.constructs += 1;
      state.handles.push(handle);
      state.options.push(options);
    }
    on() {}
    connect() {
      return connectImpl();
    }
    disconnect() {}
  };
  connector._scheduleReconnect = (ms, reason) => state.delays.push({ ms, reason });
  return { connector, state };
}

async function main() {
  check('DEVICE_BLOCKED classifies as device_blocked', () => {
    assert.strictEqual(classifyConnectError(deviceBlocked()), 'device_blocked');
    assert.strictEqual(classifyConnectError(new Error('DEVICE_BLOCKED')), 'device_blocked');
  });

  check('the token inside a longer handshake-msg body classifies as device_blocked', () => {
    assert.strictEqual(
      classifyConnectError(
        deviceBlocked(
          'Error connecting to WebSocket with message: DEVICE_BLOCKED; retry with a new ttwid'
        )
      ),
      'device_blocked'
    );
  });

  check('mixed case classifies as device_blocked', () => {
    assert.strictEqual(classifyConnectError(new Error('device_blocked')), 'device_blocked');
    assert.strictEqual(classifyConnectError(new Error('Device_Blocked')), 'device_blocked');
    assert.strictEqual(
      classifyConnectError(new Error('handshake-msg: device-BLOCKED')),
      'device_blocked'
    );
  });

  check('a device block is not swallowed by the auth or offline buckets', () => {
    // "forbidden"/"offline" words must not win over the explicit device token.
    assert.strictEqual(
      classifyConnectError(new Error('forbidden: DEVICE_BLOCKED')),
      'device_blocked'
    );
    assert.strictEqual(
      classifyConnectError(new Error('room offline; DEVICE_BLOCKED')),
      'device_blocked'
    );
  });

  check('device_blocked ladder is 15s, 30s, then 60s forever', () => {
    const seq = [1, 2, 3, 4, 5].map((n) => computeBackoffDelayMs(n, 'device_blocked'));
    assert.deepStrictEqual(seq, [15_000, 30_000, 60_000, 60_000, 60_000]);
    assert.deepStrictEqual(DEVICE_BLOCKED_STEPS_MS, [15_000, 30_000, 60_000]);
    assert.strictEqual(DEVICE_BLOCKED_TOP_MS, 60_000);
    // The 5-minute rung and the 60-minute top are never reachable.
    assert.ok(seq.every((ms) => ms <= 60_000));
  });

  check('a normal unknown error still climbs the old 60s -> 5m -> 15m -> 60m ladder', () => {
    const seq = [1, 2, 3, 4, 5].map((n) => computeBackoffDelayMs(n, 'unknown'));
    assert.deepStrictEqual(seq, [60_000, 300_000, 900_000, 3_600_000, 3_600_000]);
  });

  await checkAsync('three device blocks do not rotate the key or move the pin', async () => {
    const dir = tmpDir('pin');
    const clock = { t: 1_760_000_000_000 };
    const keys = ['euler-key-alpha-1111', 'euler-key-beta-2222'];
    const { connector } = makeConnector({
      keys,
      dir,
      clock,
      connectImpl: () => Promise.reject(deviceBlocked()),
    });
    connector.initTikTokConnection();
    await settle();
    const keyId = connector._keyId;
    const index = connector._credentialIndex;
    const pin = connector._stickiness.get('default');
    assert.ok(pin && pin.key_id, 'the first attempt pins a key');
    for (let i = 0; i < 2; i += 1) {
      clock.t += 30_000;
      connector.initTikTokConnection();
      await settle();
    }
    assert.strictEqual(connector._keyId, keyId, 'the key id never changed');
    assert.strictEqual(connector._credentialIndex, index, 'the key index never changed');
    assert.strictEqual(connector.eulerApiKey, keys[0], 'still signing with the pinned key');
    const pinAfter = connector._stickiness.get('default');
    assert.strictEqual(pinAfter.key_id, pin.key_id, 'the pin never moved');
    assert.strictEqual(connector.getStatus().switches_today, 0, 'no rotation was recorded');
  });

  await checkAsync('the daily attempt budget is untouched while device_blocked_today increments', async () => {
    const dir = tmpDir('budget');
    const clock = { t: 1_760_000_000_000 };
    const { connector } = makeConnector({
      keys: ['euler-key-alpha-1111'],
      dir,
      clock,
      connectImpl: () => Promise.reject(deviceBlocked()),
    });
    for (let i = 0; i < 3; i += 1) {
      connector.initTikTokConnection();
      await settle();
      clock.t += 30_000;
    }
    const status = connector.getStatus();
    assert.strictEqual(status.attempts_used_today, 0, 'no charge survived the refund');
    assert.strictEqual(status.attempts_wasted, 0, 'not counted as waste');
    assert.deepStrictEqual(status.attempts_wasted_by_class, {});
    assert.strictEqual(status.device_blocked_today, 3);
    assert.strictEqual(status.last_failure_class, 'device_blocked');
    // The refund is visible, so an operator can tell this apart from "never tried".
    assert.strictEqual(status.refunded_today, 3);
  });

  await checkAsync('the connection object is recreated on each retry', async () => {
    const dir = tmpDir('recreate');
    const clock = { t: 1_760_000_000_000 };
    const { connector, state } = makeConnector({
      keys: ['euler-key-alpha-1111'],
      dir,
      clock,
      connectImpl: () => Promise.reject(deviceBlocked()),
    });
    connector.initTikTokConnection();
    await settle();
    assert.strictEqual(state.constructs, 1);
    clock.t += 15_000;
    connector.initTikTokConnection();
    await settle();
    assert.strictEqual(state.constructs, 2, 'a second instance was built, not reused');
    clock.t += 30_000;
    connector.initTikTokConnection();
    await settle();
    assert.strictEqual(state.constructs, 3, 'a third instance was built');
    // Each instance gets the same handle; the identity lives in the library's
    // per-instance device id, not in the handle.
    assert.deepStrictEqual(state.handles, ['someone', 'someone', 'someone']);
  });

  await checkAsync('the retry wait is 15s/30s/60s and is reported as next_allowed_at', async () => {
    const dir = tmpDir('ladder');
    const clock = { t: 1_760_000_000_000 };
    const { connector, state } = makeConnector({
      keys: ['euler-key-alpha-1111'],
      dir,
      clock,
      connectImpl: () => Promise.reject(deviceBlocked()),
    });
    for (let i = 0; i < 4; i += 1) {
      connector.initTikTokConnection();
      await settle();
      clock.t += 60_000;
    }
    assert.deepStrictEqual(
      state.delays.map((d) => d.ms),
      [15_000, 30_000, 60_000, 60_000]
    );
    assert.ok(state.delays.every((d) => d.reason === 'device_blocked'));
    const status = connector.getStatus();
    assert.ok(status.next_allowed_at > 0, 'a retry time is reported');
    assert.ok(status.retry_after_ms <= 60_000, 'never an hour-long wait');
  });

  await checkAsync('device_blocked does not defer the shared budget', async () => {
    const dir = tmpDir('defer');
    const clock = { t: 1_760_000_000_000 };
    const { connector } = makeConnector({
      keys: ['euler-key-alpha-1111'],
      dir,
      clock,
      connectImpl: () => Promise.reject(deviceBlocked()),
    });
    connector.initTikTokConnection();
    await settle();
    // Another stream row on the same account must not be parked by a per-device
    // refusal: only this stream waits.
    assert.strictEqual(connector.attemptBudget.status().next_allowed_at, null);
  });

  await checkAsync('a normal unknown failure is unaffected by the new class', async () => {
    const dir = tmpDir('unknown');
    const clock = { t: 1_760_000_000_000 };
    const { connector, state } = makeConnector({
      keys: ['euler-key-alpha-1111'],
      dir,
      clock,
      connectImpl: () => Promise.reject(new Error('handshake failed')),
    });
    connector.initTikTokConnection();
    await settle();
    assert.deepStrictEqual(state.delays.map((d) => d.ms), [60_000]);
    assert.strictEqual(state.delays[0].reason, 'unknown');
    // The old accounting still applies: a charge for the attempt is kept.
    const status = connector.getStatus();
    assert.strictEqual(status.attempts_used_today, 1);
    assert.strictEqual(status.attempts_wasted, 1);
    assert.strictEqual(status.device_blocked_today, 0);
  });

  const failed = results.filter((r) => !r.ok);
  console.log(`\n${results.length - failed.length} passed, ${failed.length} failed`);
  process.exit(failed.length === 0 ? 0 : 1);
}

main().catch((err) => {
  console.error('test harness crashed:', err);
  process.exit(1);
});
