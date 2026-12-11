'use strict';

// One daemon, N streams.
//
// The backend owns the stream list (``/api/streams``); this reconciler is the
// only thing that decides which TikTok connections exist. It polls
// ``GET /api/ingest/streams`` with the ingest token, compares
// ``config_version``, and then starts/stops individual connectors. Two rules
// matter more than the rest:
//
//   * a failed or timed-out poll KEEPS current state -- a backend blip must not
//     take every room offline;
//   * only the affected connector is touched -- adding, removing or editing one
//     stream never interrupts another stream's event flow.
//
// Every connector shares one backend WebSocket and one AttemptBudget each, so a
// single room in a connect loop spends only its own signing budget.

const crypto = require('node:crypto');
const fs = require('node:fs');
const path = require('node:path');

const log = require('./redact');
const { TikTokConnector, defaultAttemptBudgetPath } = require('./connector');
const { AttemptBudget } = require('./attempt_budget');
const { resolveKeyPool, maskKey } = require('./key_pool');
const { BackendSocket } = require('./backend_socket');

const DEFAULT_POLL_MS = 15_000;
const CONFIG_TIMEOUT_MS = 8_000;
const DATA_DIR = path.join(__dirname, '..', '..', 'data');
const DEFAULT_STREAM_ID = 'default';

function configUrlFromWsUrl(wsUrl) {
  try {
    const url = new URL(wsUrl || 'ws://127.0.0.1:8980/ingest');
    url.protocol = url.protocol === 'wss:' ? 'https:' : 'http:';
    url.pathname = '/api/ingest/streams';
    url.search = '';
    url.hash = '';
    return url.toString();
  } catch (err) {
    return 'http://127.0.0.1:8980/api/ingest/streams';
  }
}

function attemptBudgetPathForCredential(eulerApiKey, dataDir = DATA_DIR) {
  const key = typeof eulerApiKey === 'string' ? eulerApiKey.trim() : '';
  if (!key) {
    return path.join(dataDir, 'ingest-attempts-keyless.json');
  }
  const digest = crypto.createHash('sha256').update(key).digest('hex').slice(0, 12);
  return path.join(dataDir, `ingest-attempts-key-${digest}.json`);
}

function streamKeysDir() {
  return process.env.TIKBOX_STREAM_KEYS_DIR || path.join(DATA_DIR, 'stream-keys');
}

function readPerStreamKey(streamId) {
  try {
    return fs.readFileSync(path.join(streamKeysDir(), `${streamId}.key`), 'utf8').trim();
  } catch (err) {
    return '';
  }
}

/**
 * The whole start/stop decision, as a pure function.
 *
 * ``current`` maps id -> {streamer_handle, has_key, key_fingerprint}; ``desired`` has the same
 * shape. A row that only changed its display_name or sort_order produces no
 * plan, because neither affects a connection.
 */
function planReconcile(current, desired) {
  const stop = [];
  const start = [];
  const restart = [];

  for (const id of current.keys()) {
    if (!desired.has(id)) stop.push(id);
  }
  for (const [id, want] of desired) {
    const have = current.get(id);
    if (!have) {
      start.push(id);
      continue;
    }
    const keyChanged = (have.key_fingerprint ?? (have.has_key ? 'has_key' : null)) !==
                       (want.key_fingerprint ?? (want.has_key ? 'has_key' : null));
    if (have.streamer_handle !== want.streamer_handle || keyChanged) restart.push(id);
  }

  return { start, stop, restart };
}

