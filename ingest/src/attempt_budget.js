'use strict';

// Local signing budget for outbound TikTok connect attempts.
//
// The limit the daemon actually hits is Euler Stream's *sign server*, not
// TikTok: anonymous accounts get 5 sign requests/minute, 30/hour and 100/day,
// keyed on IP, and a rejected attempt still spends the budget. A restart resets
// nothing server-side, so these counters are persisted and re-read on every
// attempt; a second process (or a second connector sharing one key) sees the
// same file and the same spent budget.
//
// Three rolling windows are enforced locally -- 3/minute, 30/hour, 100/day --
// all stricter than the server's own numbers, because local knowledge is always
// slightly stale and over-spending costs every room at once. The day window is
// a rolling 24h rather than a calendar boundary: it can only ever be more
// conservative than a midnight reset.
//
// `next_allowed_at` records a wait the server itself asked for (a 429's
// `retryAfter`/`resetTime`) or the failure ladder's step. It is persisted so a
// restart cannot ignore a wait that is still running, and it is honoured before
// any window count is even considered. It is stored **per stream** inside the
// account-scoped file: the counters are shared by the credential, but the wait
// is not, because one offline room must never refuse another room's first try.
// A pre-migration top-level value is ignored (see _load).
//
// The window is a list of attempt timestamps rather than fixed buckets: buckets
// would let a restart at 23:59 reset a spent budget at 00:00 and then spend it
// twice in five minutes. At ~1500 entries the file is tiny.

const crypto = require('node:crypto');
const fs = require('node:fs');
const path = require('node:path');
const { redactString, warn } = require('./redact');

const WINDOW_MS = 24 * 60 * 60 * 1000;
const MINUTE_MS = 60 * 1000;
const HOUR_MS = 60 * 60 * 1000;

// Measured against the anonymous Euler sign server on 2026-12-09.
const DEFAULT_MINUTE_CAP = 3;
const DEFAULT_HOUR_CAP = 30;
const DEFAULT_CAP = 100;

// Euler's Community plan, which is what an API key buys: 1,500 sign requests a
// day, 100 distinct LIVE rooms a day and 25 concurrent sockets. These are the
// sign-request windows; the local caps stay under the allowance because local
// knowledge is stale. Chosen from the plan, never from a key's prefix: the
// caller passes `keyed` because it holds a key, and no plan tier is hardcoded.
const KEYED_MINUTE_CAP = 5;
const KEYED_HOUR_CAP = 60;
const KEYED_CAP = 1500;

// A 429's floor is enforced by the retry policy, not here; this module only
// records the wait it is handed.
const RATE_LIMITS_URL = 'https://tiktok.eulerstream.com/webcast/rate_limits';
const RATE_LIMITS_TIMEOUT_MS = 5_000;

// One account, one live connection. Keyed by the credential's budget file, the
// only thing the connectors actually share; a null path means an isolated
// in-memory budget (tests) that never claims an account.
const ACCOUNT_OWNERS = new Map();

function positiveCap(value, fallback) {
  if (value === Infinity) return Infinity;
  const n = Number(value);
  return Number.isFinite(n) && n > 0 ? Math.floor(n) : fallback;
}

// The caps that apply when the caller has no override. A keyed credential gets
// the Community numbers, an anonymous one the IP-scoped ones. Env wins over
// both, so an operator can tune without a code change.
function resolveCaps({ keyed = false, env = process.env } = {}) {
  const defaults = keyed
    ? { minute: KEYED_MINUTE_CAP, hour: KEYED_HOUR_CAP, day: KEYED_CAP }
    : { minute: DEFAULT_MINUTE_CAP, hour: DEFAULT_HOUR_CAP, day: DEFAULT_CAP };
  return {
    minute: positiveCap(env && env.TIKBOX_ATTEMPT_MINUTE_CAP, defaults.minute),
    hour: positiveCap(env && env.TIKBOX_ATTEMPT_HOUR_CAP, defaults.hour),
    day: positiveCap(env && env.TIKBOX_ATTEMPT_CAP, defaults.day),
  };
}

