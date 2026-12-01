// Guard: the daemon must never pass enableExtendedGiftInfo: true.
//
// That one flag makes tiktok-live-connector fetch webcast/gift/list/ through
// Euler's generic signer (/tiktok/sign_url), which is a Business-plan endpoint.
// On a free Community key it is the difference between a working install and a
// paid one, and it is not obvious from the call site, so this test locks it.
//
// Two checks: the connect options object actually produced at runtime, and the
// source text (which catches a flag added somewhere else in the file).
//
//   node ingest/test/gift_flag_guard.test.js

'use strict';

const assert = require('node:assert');
const fs = require('node:fs');
const path = require('node:path');

const { TikTokConnector } = require(path.join(__dirname, '..', 'src', 'connector.js'));
const { AttemptBudget } = require(path.join(__dirname, '..', 'src', 'attempt_budget.js'));

const CONNECTOR_SRC = path.join(__dirname, '..', 'src', 'connector.js');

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

// Captures the options the connector really hands to the library.
function captureConnectionOptions() {
  let captured = null;
  const connector = new TikTokConnector({
    streamerHandle: 'someone',
    backendWsUrl: 'ws://127.0.0.1:8980/ingest',
    eulerApiKey: 'test-key',
    attemptBudget: new AttemptBudget({ cap: 100 }),
  });
  connector.WebcastPushConnection = class {
    constructor(handle, options) {
      captured = options;
    }
    on() {}
    connect() {
      return Promise.resolve({ roomId: '1' });
    }
    disconnect() {}
  };
  connector.initTikTokConnection();
  return captured;
}

const options = captureConnectionOptions();

check('the runtime connect options never set enableExtendedGiftInfo', () => {
  assert.ok(options, 'initTikTokConnection did not build a connection');
  assert.ok(
    options.enableExtendedGiftInfo === undefined || options.enableExtendedGiftInfo === false,
    `enableExtendedGiftInfo must stay false or unset, got ${JSON.stringify(options.enableExtendedGiftInfo)}`
  );
});

check('the signing key goes in signApiKey, not clientParams.apiKey', () => {
  assert.strictEqual(options.signApiKey, 'test-key');
  assert.strictEqual(options.clientParams, undefined);
});

check('connector source contains no enableExtendedGiftInfo set to true', () => {
  const src = fs.readFileSync(CONNECTOR_SRC, 'utf8');
  const offenders = src
    .split('\n')
    .map((line, i) => ({ line, i: i + 1 }))
    .filter(({ line }) => /enableExtendedGiftInfo\s*[:=]\s*true/.test(line));
  assert.deepStrictEqual(offenders, [], `flipped at line(s): ${offenders.map((o) => o.i).join(', ')}`);
});

const failed = results.filter((r) => !r.ok);
console.log(`\n${results.length - failed.length} passed, ${failed.length} failed`);
process.exit(failed.length === 0 ? 0 : 1);
