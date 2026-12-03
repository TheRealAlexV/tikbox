'use strict';

// Local daily attempt budget for outbound TikTok connect attempts.
//
// Euler Stream's free Community tier allows 1,500 sign requests per day. A
// daemon that retries a dead room on a fixed interval burns that in hours and
// then loses the ability to sign a *live* room too, which is the real outage.
// So the daemon counts its own attempts and refuses to make more than `cap` of
// them in any rolling 24h window. The count is persisted so a restart does not
// hand back a fresh budget.
//
// The window is a list of attempt timestamps rather than a fixed bucket: a
// fixed bucket would let a restart at 23:59 reset a fully spent budget at 00:00
// and then spend it twice in five minutes. At ~1200 entries the file is tiny.

const fs = require('node:fs');
const path = require('node:path');
const { redactString } = require('./redact');

const WINDOW_MS = 24 * 60 * 60 * 1000;
const DEFAULT_CAP = 1200; // 300 under the vendor's 1500 for retries and other tooling

class AttemptBudget {
  constructor(options = {}) {
    // No filePath means "in memory only" (tests); the daemon always passes one.
    this.filePath = options.filePath || null;
    const cap = Number(options.cap);
    this.cap = Number.isFinite(cap) && cap > 0 ? Math.floor(cap) : DEFAULT_CAP;
    this.windowMs = options.windowMs || WINDOW_MS;
    this.now = options.now || (() => Date.now());
    this.attempts = [];
    this.loadError = null;
    this.saveError = null;
    this._load();
  }

  _prune(at) {
    const cutoff = at - this.windowMs;
    this.attempts = this.attempts.filter((ts) => ts > cutoff);
  }

  _load() {
    if (this.filePath) {
      try {
        const raw = JSON.parse(fs.readFileSync(this.filePath, 'utf8'));
        if (Array.isArray(raw.attempts)) {
          this.attempts = raw.attempts.filter((ts) => Number.isFinite(ts));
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
      fs.writeFileSync(tmp, JSON.stringify({ attempts: this.attempts }), 'utf8');
      fs.renameSync(tmp, this.filePath); // atomic: a crash never leaves half a file
    } catch (err) {
      this.saveError = redactString(err.message);
    }
  }

  // Records one outbound attempt if the budget allows it.
  // Returns { allowed, used, remaining, cap, retryAfterMs, reason }.
  tryConsume() {
    this._load();
    const at = this.now();
    this._prune(at);
    if (this.attempts.length >= this.cap) {
      const retryAfterMs = this.attempts[0] + this.windowMs - at;
      return {
        allowed: false,
        used: this.attempts.length,
        remaining: 0,
        cap: this.cap,
        windowMs: this.windowMs,
        retryAfterMs: Math.max(0, retryAfterMs),
        reason: 'daily-attempt-budget-exhausted',
      };
    }
    this.attempts.push(at);
    this._save();
    return {
      allowed: true,
      used: this.attempts.length,
      remaining: this.cap - this.attempts.length,
      cap: this.cap,
      windowMs: this.windowMs,
      reason: null,
    };
  }

  status() {
    this._load();
    this._prune(this.now());
    return {
      used: this.attempts.length,
      remaining: Math.max(0, this.cap - this.attempts.length),
      cap: this.cap,
      windowMs: this.windowMs,
      filePath: this.filePath,
      loadError: this.loadError,
      saveError: this.saveError,
    };
  }
}

module.exports = { AttemptBudget, DEFAULT_CAP, WINDOW_MS };
