'use strict';

// -----------------------------------------------------------------------------
// The Euler key pool.
// -----------------------------------------------------------------------------
// One Euler key is one allowance: 1,500 sign requests/day, 25 concurrent
// sockets, 100 distinct rooms. Stacked keys are only worth staging if the daemon
// actually rotates onto the next one when the current key is in a wait or its
// counters are spent, so the pool is read once here and every consumer (the
// daemon, the reconciler, the connector's rotation) speaks the same order.
//
// Sources:
//   * EULER_API_KEYS -- comma-separated, the staged pool;
//   * EULER_API_KEY  -- the original single key, treated as an additional
//     member and prepended, because that is the one every existing deployment
//     has configured.
//
// The value never leaves this module through a log or a status frame: callers
// get `maskKey()` (a display id) or `keyFingerprint()` (the digest the budget
// path already uses), never `keys` in a log line.

const crypto = require('node:crypto');

function cleanList(values) {
  const seen = new Set();
  const keys = [];
  for (const value of values) {
    const key = typeof value === 'string' ? value.trim() : '';
    if (!key || seen.has(key)) continue;
    seen.add(key);
    keys.push(key);
  }
  return keys;
}

// `EULER_API_KEY` first, then the comma list, deduplicated. Order matters: it is
// the rotation order a stream walks, so the original key stays first for an
// unchanged single-key deployment.
function parseKeyPool(env = process.env) {
  const list = typeof env.EULER_API_KEYS === 'string' ? env.EULER_API_KEYS.split(',') : [];
  return cleanList([env.EULER_API_KEY, ...list]);
}

// Explicit options win over the environment: a per-stream key file is a pool of
// one (`[key]`), and a caller-supplied array is used as given.
function resolveKeyPool(options = {}, env = process.env) {
  if (Array.isArray(options.eulerApiKeys)) return cleanList(options.eulerApiKeys);
  if (typeof options.eulerApiKeys === 'string') return cleanList(options.eulerApiKeys.split(','));
  if (options.eulerApiKey !== undefined) return cleanList([options.eulerApiKey]);
  return parseKeyPool(env);
}

// The digest the budget path uses: distinct per key, stable across restarts.
function keyFingerprint(key) {
  const value = typeof key === 'string' ? key.trim() : '';
  if (!value) return 'keyless';
  return crypto.createHash('sha256').update(value).digest('hex').slice(0, 12);
}

// A display id that is recognisable to the operator and useless to a reader of
// the log: first four + last four, or a digest prefix when the key is too short
// for that to hide anything.
function maskKey(key) {
  const value = typeof key === 'string' ? key.trim() : '';
  if (!value) return 'keyless';
  if (value.length < 12) return `sha256:${keyFingerprint(value)}`;
  return `${value.slice(0, 4)}…${value.slice(-4)}`;
}

module.exports = {
  parseKeyPool,
  resolveKeyPool,
  keyFingerprint,
  maskKey,
};
