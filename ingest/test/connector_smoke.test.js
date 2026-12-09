// Smoke test: the ingest connector must be able to build its TikTok connection
// object from the installed tiktok-live-connector.
//
// This is the gap that let a broken import reach production: the package went
// ESM in 2.x, its main entry no longer exports WebcastPushConnection, and
// nothing in the test suite ever touched the constructor. If the import is
// reverted to the main entry, every assertion below fails with
// "is not a constructor".
//
//   node ingest/test/connector_smoke.test.js

'use strict';

const assert = require('node:assert');
const path = require('node:path');

const { AttemptBudget } = require(path.join(__dirname, '..', 'src', 'attempt_budget.js'));
// In memory and unlimited: a smoke test must never spend or read the daemon's
// real, persisted signing budget.
const unlimitedBudget = () =>
  new AttemptBudget({ cap: Infinity, minuteCap: Infinity, hourCap: Infinity });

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

const { TikTokConnector } = require(path.join(__dirname, '..', 'src', 'connector.js'));
const pkgMain = require('tiktok-live-connector');
const pkgLegacy = require('tiktok-live-connector/legacy');

check('the package main entry really is missing WebcastPushConnection', () => {
  assert.strictEqual(
    pkgMain.WebcastPushConnection,
    undefined,
    'main entry now exports WebcastPushConnection; revisit the /legacy import'
  );
});

check('the /legacy entry exports WebcastPushConnection as a function', () => {
  assert.strictEqual(typeof pkgLegacy.WebcastPushConnection, 'function');
});

check('the connector resolves the connection constructor', () => {
  const connector = new TikTokConnector({ streamerHandle: 'someone', backendWsUrl: 'ws://127.0.0.1:8980/ingest', attemptBudget: unlimitedBudget() });
  assert.strictEqual(
    typeof connector.WebcastPushConnection,
    'function',
    'WebcastPushConnection is undefined - the import was reverted to the ESM main entry'
  );
});

check('the connection object can actually be constructed', () => {
  const connector = new TikTokConnector({ streamerHandle: 'someone', backendWsUrl: 'ws://127.0.0.1:8980/ingest', attemptBudget: unlimitedBudget() });
  const live = new connector.WebcastPushConnection('someone', { processInitialData: false });
  assert.ok(live, 'constructor returned nothing');
  assert.strictEqual(typeof live.connect, 'function');
  assert.strictEqual(typeof live.on, 'function');
  assert.strictEqual(typeof live.disconnect, 'function');
});

check('instantiating through initTikTokConnection does not throw', () => {
  const connector = new TikTokConnector({ streamerHandle: 'someone', backendWsUrl: 'ws://127.0.0.1:8980/ingest', attemptBudget: unlimitedBudget() });
  // Stub connect() so this stays a constructor test, not a network test.
  connector.WebcastPushConnection = class {
    constructor(handle) { this.handle = handle; }
    connect() { return Promise.resolve({ roomId: '0' }); }
    on() {}
    disconnect() {}
  };
  assert.doesNotThrow(() => connector.initTikTokConnection());
  assert.ok(connector.tiktokLive, 'initTikTokConnection did not set tiktokLive');
});

const failed = results.filter((r) => !r.ok);
console.log(`\n${results.length - failed.length} passed, ${failed.length} failed`);
process.exit(failed.length === 0 ? 0 : 1);