// The endpoint's payload shape is not documented in one place, so accept the
// shapes seen in the wild rather than guessing at one. Returns null when
// nothing recognisable is there, which the caller treats as "unreachable".
function parseRateLimits(body, at) {
  if (!body || typeof body !== 'object') return null;
  const root = body.rate_limits || body.limits || body;
  const out = {};
  for (const window of ['minute', 'hour', 'day']) {
    const entry = root[window];
    if (!entry || typeof entry !== 'object') continue;
    const remaining = Number(entry.remaining);
    if (!Number.isFinite(remaining)) continue;
    const reset = entry.reset_at ?? entry.resetAt ?? entry.reset
      ?? entry.reset_time ?? entry.resetTime;
    let resetAt = Number(reset);
    if (!Number.isFinite(resetAt)) resetAt = at + (window === 'minute' ? MINUTE_MS : window === 'hour' ? HOUR_MS : WINDOW_MS);
    // Unix seconds vs milliseconds: a seconds value is ~1e9, a ms value ~1e12.
    if (resetAt > 0 && resetAt < 1e11) resetAt *= 1000;
    out[window] = { remaining: Math.max(0, Math.floor(remaining)), resetAt };
  }
  return Object.keys(out).length ? out : null;
}

class AttemptBudget {
  constructor(options = {}) {
    // No filePath means "in memory only" (tests); the daemon always passes one.
    this.filePath = options.filePath || null;
    // Which stream this instance speaks for. The counters are per credential
    // (that is what the sign server limits); the *wait* is per stream, because
    // an offline room must not starve a different room on the same key.
    this.streamId = options.streamId == null ? '' : String(options.streamId);
    // The credential itself, not just its shape: the startup seed has to send
    // it, or the vendor answers with the anonymous windows (see _seedHeaders).
    this.apiKey = typeof options.apiKey === 'string' ? options.apiKey.trim() : '';
    const caps = resolveCaps({ keyed: Boolean(options.keyed), env: options.env });
    this.cap = positiveCap(options.dayCap ?? options.cap, caps.day);
    this.minuteCap = positiveCap(options.minuteCap, caps.minute);
    this.hourCap = positiveCap(options.hourCap, caps.hour);
    this.windowMs = options.windowMs || WINDOW_MS;
    this.now = options.now || (() => Date.now());
    this.attempts = [];
    // 0 means "no wait"; null is never stored, so a numeric compare is safe.
    this.nextAllowedAt = 0;
    // Attempts that turned out to be free (the room was offline) are returned
    // to the budget: `refunds` is the trailing-window ledger status reports as
    // `refunded_today`, and `_refundedIds` makes a second refund a no-op.
    this.refunds = [];
    this._refundedIds = new Set();
    // Server-reported remaining budget per window, decremented locally as we
    // spend it. Seeded at startup so a deleted local file cannot look fresh.
    this.serverBudget = null;
    this.loadError = null;
    this.saveError = null;
    this.seedError = null;
    this._load();
  }

  _prune(at) {
    const cutoff = at - this.windowMs;
    this.attempts = this.attempts.filter((entry) => entry.at > cutoff);
    this.refunds = this.refunds.filter((ts) => ts > cutoff);
  }

  _countSince(at, windowMs) {
    const cutoff = at - windowMs;
    let n = 0;
    for (let i = this.attempts.length - 1; i >= 0; i -= 1) {
      if (this.attempts[i].at > cutoff) n += 1;
      else break; // attempts are appended in order
    }
    return n;
  }

  _oldestSince(at, windowMs) {
    const cutoff = at - windowMs;
    for (const entry of this.attempts) if (entry.at > cutoff) return entry.at;
    return null;
  }

  _waitKey() {
    // The unnamed key covers an in-memory/test budget and the single legacy
    // stream; the reconciler always names its streams.
    return this.streamId || 'default';
  }

  // The other streams' waits already on disk. _save must carry them forward:
  // every stream owns a writer for one shared file, and a blind overwrite would
  // erase a wait another room is still serving.
  _readWaitMap() {
    if (!this.filePath) return {};
    try {
      const raw = JSON.parse(fs.readFileSync(this.filePath, 'utf8'));
      const stored = raw && raw.next_allowed_at_by_stream;
      if (!stored || typeof stored !== 'object') return {};
      const out = {};
      for (const [key, value] of Object.entries(stored)) {
        const ts = Number(value);
        if (Number.isFinite(ts) && ts > 0) out[key] = ts;
      }
      return out;
    } catch (err) {
      return {};
    }
  }

