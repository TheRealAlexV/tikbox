// Regression test: the ingest token must never reach a log line.
//
// The daemon used to authenticate to the backend with ?token=<secret> and log
// that URL verbatim on startup, leaving the token in journald. The handshake now
// sends an Authorization: Bearer header instead, but this test stays: it drives
// the two paths that print anything derived from the backend URL - a failed
// backend connection and a reconnect attempt after a failed TikTok connect - and
// asserts the secret appears nowhere in the captured output.
//
//   node ingest/test/redaction.test.js

'use strict';

const assert = require('node:assert');
const fs = require('node:fs');
const path = require('node:path');

const { AttemptBudget } = require(path.join(__dirname, '..', 'src', 'attempt_budget.js'));
// In memory and unlimited: retry logging is what this file tests, not the
// persisted signing budget.
const unlimitedBudget = () =>
  new AttemptBudget({ cap: Infinity, minuteCap: Infinity, hourCap: Infinity });

const SRC = path.join(__dirname, '..', 'src');
const log = require(path.join(SRC, 'redact.js'));
const { TikTokConnector } = require(path.join(SRC, 'connector.js'));

// A token shaped exactly like the real one (openssl rand -hex 32).
const TOKEN = 'a1b2c3d4e5f60718293a4b5c6d7e8f90a1b2c3d4e5f60718293a4b5c6d7e8f90';
const BASE_URL = 'ws://127.0.0.1:8980/ingest';
const AUTH_URL = `${BASE_URL}?token=${TOKEN}`;

const captured = [];
const LEVELS = ['log', 'info', 'warn', 'error', 'debug'];
const originals = {};
for (const level of LEVELS) {
  originals[level] = console[level];
  console[level] = (...args) => {
    captured.push(args.map((a) => (a instanceof Error ? a.stack : String(a))).join(' '));
  };
}
function restoreConsole() {
  for (const level of LEVELS) console[level] = originals[level];
}
function output() {
  return captured.join('\n');
}

const sleep = (ms) => new Promise((resolve) => setTimeout(resolve, ms));

async function main() {
  const results = [];
  const check = (name, fn) => {
    try {
      fn();
      results.push(true);
      console.log(`ok   ${name}`);
    } catch (err) {
      results.push(false);
      process.stdout.write(`FAIL ${name}\n     ${err.message}\n`);
    }
  };

  // ---------------------------------------------------------------------
  // Unit level: the helper itself.
  // ---------------------------------------------------------------------
  check('redactUrl drops the token parameter and keeps the path', () => {
    const out = log.redactUrl(AUTH_URL);
    assert.strictEqual(out, BASE_URL);
    assert.ok(!out.includes(TOKEN));
  });

  check('redactUrl keeps other query parameters intact', () => {
    const out = log.redactUrl(`${BASE_URL}?room=42&token=${TOKEN}&x=1`);
    assert.ok(!out.includes(TOKEN));
    assert.ok(out.includes('room=42'));
    assert.ok(out.includes('x=1'));
  });

  check('redactString covers query, pair, JSON and Bearer shapes', () => {
    const cases = [
      `${AUTH_URL} refused`,
      `GET /ingest?token=${TOKEN}`,
      `token=${TOKEN}`,
      `"token": "${TOKEN}"`,
      `{"ingest_token":"${TOKEN}"}`,
      `api_key=${TOKEN}`,
      `Authorization: Bearer ${TOKEN}`,
    ];
    for (const text of cases) {
      const out = log.redactString(text);
      assert.ok(!out.includes(TOKEN), `leaked in: ${text} -> ${out}`);
    }
  });

  check('redaction is idempotent', () => {
    const once = log.redactString(`"token": "${TOKEN}"`);
    assert.strictEqual(log.redactString(once), once);
  });

  check('an Error whose message embeds the URL is redacted', () => {
    const err = new Error(`connect ECONNREFUSED ${AUTH_URL}`);
    assert.ok(!log.formatValue(err).includes(TOKEN));
  });

  // ---------------------------------------------------------------------
  // Failed backend connection (real socket, closed port).
  // ---------------------------------------------------------------------
  captured.length = 0;
  const wsConnector = new TikTokConnector({
    streamerHandle: 'someone',
    backendWsUrl: BASE_URL,
    ingestToken: TOKEN,
    reconnectIntervalMs: 60000,
    attemptBudget: unlimitedBudget(),
  });
  wsConnector.initWebSocket();
  await sleep(300);
  check('failed backend connection logs no token', () => {
    assert.ok(!output().includes(TOKEN), `leaked in:\n${output()}`);
  });
  check('failed backend connection still logs the redacted URL', () => {
    assert.ok(output().includes(BASE_URL), `expected ${BASE_URL} in:\n${output()}`);
    assert.ok(!/\?token=/.test(output()), `raw token parameter survived:\n${output()}`);
  });
  try {
    wsConnector.wsClient.terminate();
  } catch { /* already dead */ }

  // ---------------------------------------------------------------------
  // Failed TikTok connect + reconnect attempt (fake connection class).
  // ---------------------------------------------------------------------
  captured.length = 0;
  class FailingConnection {
    constructor() { this.listeners = {}; }
    connect() {
      // The nastiest case: an error message that embeds the authenticated URL.
      return Promise.reject(new Error(`handshake failed for ${AUTH_URL}`));
    }
    on() {}
    disconnect() {}
  }

  const tikTokConnector = new TikTokConnector({
    streamerHandle: 'someone',
    backendWsUrl: AUTH_URL,
    reconnectIntervalMs: 30,
    WebcastPushConnection: FailingConnection,
    attemptBudget: unlimitedBudget(),
  });
  tikTokConnector.initTikTokConnection();
  await sleep(400); // long enough for at least one scheduled reconnect
  check('failed TikTok connect and reconnect log no token', () => {
    const out = output();
    assert.ok(!out.includes(TOKEN), `leaked in:\n${out}`);
  });
  check('the reconnect actually happened and logged', () => {
    const attempts = output().split('Initializing TikTok Live connector').length - 1;
    assert.ok(attempts >= 2, `expected a retry, saw ${attempts} init line(s):\n${output()}`);
    assert.ok(/Retrying in/.test(output()));
  });
  if (tikTokConnector._reconnectTimer) clearTimeout(tikTokConnector._reconnectTimer);

  // ---------------------------------------------------------------------
  // Structural: nothing in src/ may log without going through the helper.
  // ---------------------------------------------------------------------
  check('no source file outside redact.js calls console directly', () => {
    const offenders = fs
      .readdirSync(SRC)
      .filter((f) => f !== 'redact.js')
      .filter((f) => /\bconsole\s*\./.test(fs.readFileSync(path.join(SRC, f), 'utf8')));
    assert.deepStrictEqual(offenders, [], `console.* bypasses redaction in: ${offenders.join(', ')}`);
  });

  restoreConsole();
  const failed = results.filter((r) => !r).length;
  console.log(`\n${results.length - failed} passed, ${failed} failed`);
  process.exit(failed === 0 ? 0 : 1);
}

main().catch((err) => {
  restoreConsole();
  console.error('test harness crashed:', err);
  process.exit(1);
});
