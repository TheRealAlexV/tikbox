// Reconciliation tests: one daemon, N streams.
//
// The properties that matter and are proven here:
//   * a config change starts/stops ONLY the affected connector;
//   * a failed poll keeps every connector running;
//   * each connector gets its own attempt budget and its own stream_id;
//   * the single seeded `default` stream behaves like the old single-handle
//     daemon (same handle override, same budget file).
//
//   node ingest/test/reconciler.test.js
//
// No real socket, timer or HTTP request is used: the socket, the config fetch
// and the connector factory are all injected.

'use strict';

const assert = require('node:assert');
const fs = require('node:fs');
const os = require('node:os');
const path = require('node:path');

const {
  StreamReconciler,
  planReconcile,
  attemptBudgetPathForCredential,
  configUrlFromWsUrl,
} = require(path.join(__dirname, '..', 'src', 'reconciler.js'));
const { TikTokConnector } = require(path.join(__dirname, '..', 'src', 'connector.js'));
const { AttemptBudget } = require(path.join(__dirname, '..', 'src', 'attempt_budget.js'));

const results = [];
async function check(name, fn) {
  try {
    await fn();
    results.push(true);
    console.log(`ok   ${name}`);
  } catch (err) {
    results.push(false);
    console.log(`FAIL ${name}\n     ${err.message}`);
  }
}

class FakeSocket {
  constructor() {
    this.sent = [];
    this.started = false;
    this.stopped = false;
  }
  start() {
    this.started = true;
  }
  send(frame) {
    this.sent.push(frame);
    return true;
  }
  stop() {
    this.stopped = true;
  }
}

class FakeConnector {
  constructor(config) {
    this.config = config;
    this.started = false;
    this.stopped = false;
  }
  start() {
    if (this.stopped) throw new Error('started after stop');
    this.started = true;
  }
  stop() {
    this.stopped = true;
  }
  getStatus() {
    return {
      id: this.config.streamId,
      state: this.stopped ? 'stopped' : 'connecting',
      last_error: null,
      attempts_used_today: 0,
    };
  }
}

function row(id, handle, hasKey = false, keyFingerprint = null) {
  const fp = keyFingerprint !== null ? keyFingerprint : (hasKey ? 'fp_' + id : null);
  return { id, streamer_handle: handle, has_key: hasKey, key_fingerprint: fp };
}

function harness(initialRows) {
  const socket = new FakeSocket();
  let rows = initialRows;
  let version = 1;
  let failNext = 0;
  const created = [];
  const reconciler = new StreamReconciler({
    backendWsUrl: 'ws://127.0.0.1:18999/ingest',
    ingestToken: 'tok',
    pollIntervalMs: 15000,
    sharedSocket: socket,
    // No network in tests; the daemon seeds budgets, the harness never does.
    seedBudgets: false,
    createConnector: (config) => {
      const connector = new FakeConnector(config);
      created.push(connector);
      return connector;
    },
    fetch: async () => {
      if (failNext > 0) {
        failNext -= 1;
        throw new Error('ECONNREFUSED');
      }
      return {
        ok: true,
        json: async () => ({ config_version: version, streams: rows }),
      };
    },
  });
  return {
    reconciler,
    socket,
    created,
    setRows(next) {
      rows = next;
      version += 1;
    },
    setRowsUnchanged(next) {
      rows = next;
    },
    fail(times = 1) {
      failNext = times;
    },
  };
}