class StreamReconciler {
  constructor(options = {}) {
    const backendWsUrl =
      options.backendWsUrl || process.env.TIKBOX_BACKEND_INGEST_WS || 'ws://127.0.0.1:8980/ingest';
    this.backendWsUrl = backendWsUrl;
    this.configUrl =
      options.configUrl || process.env.TIKBOX_CONFIG_URL || configUrlFromWsUrl(backendWsUrl);
    this.ingestToken = options.ingestToken || process.env.TIKBOX_INGEST_TOKEN || '';
    this.pollIntervalMs = Number(options.pollIntervalMs) || DEFAULT_POLL_MS;
    this.globalEulerKeys = resolveKeyPool(
      { eulerApiKey: options.eulerApiKey, eulerApiKeys: options.eulerApiKeys },
      process.env
    );
    this.globalEulerKey = this.globalEulerKeys[0] || '';
    // Injectable for tests: no real socket, no real HTTP.
    this.sharedSocket =
      options.sharedSocket || new BackendSocket({ url: backendWsUrl, token: this.ingestToken });
    this.fetchImpl = options.fetch || globalThis.fetch;
    this.createConnector = options.createConnector || ((config) => new TikTokConnector(config));
    // Seeding hits the network once per connector start; tests turn it off.
    this.seedBudgets = options.seedBudgets !== undefined ? Boolean(options.seedBudgets) : true;
    this.log = options.logger || log;

    this.connectors = new Map(); // id -> {connector, streamerHandle, has_key, key_fingerprint}
    this.configVersion = null;
    this._pollTimer = null;
    this._polling = false;
    this._stopped = false;
    this._fallbackStarted = false;
    // Ids taken down since the last status frame: the backend would otherwise
    // keep reporting them as connected forever.
    this._justStopped = new Set();
  }

  start() {
    this.sharedSocket.start();
    this.pollOnce().catch((err) => this.log.error('[Ingest] First poll failed:', err.message));
    this._pollTimer = setInterval(() => {
      this.pollOnce().catch((err) => this.log.error('[Ingest] Poll failed:', err.message));
    }, this.pollIntervalMs);
    // The poll timer must not hold the process open by itself.
    if (typeof this._pollTimer.unref === 'function') this._pollTimer.unref();
  }

  async pollOnce() {
    if (this._polling || this._stopped) return null;
    this._polling = true;
    try {
      const config = await this.fetchConfig();
      if (!config) return null; // fetchConfig already logged and kept state
      this.reconcile(config);
      return config;
    } finally {
      this._polling = false;
      this.reportStatus();
    }
  }

  async fetchConfig() {
    const controller = new AbortController();
    const timer = setTimeout(() => controller.abort(), CONFIG_TIMEOUT_MS);
    try {
      const response = await this.fetchImpl(this.configUrl, {
        headers: { Authorization: `Bearer ${this.ingestToken}` },
        signal: controller.signal,
      });
      if (!response.ok) throw new Error(`config endpoint answered ${response.status}`);
      return await response.json();
    } catch (err) {
      const reason = err && err.name === 'AbortError' ? 'timeout' : (err && err.message) || String(err);
      // KEEP CURRENT STATE. Stopping every connector because one poll failed
      // would turn a backend restart into a full outage for every room.
      this.log.warn(
        `[Ingest] Config poll failed (${reason}); keeping ${this.connectors.size} connector(s).`
      );
      this._maybeStartLegacyFallback();
      return null;
    } finally {
      clearTimeout(timer);
    }
  }

