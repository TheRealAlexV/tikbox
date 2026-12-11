'use strict';

// -----------------------------------------------------------------------------
// Sticky per-stream key pinning, and the abuse guards around it.
// -----------------------------------------------------------------------------
// Three Euler keys from one IP behaving like three different users is the
// failure mode that gets accounts suspended: TikTok sees a load balancer, not
// a viewer. A stream must look like one steady client on one credential, so
// the key a stream first signs with is *pinned* for 24 h and only changes when
// that credential cannot serve another attempt (its day counter is spent, or
// another stream holds its account lock).
//
// Persisted in `data/key-stickiness.json`:
//
//   {"<stream_id>": {"key_id": "<sha256[:12]>",
//                    "pinned_at": <epoch ms>,
//                    "switches": [{"at":…, "from":…, "to":…,
//                                  "reason": "exhausted"|"locked"|"retired"}]}}
//
// The file is read fresh on every operation (like the attempt counters), so two
// streams in one process, or two processes sharing a data dir, agree on the
// pins. It is written atomically at mode 600 and a corrupt file is treated as
// empty and logged once -- a damaged state file must never stop the daemon.
//
// The pool guard is separate state, `pool-attempts.json`: a hard ceiling on
// connect attempts per rolling hour across every key, because three allowances
// must not triple the request rate. When every key is parked at once -- the
// signature of an IP-level block -- the whole pool cools down for 30 minutes.

const fs = require('node:fs');
const path = require('node:path');
const log = require('./redact');

const DAY_MS = 24 * 60 * 60 * 1000;
const HOUR_MS = 60 * 60 * 1000;
const MINUTE_MS = 60 * 1000;

// How long a stream stays on its pinned key without re-ranking the pool.
const PIN_TTL_MS = DAY_MS;
// Abuse guard 1: churn is what looks automated. Three moves a day, no more.
const MAX_SWITCHES_PER_DAY = 3;
// Abuse guard 2: two switches inside five minutes is a burst, not a repair.
// Exhaustion overrides this, otherwise a stream dies on a spent key.
const SWITCH_COOLDOWN_MS = 5 * MINUTE_MS;
// Abuse guard 3: the whole pool, not one key.
const POOL_CEILING = 60;
const POOL_WINDOW_MS = HOUR_MS;
// Abuse guard 4: all keys parked at once is an IP-level block; stop poking it.
const POOL_COOLDOWN_MS = 30 * MINUTE_MS;
// Abuse guard 5: a key that spends more than this in a day is flagged, not
// blocked -- a spike is either a bug or abuse and the operator should see it.
const ANOMALY_ATTEMPTS = 200;

const EMPTY = () => ({ streams: {} });

function readJson(filePath, label, state) {
  if (!filePath) return null;
  try {
    const raw = fs.readFileSync(filePath, 'utf8');
    const parsed = JSON.parse(raw);
    if (!parsed || typeof parsed !== 'object' || Array.isArray(parsed)) {
      throw new Error('not a JSON object');
    }
    return parsed;
  } catch (err) {
    if (err && err.code === 'ENOENT') return null; // first run
    if (!state.warned) {
      state.warned = true;
      log.warn(`[Ingest] ${label} at ${log.redactString(filePath)} is unreadable (${err.message}); treating it as empty.`);
    }
    return null;
  }
}

function writeJson(filePath, value) {
  if (!filePath) return;
  try {
    fs.mkdirSync(path.dirname(filePath), { recursive: true });
    const tmp = `${filePath}.tmp`;
    fs.writeFileSync(tmp, JSON.stringify(value), { encoding: 'utf8', mode: 0o600 });
    fs.renameSync(tmp, filePath); // atomic: a crash never leaves half a file
  } catch (err) {
    log.warn(`[Ingest] Could not persist ${log.redactString(filePath)}: ${err.message}`);
  }
}

function switchesOf(entry) {
  return entry && Array.isArray(entry.switches) ? entry.switches : [];
}

// -----------------------------------------------------------------------------
// Per-stream pins.
// -----------------------------------------------------------------------------
class KeyStickiness {
  constructor({ filePath = null, now } = {}) {
    this.filePath = filePath || null;
    this._now = typeof now === 'function' ? now : Date.now;
    this._warned = false;
    this._memory = EMPTY();
  }

  clock() {
    return this._now();
  }

  // Read fresh every time: another stream (or process) may have written since.
  _load() {
    if (!this.filePath) return this._memory;
    const parsed = readJson(this.filePath, 'key-stickiness.json', this);
    if (!parsed) {
      // Keep whatever this instance already knows if the file vanished mid-run;
      // a corrupt file still means "start empty", as documented.
      return this._memory;
    }
    const streams = parsed.streams && typeof parsed.streams === 'object' ? parsed.streams : parsed;
    const cleaned = { streams: {} };
    for (const [id, entry] of Object.entries(streams)) {
      if (!entry || typeof entry !== 'object') continue;
      if (typeof entry.key_id !== 'string' || !entry.key_id) continue;
      cleaned.streams[id] = {
        key_id: entry.key_id,
        pinned_at: Number.isFinite(entry.pinned_at) ? entry.pinned_at : 0,
        switches: switchesOf(entry)
          .filter((s) => s && Number.isFinite(s.at) && typeof s.to === 'string')
          .map((s) => ({
            at: s.at,
            from: typeof s.from === 'string' ? s.from : null,
            to: s.to,
            reason: typeof s.reason === 'string' ? s.reason : 'exhausted',
          })),
      };
    }
    this._memory = cleaned;
    return cleaned;
  }

  _save(state) {
    this._memory = state;
    // Flat map, exactly the documented shape: {"<stream>": {...}}.
    writeJson(this.filePath, state.streams);
  }