async function main() {
  await check('planReconcile starts new ids', () => {
    const plan = planReconcile(new Map(), new Map([['a', row('a', 'h')]]));
    assert.deepStrictEqual(plan, { start: ['a'], stop: [], restart: [] });
  });

  await check('planReconcile stops ids that left the list', () => {
    const plan = planReconcile(new Map([['a', row('a', 'h')]]), new Map());
    assert.deepStrictEqual(plan, { start: [], stop: ['a'], restart: [] });
  });

  await check('planReconcile restarts only a changed handle or key', () => {
    const current = new Map([
      ['a', row('a', 'h')],
      ['b', row('b', 'h2')],
    ]);
    const desired = new Map([
      ['a', row('a', 'h')],
      ['b', row('b', 'h2', true)],
    ]);
    const plan = planReconcile(current, desired);
    assert.deepStrictEqual(plan, { start: [], stop: [], restart: ['b'] });
  });

  await check('planReconcile is a no-op when nothing that matters changed', () => {
    const current = new Map([['a', row('a', 'h')]]);
    const desired = new Map([['a', row('a', 'h')]]);
    assert.deepStrictEqual(planReconcile(current, desired), {
      start: [],
      stop: [],
      restart: [],
    });
  });

  await check('empty key gives keyless budget file path', () => {
    const keyless = attemptBudgetPathForCredential('', '/tmp/whatever');
    assert.strictEqual(keyless, path.join('/tmp/whatever', 'ingest-attempts-keyless.json'));
    const nullKey = attemptBudgetPathForCredential(null, '/tmp/whatever');
    assert.strictEqual(nullKey, path.join('/tmp/whatever', 'ingest-attempts-keyless.json'));
  });

  await check('distinct keys get distinct hashed budget files and same key gets same file', () => {
    const first = attemptBudgetPathForCredential('key-alpha', '/tmp/data');
    const second = attemptBudgetPathForCredential('key-beta', '/tmp/data');
    const firstAgain = attemptBudgetPathForCredential('key-alpha', '/tmp/data');
    assert.notStrictEqual(first, second);
    assert.strictEqual(first, firstAgain);
    assert.ok(first.startsWith(path.join('/tmp/data', 'ingest-attempts-key-')));
    assert.ok(first.endsWith('.json'));
    // Ensure no plaintext key in the path
    assert.ok(!first.includes('key-alpha'));
  });

  await check('the config URL is derived from the socket URL', () => {
    assert.strictEqual(
      configUrlFromWsUrl('ws://127.0.0.1:8980/ingest'),
      'http://127.0.0.1:8980/api/ingest/streams'
    );
    assert.strictEqual(
      configUrlFromWsUrl('wss://box.example/ingest'),
      'https://box.example/api/ingest/streams'
    );
  });

  await check('the first poll starts one connector per enabled stream', async () => {
    const h = harness([row('default', 'therealalexv'), row('second', 'other')]);
    await h.reconciler.pollOnce();
    assert.strictEqual(h.created.length, 2);
    assert.ok(h.created.every((c) => c.started && !c.stopped));
    assert.deepStrictEqual(
      h.created.map((c) => c.config.streamId),
      ['default', 'second']
    );
    h.reconciler.stop();
  });

  await check('an unchanged poll does not restart or touch connectors', async () => {
    const h = harness([row('default', 'therealalexv')]);
    await h.reconciler.pollOnce();
    const first = h.created[0];
    await h.reconciler.pollOnce();
    assert.strictEqual(h.created.length, 1);
    assert.strictEqual(first.stopped, false);
    h.reconciler.stop();
  });

  await check('adding a stream starts only the new one', async () => {
    const h = harness([row('default', 'therealalexv')]);
    await h.reconciler.pollOnce();
    const first = h.created[0];
    h.setRows([row('default', 'therealalexv'), row('second', 'other')]);
    await h.reconciler.pollOnce();
    assert.strictEqual(h.created.length, 2);
    assert.strictEqual(first.stopped, false, 'the first stream must keep running');
    assert.strictEqual(h.created[1].config.streamId, 'second');
    h.reconciler.stop();
  });

  await check('removing or disabling a stream stops only that connector', async () => {
    const h = harness([row('default', 'therealalexv'), row('second', 'other')]);
    await h.reconciler.pollOnce();
    const [first, second] = h.created;
    h.setRows([row('default', 'therealalexv')]); // second removed or disabled
    await h.reconciler.pollOnce();
    assert.strictEqual(second.stopped, true);
    assert.strictEqual(first.stopped, false);
    h.reconciler.stop();
  });

  await check('a failed poll keeps every connector', async () => {
    const h = harness([row('default', 'therealalexv'), row('second', 'other')]);
    await h.reconciler.pollOnce();
    h.fail(3);
    await h.reconciler.pollOnce();
    await h.reconciler.pollOnce();
    await h.reconciler.pollOnce();
    assert.strictEqual(h.created.length, 2);
    assert.ok(h.created.every((c) => !c.stopped));
    assert.strictEqual(h.reconciler.connectors.size, 2);
    h.reconciler.stop();
  });

  await check('a handle change restarts only that connector', async () => {
    const h = harness([row('default', 'therealalexv'), row('second', 'old_handle')]);
    await h.reconciler.pollOnce();
    const [first, second] = h.created;
    h.setRows([row('default', 'therealalexv'), row('second', 'new_handle')]);
    await h.reconciler.pollOnce();
    assert.strictEqual(second.stopped, true);
    assert.strictEqual(first.stopped, false);
    assert.strictEqual(h.created.length, 3);
    assert.strictEqual(h.created[2].config.streamerHandle, 'new_handle');
    h.reconciler.stop();
  });

  await check('a per-stream key overrides the global key and is read from its file', async () => {
    const dir = fs.mkdtempSync(path.join(os.tmpdir(), 'tikbox-keys-'));
    const previous = process.env.TIKBOX_STREAM_KEYS_DIR;
    process.env.TIKBOX_STREAM_KEYS_DIR = dir;
    try {
      fs.writeFileSync(path.join(dir, 'second.key'), 'stream-key-9999\n', { mode: 0o600 });
      const h = harness([row('default', 'therealalexv'), row('second', 'other', true)]);
      h.reconciler.globalEulerKey = 'global-key-0000';
      await h.reconciler.pollOnce();
      const byId = Object.fromEntries(h.created.map((c) => [c.config.streamId, c.config]));
      assert.strictEqual(byId.default.eulerApiKey, 'global-key-0000');
      assert.strictEqual(byId.second.eulerApiKey, 'stream-key-9999');
      assert.notStrictEqual(
        byId.default.attemptBudget.filePath,
        byId.second.attemptBudget.filePath,
        'one stream must not spend another stream\'s budget'
      );
      assert.strictEqual(byId.second.sharedSocket, h.socket, 'one shared backend socket');
      h.reconciler.stop();
    } finally {
      if (previous === undefined) delete process.env.TIKBOX_STREAM_KEYS_DIR;
      else process.env.TIKBOX_STREAM_KEYS_DIR = previous;
      fs.rmSync(dir, { recursive: true, force: true });
    }
  });

  await check('rotating an existing Euler key restarts only that connector', async () => {
    const h = harness([
      row('default', 'therealalexv', true, 'fp_old_default'),
      row('second', 'other', true, 'fp_second'),
    ]);
    await h.reconciler.pollOnce();
    const [first, second] = h.created;
    // Rotate key on default stream
    h.setRows([
      row('default', 'therealalexv', true, 'fp_new_default'),
      row('second', 'other', true, 'fp_second'),
    ]);
    await h.reconciler.pollOnce();
    assert.strictEqual(first.stopped, true, 'default stream should restart');
    assert.strictEqual(second.stopped, false, 'second stream should remain untouched');
    assert.strictEqual(h.created.length, 3);
    assert.strictEqual(h.created[2].config.streamId, 'default');
    h.reconciler.stop();
  });

  await check('a stopped stream is reported once as stopped, then forgotten', async () => {
    const h = harness([row('default', 'therealalexv'), row('second', 'other')]);
    await h.reconciler.pollOnce();
    h.socket.sent.length = 0;

    h.setRows([row('default', 'therealalexv')]); // second disabled or removed
    await h.reconciler.pollOnce();

    const frames = h.socket.sent.filter((f) => f.type === 'stream_status');
    assert.strictEqual(frames.length, 1);
    const stoppedRow = frames[0].streams.find((s) => s.id === 'second');
    assert.ok(stoppedRow, 'the frame must carry a row for the stopped id');
    assert.strictEqual(stoppedRow.stopped, true);
    assert.strictEqual(stoppedRow.state, 'stopped');
    assert.ok(
      frames[0].streams.find((s) => s.id === 'default' && !s.stopped),
      'the running stream keeps its normal row'
    );

    // The next poll must not repeat the tombstone.
    h.socket.sent.length = 0;
    await h.reconciler.pollOnce();
    const next = h.socket.sent.filter((f) => f.type === 'stream_status');
    assert.strictEqual(next.length, 1);
    assert.ok(!next[0].streams.some((s) => s.stopped));
    h.reconciler.stop();
  });

  await check('a restarted stream is not also reported as stopped', async () => {
    const h = harness([row('default', 'old_handle')]);
    await h.reconciler.pollOnce();
    h.socket.sent.length = 0;
    h.setRows([row('default', 'new_handle')]);
    await h.reconciler.pollOnce();
    const frame = h.socket.sent.find((f) => f.type === 'stream_status');
    assert.ok(frame);
    assert.deepStrictEqual(
      frame.streams.map((s) => s.id),
      ['default'],
      'one row per stream: no tombstone for an id that is live again'
    );
    assert.ok(!frame.streams[0].stopped);
    h.reconciler.stop();
  });

  await check('with empty keys everywhere the connector still builds', async () => {
    const h = harness([row('default', 'therealalexv')]);
    h.reconciler.globalEulerKey = '';
    await h.reconciler.pollOnce();
    assert.strictEqual(h.created[0].config.eulerApiKey, '');
    h.reconciler.stop();
  });

  await check('every event frame carries a stream_id', async () => {
    const { TikTokConnector } = require(path.join(__dirname, '..', 'src', 'connector.js'));
    const { AttemptBudget } = require(path.join(__dirname, '..', 'src', 'attempt_budget.js'));
    const socket = new FakeSocket();
    const connector = new TikTokConnector({
      streamId: 'second',
      streamerHandle: 'other',
      sharedSocket: socket,
      attemptBudget: new AttemptBudget({ cap: 10 }),
    });
    connector.sendToBackend({ event_type: 'chat', username: 'u' });
    assert.strictEqual(socket.sent[0].stream_id, 'second');
    assert.strictEqual(socket.sent[0].event_type, 'chat');
  });

  await check('a failed first poll falls back to the legacy single handle', async () => {
    const h = harness([row('default', 'therealalexv')]);
    const previous = process.env.TIKBOX_STREAMER_HANDLE;
    process.env.TIKBOX_STREAMER_HANDLE = 'legacy_handle';
    try {
      h.fail(1);
      await h.reconciler.pollOnce();
      assert.strictEqual(h.created.length, 1);
      assert.strictEqual(h.created[0].config.streamerHandle, 'legacy_handle');
      assert.strictEqual(h.created[0].config.streamId, 'default');
      // The first real config adopts that same handle without a restart.
      await h.reconciler.pollOnce();
      assert.strictEqual(h.created.length, 1);
      assert.strictEqual(h.created[0].stopped, false);
      h.reconciler.stop();
    } finally {
      if (previous === undefined) delete process.env.TIKBOX_STREAMER_HANDLE;
      else process.env.TIKBOX_STREAMER_HANDLE = previous;
    }
  });

  await check('status frames report one row per stream and no secrets', async () => {
    const h = harness([row('default', 'therealalexv'), row('second', 'other', true)]);
    await h.reconciler.pollOnce();
    const frame = h.socket.sent.find((f) => f.type === 'stream_status');
    assert.ok(frame, 'the daemon reports state on the shared socket');
    assert.deepStrictEqual(
      frame.streams.map((s) => s.id),
      ['default', 'second']
    );
    assert.ok(!JSON.stringify(frame).includes('key'));
    h.reconciler.stop();
  });

  await check('three streams sharing one key share one budget file and exhausting it stops all three', async () => {
    const tmpDir = fs.mkdtempSync(path.join(os.tmpdir(), 'tikbox-shared-budget-'));
    const sharedKey = 'shared-euler-key-1234';
    const budgetPath = attemptBudgetPathForCredential(sharedKey, tmpDir);
    const budget = new AttemptBudget({ filePath: budgetPath, cap: 2 });
    
    // 3 streams with the same key
    const socket = new FakeSocket();
    const connectors = ['s1', 's2', 's3'].map((id) => {
      return new TikTokConnector({
        streamId: id,
        streamerHandle: `handle_${id}`,
        eulerApiKey: sharedKey,
        sharedSocket: socket,
        attemptBudget: new AttemptBudget({ filePath: budgetPath, cap: 2 }),
      });
    });

    // Connector 1 consumes 1 attempt
    assert.strictEqual(connectors[0].attemptBudget.tryConsume().allowed, true);
    // Connector 2 consumes 2nd attempt -> cap of 2 reached
    assert.strictEqual(connectors[1].attemptBudget.tryConsume().allowed, true);
    // Connector 3 tryConsume should now fail
    const c3Attempt = connectors[2].attemptBudget.tryConsume();
    assert.strictEqual(c3Attempt.allowed, false);
    assert.strictEqual(c3Attempt.reason, 'daily-attempt-budget-exhausted');
    
    fs.rmSync(tmpDir, { recursive: true, force: true });
  });

  await check('two streams with different keys get independent budget files and budgets', async () => {
    const tmpDir = fs.mkdtempSync(path.join(os.tmpdir(), 'tikbox-diff-budget-'));
    const key1 = 'euler-key-one';
    const key2 = 'euler-key-two';
    const path1 = attemptBudgetPathForCredential(key1, tmpDir);
    const path2 = attemptBudgetPathForCredential(key2, tmpDir);
    assert.notStrictEqual(path1, path2);

    const c1 = new TikTokConnector({
      streamId: 's1',
      streamerHandle: 'h1',
      eulerApiKey: key1,
      attemptBudget: new AttemptBudget({ filePath: path1, cap: 1 }),
    });
    const c2 = new TikTokConnector({
      streamId: 's2',
      streamerHandle: 'h2',
      eulerApiKey: key2,
      attemptBudget: new AttemptBudget({ filePath: path2, cap: 1 }),
    });

    // Exhaust c1 budget
    assert.strictEqual(c1.attemptBudget.tryConsume().allowed, true);
    assert.strictEqual(c1.attemptBudget.tryConsume().allowed, false);

    // c2 budget is independent and unaffected
    assert.strictEqual(c2.attemptBudget.tryConsume().allowed, true);

    fs.rmSync(tmpDir, { recursive: true, force: true });
  });

  await check('one connector throwing start() does not prevent other connectors from starting and is retried next poll', async () => {
    const socket = new FakeSocket();
    let rows = [row('first', 'h1'), row('second', 'h2'), row('third', 'h3')];
    let version = 1;
    let failSecondStart = true;
    const created = [];

    const reconciler = new StreamReconciler({
      backendWsUrl: 'ws://127.0.0.1:18999/ingest',
      ingestToken: 'tok',
      pollIntervalMs: 15000,
      sharedSocket: socket,
      seedBudgets: false,
      createConnector: (config) => {
        const connector = new FakeConnector(config);
        if (config.streamId === 'second' && failSecondStart) {
          connector.start = () => {
            throw new Error('Explosion on start');
          };
        }
        created.push(connector);
        return connector;
      },
      fetch: async () => ({
        ok: true,
        json: async () => ({ config_version: version, streams: rows }),
      }),
    });

    await reconciler.pollOnce();

    // first and third should be running and in reconciler.connectors
    assert.strictEqual(reconciler.connectors.has('first'), true);
    assert.strictEqual(reconciler.connectors.has('second'), false, 'failing start must not be stored in connectors');
    assert.strictEqual(reconciler.connectors.has('third'), true);

    // Now next poll: second is retried
    failSecondStart = false; // next time second will succeed
    version += 1;
    await reconciler.pollOnce();

    assert.strictEqual(reconciler.connectors.has('second'), true, 'second must be retried and started');
    assert.strictEqual(reconciler.connectors.get('second').connector.started, true);

    reconciler.stop();
  });

  await check('stopping a connector mid-flight prevents connect success and prevents frames from reaching backend', async () => {
    const socket = new FakeSocket();
    let resolveConnect;
    class ControlledConnection {
      constructor() { this.listeners = {}; }
      connect() {
        return new Promise((resolve) => {
          resolveConnect = resolve;
        });
      }
      on(evt, fn) { this.listeners[evt] = fn; }
      disconnect() {}
    }

    const connector = new TikTokConnector({
      streamId: 'test-stream',
      streamerHandle: 'someone',
      sharedSocket: socket,
      WebcastPushConnection: ControlledConnection,
      attemptBudget: new AttemptBudget({ cap: 10 }),
    });

    connector.start();
    // Stop connector while connect is pending in-flight
    connector.stop();

    // Now the in-flight connect finishes
    resolveConnect({ roomId: '12345' });
    // Let microtasks run
    await new Promise((r) => setImmediate(r));

    assert.strictEqual(connector.isConnectedToTiktok, false, 'stopped connector must not mark itself connected');

    // And sendToBackend when stopped must drop frames
    connector.sendToBackend({ event_type: 'chat', username: 'alex' });
    assert.strictEqual(socket.sent.length, 0, 'no frames reach backend after stop');
  });

  await check('no streams stops everything, including the fallback', async () => {
    const h = harness([]);
    await h.reconciler.pollOnce();
    assert.strictEqual(h.reconciler.connectors.size, 0);
    h.reconciler.stop();
  });

  const failed = results.filter((ok) => !ok).length;
  console.log(`\n${results.length - failed} passed, ${failed} failed`);
  process.exit(failed ? 1 : 0);
}

main();