  reconcile(config) {
    const rows = Array.isArray(config.streams) ? config.streams : [];
    const desired = new Map();
    for (const row of rows) {
      if (!row || !row.id) continue;
      desired.set(row.id, {
        streamer_handle: this.resolveHandle(row),
        has_key: Boolean(row.has_key),
        key_fingerprint: row.key_fingerprint ?? null,
      });
    }

    const versionChanged = config.config_version !== this.configVersion;
    this.configVersion = config.config_version;

    // A poll whose version is unchanged and whose stream set matches cannot
    // have anything to start or stop; skip the comparison churn.
    if (!versionChanged && this.connectors.size === desired.size) return;

    const current = new Map();
    for (const [id, entry] of this.connectors) {
      current.set(id, {
        streamer_handle: entry.streamerHandle,
        has_key: entry.has_key,
        key_fingerprint: entry.key_fingerprint ?? null,
      });
    }
    const plan = planReconcile(current, desired);

    for (const id of plan.stop) this._stopConnector(id, 'removed or disabled');
    for (const id of plan.restart) this._stopConnector(id, 'handle or key changed');
    for (const id of [...plan.start, ...plan.restart]) {
      try {
        this._startConnector(id, desired.get(id));
      } catch (err) {
        this.log.error(`[Ingest] Failed to start connector for stream ${id}:`, (err && err.message) || err);
      }
    }

    this.log.info(
      `[Ingest] Reconciled streams (config_version ${this.configVersion}): ` +
        `started=${JSON.stringify(plan.start)} restarted=${JSON.stringify(plan.restart)} ` +
        `stopped=${JSON.stringify(plan.stop)} kept=${this.connectors.size - plan.start.length}`
    );
  }

  resolveHandle(row) {
    // Single-handle parity: for 'default', an operator's existing
    // TIKBOX_STREAMER_HANDLE still wins over the seeded row. Any other stream
    // is whatever the row says.
    if (row.id === DEFAULT_STREAM_ID && process.env.TIKBOX_STREAMER_HANDLE) {
      return process.env.TIKBOX_STREAMER_HANDLE;
    }
    return row.streamer_handle;
  }

  // The daemon's pool, with `globalEulerKey` still honoured as the single key it
  // has always been (tests and older callers set it directly).
  globalKeyPool() {
    if (this.globalEulerKeys.length <= 1) return this.globalEulerKey ? [this.globalEulerKey] : [];
    return this.globalEulerKeys;
  }

  _startConnector(streamId, want) {
    const perStreamKey = want.has_key ? readPerStreamKey(streamId) : '';
    if (want.has_key && !perStreamKey) {
      this.log.warn(
        `[Ingest] Stream ${streamId} is marked as having its own Euler key but the key ` +
          'file was not readable; using EULER_API_KEY.'
      );
    }
    // A per-stream key file is a pool of one; without one, the stream may walk
    // the daemon's staged pool, rotating between attempts.
    const eulerApiKeys = perStreamKey ? [perStreamKey] : this.globalKeyPool();
    const eulerApiKey = eulerApiKeys[0] || '';
    // One budget per key, each in its own file: the counters are per credential
    // and the account lock is per credential file too. With a single key the
    // reconciler still owns the budget so it can seed it before start.
    const budget =
      eulerApiKeys.length <= 1
        ? new AttemptBudget({
            filePath: attemptBudgetPathForCredential(eulerApiKey),
            streamId,
            keyed: Boolean(eulerApiKey),
            apiKey: eulerApiKey,
            cap: process.env.TIKBOX_ATTEMPT_CAP,
          })
        : null;

    const connector = this.createConnector({
      streamId,
      streamerHandle: want.streamer_handle,
      backendWsUrl: this.backendWsUrl,
      ingestToken: this.ingestToken,
      eulerApiKey,
      eulerApiKeys,
      sharedSocket: this.sharedSocket,
      ...(budget ? { attemptBudget: budget } : {}),
    });
    const entry = {
      connector,
      streamerHandle: want.streamer_handle,
      has_key: want.has_key,
      key_fingerprint: want.key_fingerprint ?? null,
    };
    const budgets = budget
      ? [budget]
      : typeof connector.credentialBudgets === 'function'
        ? connector.credentialBudgets()
        : [];
    if (this.seedBudgets && budgets.some((candidate) => candidate.filePath)) {
      // Ask the sign server what is left before the first attempt: a deleted or
      // stale local file must not look like a fresh allowance. Registered first
      // so a stop during the seed cannot be lost, then started.
      this.connectors.set(streamId, entry);
      Promise.all(
        budgets.map((candidate) =>
          candidate
            .seedFromRateLimits(this.fetchImpl)
            .catch((err) => this.log.warn(`[Ingest] rate_limits seed failed: ${err.message}`))
        )
      ).then(() => {
        if (this.connectors.get(streamId) !== entry) return; // stopped meanwhile
        try {
          connector.start();
        } catch (err) {
          this.connectors.delete(streamId);
          this.log.error(`[Ingest] Stream ${streamId} failed to start: ${err.message}`);
        }
      });
    } else {
      connector.start();
      this.connectors.set(streamId, entry);
    }
    // Never log a key value, only which source supplied one and how many keys
    // the stream may rotate through.
    const keySource = perStreamKey ? 'per-stream' : this.globalEulerKey ? 'global' : 'none';
    const rotation = eulerApiKeys.length > 1
      ? `, keys: ${eulerApiKeys.map((key) => maskKey(key)).join('/')}`
      : '';
    this.log.info(
      `[Ingest] Stream ${streamId} started for @${want.streamer_handle} (key: ${keySource}${rotation})`
    );
  }