  _load() {
    if (this.filePath) {
      try {
        const raw = JSON.parse(fs.readFileSync(this.filePath, 'utf8'));
        if (Array.isArray(raw.attempts)) {
          // Legacy files stored bare timestamps; a charge id arrived with the
          // refund ledger, so an old entry simply has none.
          this.attempts = raw.attempts
            .map((entry) => {
              if (typeof entry === 'number') return { at: entry, id: null };
              if (!entry || typeof entry !== 'object') return null;
              const at = Number(entry.at);
              if (!Number.isFinite(at)) return null;
              return { at, id: typeof entry.id === 'string' ? entry.id : null };
            })
            .filter(Boolean)
            .sort((a, b) => a.at - b.at);
        }
        if (Array.isArray(raw.refunds)) {
          this.refunds = raw.refunds.map(Number).filter((ts) => Number.isFinite(ts));
        }
        // The wait is stored per stream inside the account file. The legacy
        // top-level `next_allowed_at` is deliberately ignored: the file is
        // account-scoped, so a pre-migration value cannot be attributed to the
        // stream that wrote it, and honouring it for every reader is exactly
        // the bug that let one offline room refuse all the others.
        const waits = raw.next_allowed_at_by_stream;
        const next = waits && typeof waits === 'object' ? Number(waits[this._waitKey()]) : 0;
        this.nextAllowedAt = Number.isFinite(next) && next > 0 ? next : 0;
        if (raw.server_budget && typeof raw.server_budget === 'object') {
          this.serverBudget = {};
          for (const window of ['minute', 'hour', 'day']) {
            const entry = raw.server_budget[window];
            if (!entry || typeof entry !== 'object') continue;
            const remaining = Number(entry.remaining);
            const resetAt = Number(entry.resetAt);
            if (!Number.isFinite(remaining) || !Number.isFinite(resetAt)) continue;
            this.serverBudget[window] = { remaining, resetAt };
          }
          if (!Object.keys(this.serverBudget).length) this.serverBudget = null;
        }
      } catch (err) {
        // ENOENT is the normal first run. Anything else (corrupt file, bad
        // permissions) is surfaced in status() instead of crashing the daemon.
        if (err.code !== 'ENOENT') this.loadError = redactString(err.message);
      }
    }
    this._prune(this.now());
  }

  _save() {
    if (!this.filePath) return;
    try {
      fs.mkdirSync(path.dirname(this.filePath), { recursive: true });
      const tmp = `${this.filePath}.tmp`;
      const waits = this._readWaitMap();
      const key = this._waitKey();
      const at = this.now();
      if (this.nextAllowedAt > at) waits[key] = this.nextAllowedAt;
      else delete waits[key];
      for (const [name, ts] of Object.entries(waits)) {
        if (!(ts > at)) delete waits[name]; // a finished wait is not a block
      }
      fs.writeFileSync(
        tmp,
        JSON.stringify({
          attempts: this.attempts,
          refunds: this.refunds,
          next_allowed_at_by_stream: waits,
          server_budget: this.serverBudget || null,
        }),
        'utf8'
      );
      fs.renameSync(tmp, this.filePath); // atomic: a crash never leaves half a file
    } catch (err) {
      this.saveError = redactString(err.message);
    }
  }

  // The server's own counters, expired at their reset timestamps. Returns a
  // refusal when a window says nothing is left; mutates expired entries away.
  _serverGate(at) {
    if (!this.serverBudget) return null;
    for (const window of ['minute', 'hour', 'day']) {
      const entry = this.serverBudget[window];
      if (!entry) continue;
      if (entry.resetAt <= at) {
        // The server window has rolled; local windows still govern.
        delete this.serverBudget[window];
        continue;
      }
      if (entry.remaining <= 0) {
        return {
          reason: `${window}-server-budget-exhausted`,
          retryAfterMs: entry.resetAt - at,
        };
      }
    }
    return null;
  }

  _spendServerBudget() {
    if (!this.serverBudget) return;
    for (const entry of Object.values(this.serverBudget)) {
      if (Number.isFinite(entry.remaining)) entry.remaining = Math.max(0, entry.remaining - 1);
    }
  }

