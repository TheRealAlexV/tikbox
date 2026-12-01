// Guard: chat, gift and like events carry the sender's follow relation as
// `follow_role`, because the backend shows it as a badge next to the name.
//
// The library reports it as `followRole` (0 = none, 1 = follower, 2 = mutual
// friend) and omits it for messages that came through a path without it. The
// connector must normalise that to 0 rather than let the key vanish, and 0
// means unknown, so nothing may read it as "not following". The paired
// `followInfo.followStatus` is forwarded as `follow_status` and follows the
// same absent-means-unknown rule.
//
//   node ingest/test/follow_role.test.js

'use strict';

const assert = require('node:assert');
const path = require('node:path');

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
const { AttemptBudget } = require(path.join(__dirname, '..', 'src', 'attempt_budget.js'));

const RAW = {
  chat: { userId: '1', uniqueId: 'someone', comment: 'hi' },
  gift: { userId: '1', uniqueId: 'someone', giftId: 5 },
  like: { userId: '1', uniqueId: 'someone', likeCount: 3 },
};

// Registers the real handlers, then feeds one event through the named one.
function buildPayload(kind, extra) {
  const handlers = {};
  let payload = null;
  const connector = new TikTokConnector({
    streamerHandle: 'someone',
    backendWsUrl: 'ws://127.0.0.1:8980/ingest',
    attemptBudget: new AttemptBudget({ cap: 100 }),
  });
  connector.WebcastPushConnection = class {
    constructor() {}
    on(name, fn) {
      handlers[name] = fn;
    }
    connect() {
      return Promise.resolve({ roomId: '1' });
    }
    disconnect() {}
  };
  connector.sendToBackend = (p) => {
    payload = p;
  };
  connector.initTikTokConnection();
  assert.strictEqual(typeof handlers[kind], 'function', `no ${kind} handler was registered`);
  handlers[kind](Object.assign({}, RAW[kind], extra));
  assert.ok(payload, `the ${kind} handler sent nothing`);
  return payload;
}

for (const kind of ['chat', 'gift', 'like']) {
  check(`${kind} carries follow_role 2 when upstream reports a mutual friend`, () => {
    const payload = buildPayload(kind, { followRole: 2 });
    assert.strictEqual(payload.data.follow_role, 2);
  });

  check(`${kind} emits follow_role 0 when upstream omits followRole`, () => {
    const payload = buildPayload(kind);
    assert.ok('follow_role' in payload.data, 'follow_role key is missing from data');
    assert.strictEqual(payload.data.follow_role, 0);
  });
}

for (const kind of ['chat', 'gift', 'like']) {
  check(`${kind} carries follow_status from followInfo`, () => {
    const payload = buildPayload(kind, { followInfo: { followStatus: 2 } });
    assert.strictEqual(payload.data.follow_status, 2);
  });

  check(`${kind} emits follow_status 0 when followInfo is absent entirely`, () => {
    const payload = buildPayload(kind);
    assert.ok('follow_status' in payload.data, 'follow_status key is missing from data');
    assert.strictEqual(payload.data.follow_status, 0);
  });

  check(`${kind} emits follow_status 0 when followInfo lacks the key`, () => {
    const payload = buildPayload(kind, { followInfo: {} });
    assert.ok('follow_status' in payload.data, 'follow_status key is missing from data');
    assert.strictEqual(payload.data.follow_status, 0);
  });
}

const failed = results.filter((r) => !r.ok);
console.log(`\n${results.length - failed.length} passed, ${failed.length} failed`);
if (failed.length) process.exit(1);