  _stopConnector(streamId, reason) {
    const entry = this.connectors.get(streamId);
    if (!entry) return;
    this.connectors.delete(streamId);
    entry.connector.stop();
    this._justStopped.add(streamId);
    this.log.info(`[Ingest] Stream ${streamId} stopped (${reason}).`);
  }

  _maybeStartLegacyFallback() {
    // Until one config has ever been read, there is no list to reconcile
    // against. Rather than leave a fresh daemon with zero connectors when the
    // backend is briefly unreachable, fall back to the exact single-handle
    // behaviour of the previous daemon; the first successful poll adopts it.
    if (this._fallbackStarted || this.configVersion !== null || this.connectors.size > 0) return;
    this._fallbackStarted = true;
    const handle = process.env.TIKBOX_STREAMER_HANDLE || 'therealalexv';
    this.log.warn(
      `[Ingest] No stream config yet; starting the legacy single connector for @${handle} ` +
        'until the first successful poll.'
    );
    this._startConnector(DEFAULT_STREAM_ID, {
      streamer_handle: handle,
      has_key: false,
      key_fingerprint: null,
    });
  }

  statusFrames() {
    const live = [...this.connectors.entries()].map(([id, entry]) => ({
      ...entry.connector.getStatus(),
      id,
    }));
    const liveIds = new Set(this.connectors.keys());
    // A restart stops and immediately restarts the same id; that id is live
    // again in this frame, so it must not also be reported as stopped.
    const stopped = [...this._justStopped]
      .filter((id) => !liveIds.has(id))
      .map((id) => ({
        id,
        state: 'stopped',
        stopped: true,
        last_error: null,
        attempts_used_today: null,
      }));
    return [...stopped, ...live];
  }

  // A tiktok-live-connector throw reached the process-level CrashGuard. Mark
  // every live connector suspect; each one clears itself on its next event and
  // otherwise reconnects through its own attempt budget after the quiet window.
  noteLibraryCrash() {
    for (const { connector } of this.connectors.values()) {
      if (connector && typeof connector.noteCaughtLibraryError === 'function') {
        connector.noteCaughtLibraryError();
      }
    }
  }

  reportStatus() {
    const frames = this.statusFrames();
    this._justStopped.clear();
    if (!frames.length) return;
    this.sharedSocket.send({ type: 'stream_status', streams: frames });
  }

  stop() {
    this._stopped = true;
    if (this._pollTimer) clearInterval(this._pollTimer);
    this._pollTimer = null;
    for (const id of [...this.connectors.keys()]) this._stopConnector(id, 'daemon stopping');
    this.sharedSocket.stop();
  }
}

module.exports = {
  StreamReconciler,
  planReconcile,
  attemptBudgetPathForCredential,
  configUrlFromWsUrl,
  readPerStreamKey,
  DEFAULT_POLL_MS,
};