  _refusal(at, reason, retryAfterMs) {
    return {
      allowed: false,
      used: this.attempts.length,
      remaining: Math.max(0, this.cap - this.attempts.length),
      cap: this.cap,
      windowMs: this.windowMs,
      retryAfterMs: Math.max(0, retryAfterMs),
      reason,
      next_allowed_at: this.nextAllowedAt || null,
    };
  }

  // Records one outbound attempt if every window allows it.
  // Returns { allowed, used, remaining, cap, retryAfterMs, reason }.
  tryConsume() {
    this._load();
    const at = this.now();

    const serverGate = this._serverGate(at);
    if (serverGate) return this._refusal(at, serverGate.reason, serverGate.retryAfterMs);

    if (this.nextAllowedAt && at < this.nextAllowedAt) {
      return this._refusal(at, 'next-attempt-not-allowed-yet', this.nextAllowedAt - at);
    }

    const minute = this._countSince(at, MINUTE_MS);
    if (minute >= this.minuteCap) {
      const oldest = this._oldestSince(at, MINUTE_MS);
      return this._refusal(at, 'minute-attempt-budget-exhausted', oldest + MINUTE_MS - at);
    }
    const hour = this._countSince(at, HOUR_MS);
    if (hour >= this.hourCap) {
      const oldest = this._oldestSince(at, HOUR_MS);
      return this._refusal(at, 'hour-attempt-budget-exhausted', oldest + HOUR_MS - at);
    }
    if (this.attempts.length >= this.cap) {
      return this._refusal(
        at,
        'daily-attempt-budget-exhausted',
        this.attempts[0].at + this.windowMs - at
      );
    }

    // The id is what makes a refund exactly-once: a refund removes this entry,
    // so a second call for the same id finds nothing to give back.
    const attemptId = `${at.toString(36)}-${crypto.randomUUID().slice(0, 8)}`;
    this.attempts.push({ at, id: attemptId });
    this._spendServerBudget();
    this._save();
    return {
      allowed: true,
      attempt_id: attemptId,
      used: this.attempts.length,
      remaining: this.cap - this.attempts.length,
      cap: this.cap,
      windowMs: this.windowMs,
      retryAfterMs: null,
      reason: null,
      next_allowed_at: this.nextAllowedAt || null,
    };
  }

  // Gives back one charged attempt that cost the vendor nothing (the room was
  // offline, and the offline check runs before the signed fetch). The gate
  // still charged first, so a burst cannot slip past it; the refund only
  // settles what the attempt actually cost. Returns true when it applied.
  refund(attemptId) {
    if (!attemptId) return false;
    this._load();
    if (this._refundedIds.has(attemptId)) return false;
    const index = this.attempts.findIndex((entry) => entry.id === attemptId);
    if (index < 0) return false; // unknown, already refunded, or rolled out
    const [entry] = this.attempts.splice(index, 1);
    this.refunds.push(entry.at);
    this._refundedIds.add(attemptId);
    this._prune(this.now());
    // The vendor request was never made, so the server window it would have
    // spent is still there.
    if (this.serverBudget) {
      for (const item of Object.values(this.serverBudget)) {
        if (Number.isFinite(item.remaining)) item.remaining += 1;
      }
    }
    this._save();
    return true;
  }

  // Records a wait the server asked for (or a ladder step). Never moves a
  // deadline earlier than one already in force.
  deferFor(delayMs) {
    this._load();
    const ms = Number(delayMs);
    if (!Number.isFinite(ms) || ms <= 0) return this.nextAllowedAt || null;
    const target = this.now() + ms;
    if (target > this.nextAllowedAt) {
      this.nextAllowedAt = target;
      this._save();
    }
    return this.nextAllowedAt;
  }

  retryAfterMs() {
    this._load();
    return this.nextAllowedAt ? Math.max(0, this.nextAllowedAt - this.now()) : 0;
  }

  // --- One account, one connection -----------------------------------------
  // Two stream rows on the same credential must not open two sockets against a
  // budget that is shared (and, for an anonymous key, an IP that is shared).
  acquireAccount(streamId) {
    if (!this.filePath) return true; // isolated in-memory budget
    const owner = ACCOUNT_OWNERS.get(this.filePath);
    if (owner === undefined || owner === streamId) {
      ACCOUNT_OWNERS.set(this.filePath, streamId);
      return true;
    }
    return false;
  }

