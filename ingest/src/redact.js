'use strict';

// -----------------------------------------------------------------------------
// Redaction, and the only logger.
// -----------------------------------------------------------------------------
// The ingest handshake carries the shared secret as an `Authorization: Bearer`
// header (see src/index.js); it used to travel as `?token=<hex>` in the backend
// URL. Anything derived from that URL is still a place a token-shaped value can
// escape: a log line, an Error message, a WebSocket close reason, a dedupe key.
//
// Rule enforced here: the token value is never written to a log, at any
// verbosity, not even a prefix or a suffix. The parameter is removed rather
// than masked, so a half-print cannot leak by accident.
//
// Every log call in ingest/src goes through `log.info/warn/error/debug` below.
// Nothing else may touch `console` (asserted by test/redaction.test.js), so a
// future log line cannot bypass redaction by accident.
// -----------------------------------------------------------------------------

const SENSITIVE_KEYS = [
  'token',
  'access_token',
  'refresh_token',
  'api_key',
  'apikey',
  'client_secret',
  'secret',
  'password',
  'signature',
  'sig',
];

const KEY_ALTERNATION =
  '(?:token|api_?key|client_secret|secret|password|signature|sig)';

// A key is a core sensitive word plus any `_`/`-` separated qualifiers around
// it, so `token`, `ingest_token`, `TIKBOX_INGEST_TOKEN`, `refresh_token`,
// `api_key` and `x-api-key` all match while `assigned` does not.
const SENSITIVE_KEY =
  `(?:[A-Za-z0-9]+[_-])*${KEY_ALTERNATION}(?:[_-][A-Za-z0-9]+)*`;

// ?token=... or &token=... inside a URL - value runs to the next separator.
const QUERY_SECRET = new RegExp(`([?&])(${SENSITIVE_KEY})=[^&#\\s'"]*`, 'gi');

// token=abc / "token": "abc" / api_key: abc, outside a URL (errors, JSON dumps).
const PAIR_SECRET = new RegExp(
  `["']?${SENSITIVE_KEY}["']?\\s*[:=]\\s*(?:"[^"]*"|'[^']*'|[^\\s,;&}'"]+)`,
  'gi'
);

// Authorization: Bearer <credential>
const BEARER = /\b(bearer)\s+[A-Za-z0-9._~+/=-]+/gi;

function redactString(value) {
  let out = String(value);

  let removedParam = false;
  out = out.replace(QUERY_SECRET, () => {
    removedParam = true;
    return '';
  });
  if (removedParam) {
    // Removing the only parameter can leave "?": tidy it up.
    out = out.replace(/\?&/g, '?').replace(/[?&](?=[#\s"']|$)/, '');
  }

  out = out.replace(PAIR_SECRET, (match) => {
    const key = match.split(/[:=]/)[0].replace(/"/g, '');
    return `${key}=<redacted>`;
  });

  out = out.replace(BEARER, (match, word) => `${word} <redacted>`);

  return out;
}

function redactUrl(value) {
  const raw = String(value);
  try {
    const url = new URL(raw);
    let changed = false;
    for (const key of SENSITIVE_KEYS) {
      if (url.searchParams.has(key)) {
        url.searchParams.delete(key);
        changed = true;
      }
    }
    return changed ? url.toString() : raw;
  } catch {
    // Not a parseable URL (relative path, half a message): regex fallback.
    return redactString(raw);
  }
}

function formatValue(value) {
  if (value instanceof Error) {
    const detail = value.stack || `${value.name}: ${value.message}`;
    return redactString(detail);
  }
  if (typeof value === 'string') {
    return redactString(value);
  }
  if (value && typeof value === 'object') {
    const seen = new WeakSet();
    try {
      const json = JSON.stringify(value, (key, val) => {
        if (key && SENSITIVE_KEYS.includes(key.toLowerCase())) {
          return '<redacted>';
        }
        if (val && typeof val === 'object') {
          if (seen.has(val)) return '[circular]';
          seen.add(val);
        }
        return val;
      });
      return redactString(json === undefined ? String(value) : json);
    } catch {
      return redactString(String(value));
    }
  }
  return redactString(String(value));
}

function emit(level, args) {
  const line = args.map(formatValue).join(' ');
  // The single console call in this package, by design.
  console[level](redactString(line));
}

module.exports = {
  redactString,
  redactUrl,
  formatValue,
  info: (...args) => emit('info', args),
  log: (...args) => emit('log', args),
  warn: (...args) => emit('warn', args),
  error: (...args) => emit('error', args),
  debug: (...args) => emit('debug', args),
};