  get(streamId) {
    const state = this._load();
    return state.streams[streamId] || null;
  }

  // First attempt for a stream: pin whatever capacity-balanced selection chose.
  pin(streamId, keyId) {
    if (!streamId || !keyId) return null;
    const state = this._load();
    state.streams[streamId] = {
      key_id: keyId,
      pinned_at: this._now(),
      switches: switchesOf(state.streams[streamId]),
    };
    this._save(state);
    return state.streams[streamId];
  }

  // A real rotation: new pin, `pinned_at` reset so the new key is sticky for
  // its own 24 h. `retired` records why a vanished key was replaced but does
  // not consume the churn budget -- the pool changed, the stream did not churn.
  rotate(streamId, { from = null, to, reason = 'exhausted' } = {}) {
    if (!streamId || !to) return null;
    const state = this._load();
    const at = this._now();
    const entry = state.streams[streamId] || { key_id: from, pinned_at: at, switches: [] };
    entry.switches = switchesOf(entry).concat({ at, from: from || entry.key_id || null, to, reason });
    entry.key_id = to;
    entry.pinned_at = at;
    state.streams[streamId] = entry;
    this._save(state);
    return entry;
  }

  switchesToday(streamId, at = this._now()) {
    const entry = this.get(streamId);
    const cutoff = at - DAY_MS;
    return switchesOf(entry).filter((s) => s.at > cutoff && s.reason !== 'retired').length;
  }

  lastSwitchAt(streamId) {
    const entry = this.get(streamId);
    const list = switchesOf(entry);
    if (!list.length) return null;
    return list.reduce((max, s) => (s.at > max ? s.at : max), -Infinity);
  }
}

// -----------------------------------------------------------------------------
// Pool-wide attempt ceiling and cool-down.
// -----------------------------------------------------------------------------
class PoolGuard {
  constructor({ filePath = null, ceiling = POOL_CEILING, now } = {}) {
    this.filePath = filePath || null;
    this.ceiling = Number.isFinite(ceiling) && ceiling > 0 ? Math.trunc(ceiling) : POOL_CEILING;
    this._now = typeof now === 'function' ? now : Date.now;
    this._warned = false;
    this._memory = { attempts: [], cooled_until: 0 };
  }

  _load() {
    if (!this.filePath) return this._memory;
    const parsed = readJson(this.filePath, 'pool-attempts.json', this);
    if (!parsed) return this._memory;
    const attempts = Array.isArray(parsed.attempts)
      ? parsed.attempts.filter((at) => Number.isFinite(at))
      : [];
    const cooledUntil = Number.isFinite(parsed.cooled_until) ? parsed.cooled_until : 0;
    this._memory = { attempts, cooled_until: cooledUntil };
    return this._memory;
  }

  _save(state) {
    this._memory = state;
    writeJson(this.filePath, { attempts: state.attempts, cooled_until: state.cooled_until });
  }

  _prune(state, at) {
    const cutoff = at - POOL_WINDOW_MS;
    state.attempts = state.attempts.filter((ts) => ts > cutoff);
    if (state.cooled_until && state.cooled_until <= at) state.cooled_until = 0;
    return state;
  }

  attemptsLastHour(at = this._now()) {
    return this._prune(this._load(), at).attempts.length;
  }

  cooledDownRemaining(at = this._now()) {
    const state = this._load();
    return state.cooled_until && state.cooled_until > at ? state.cooled_until - at : 0;
  }

  // Reserve one connect attempt from the pool's hour. Refused attempts cost no
  // per-key budget (the caller refunds the charge it already made).
  tryConsume(at = this._now()) {
    const state = this._prune(this._load(), at);
    const cooled = state.cooled_until > at ? state.cooled_until - at : 0;
    if (cooled > 0) {
      return {
        allowed: false,
        attempts_hour: state.attempts.length,
        ceiling: this.ceiling,
        retryAfterMs: cooled,
        reason: 'pool_cooled_down',
      };
    }
    if (state.attempts.length >= this.ceiling) {
      const oldest = state.attempts[0] || at;
      const retryAfterMs = Math.max(oldest + POOL_WINDOW_MS - at, 1_000);
      return {
        allowed: false,
        attempts_hour: state.attempts.length,
        ceiling: this.ceiling,
        retryAfterMs,
        reason: 'pool_attempt_ceiling',
      };
    }
    state.attempts.push(at);
    this._save(state);
    return {
      allowed: true,
      attempts_hour: state.attempts.length,
      ceiling: this.ceiling,
      retryAfterMs: 0,
      reason: null,
    };
  }

  coolDown(at = this._now(), ms = POOL_COOLDOWN_MS) {
    const state = this._prune(this._load(), at);
    const until = at + ms;
    if (until > state.cooled_until) state.cooled_until = until;
    this._save(state);
    return state.cooled_until;
  }

  status(at = this._now()) {
    const state = this._prune(this._load(), at);
    const cooled = state.cooled_until > at ? state.cooled_until - at : 0;
    return {
      attempts_hour: state.attempts.length,
      ceiling: this.ceiling,
      cooled_down: cooled > 0,
      cooled_until: cooled > 0 ? state.cooled_until : null,
      cooled_down_remaining_ms: cooled,
    };
  }
}

module.exports = {
  KeyStickiness,
  PoolGuard,
  PIN_TTL_MS,
  MAX_SWITCHES_PER_DAY,
  SWITCH_COOLDOWN_MS,
  POOL_CEILING,
  POOL_WINDOW_MS,
  POOL_COOLDOWN_MS,
  ANOMALY_ATTEMPTS,
  DAY_MS,
  HOUR_MS,
  MINUTE_MS,
};