  accountOwner() {
    return this.filePath ? ACCOUNT_OWNERS.get(this.filePath) || null : null;
  }

  releaseAccount(streamId) {
    if (!this.filePath) return;
    if (ACCOUNT_OWNERS.get(this.filePath) === streamId) ACCOUNT_OWNERS.delete(this.filePath);
  }

  // --- Startup seed ---------------------------------------------------------
  // Ask the sign server what it thinks is left. A stale/missing local file must
  // never grant a fresh allowance, so the server's numbers are authoritative at
  // startup. Unreachable means "start blind": exactly one attempt is allowed,
  // and the next 429's retryAfter is what teaches the real wait.
  // The vendor decides which windows to report from who is asking. A keyless
  // call answers with the anonymous ~93/day numbers, so a keyed credential MUST
  // authenticate; `?apiKey=` is honoured too, but a header keeps the key out of
  // proxy and access logs.
  _seedHeaders() {
    const headers = { accept: 'application/json' };
    if (this.apiKey) headers['x-api-key'] = this.apiKey;
    return headers;
  }

  async seedFromRateLimits(fetchImpl = globalThis.fetch) {
    const url = process.env.TIKBOX_RATE_LIMITS_URL || RATE_LIMITS_URL;
    try {
      if (typeof fetchImpl !== 'function') throw new Error('fetch unavailable');
      const controller = new AbortController();
      const timer = setTimeout(() => controller.abort(), RATE_LIMITS_TIMEOUT_MS);
      let response;
      try {
        response = await fetchImpl(url, {
          headers: this._seedHeaders(),
          signal: controller.signal,
        });
      } finally {
        clearTimeout(timer);
      }
      if (!response || !response.ok) {
        throw new Error(`rate_limits returned HTTP ${response ? response.status : 'unknown'}`);
      }
      const parsed = parseRateLimits(await response.json(), this.now());
      if (!parsed) throw new Error('unrecognised rate_limits payload');
      this._load();
      this.serverBudget = parsed;
      this._save();
      return { ok: true, serverBudget: parsed };
    } catch (err) {
      this.seedError = redactString((err && err.message) || String(err));
      const at = this.now();
      this._load();
      // A keyed credential must never be re-seeded blind into the anonymous
      // windows: that silent fallback is the bug this fixes. Local (keyed) caps
      // govern instead, and the failure is surfaced.
      this.serverBudget = this.apiKey
        ? null
        : { minute: { remaining: 1, resetAt: at + MINUTE_MS } };
      this._save();
      if (this.apiKey) {
        warn(
          `[Ingest] rate_limits seed failed on a keyed credential (${this.seedError}); ` +
            'starting from the local keyed caps, not the anonymous windows.'
        );
      }
      return { ok: false, error: this.seedError };
    }
  }

  status() {
    this._load();
    const at = this.now();
    const minute = this._countSince(at, MINUTE_MS);
    const hour = this._countSince(at, HOUR_MS);
    return {
      used: this.attempts.length,
      remaining: Math.max(0, this.cap - this.attempts.length),
      cap: this.cap,
      windowMs: this.windowMs,
      filePath: this.filePath,
      loadError: this.loadError,
      saveError: this.saveError,
      minute_cap: this.minuteCap,
      hour_cap: this.hourCap,
      remaining_minute: Math.max(0, this.minuteCap - minute),
      remaining_hour: Math.max(0, this.hourCap - hour),
      remaining_day: Math.max(0, this.cap - this.attempts.length),
      // Free attempts given back in the same trailing window: an offline room
      // can be rechecked every few minutes without spending the day budget.
      refunded_today: this.refunds.length,
      next_allowed_at: this.nextAllowedAt || null,
      retry_after_ms: this.nextAllowedAt ? Math.max(0, this.nextAllowedAt - at) : 0,
      server_budget: this.serverBudget,
      seed_error: this.seedError,
    };
  }
}

module.exports = {
  AttemptBudget,
  parseRateLimits,
  resolveCaps,
  DEFAULT_CAP,
  DEFAULT_MINUTE_CAP,
  DEFAULT_HOUR_CAP,
  KEYED_CAP,
  KEYED_MINUTE_CAP,
  KEYED_HOUR_CAP,
  WINDOW_MS,
  MINUTE_MS,
  HOUR_MS,
  RATE_LIMITS_URL,
};
