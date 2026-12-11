// Member frames (`WebcastMemberMessage`) are the richest per-viewer payload and
// the only in-repo lead for a For-You-Page traffic signal. We do NOT yet know
// which enter-source/type values appear, so the connector subscribes to
// `member` as a *measurement probe*: it tallies everything in memory, capped,
// and writes no event row. This test drives the real vendored decode path for
// one encoded message and the recorder directly for the cap/robustness cases.
//
//   node ingest/test/member_probe.test.js

'use strict';

const assert = require('node:assert');
const path = require('node:path');

const {
  WebcastMemberMessage,
  CommonMessageData,
  User,
  FollowInfo,
} = require('tiktok-live-connector');
const { WebcastPushConnection } = require(
  path.join(__dirname, '..', 'vendor', 'tiktok-live-connector-legacy.mjs')
);

const { TikTokConnector } = require(path.join(__dirname, '..', 'src', 'connector.js'));
const { AttemptBudget } = require(path.join(__dirname, '..', 'src', 'attempt_budget.js'));

const results = [];
async function check(name, fn) {
  try {
    await fn();
    results.push({ name, ok: true });
    console.log(`ok   ${name}`);
  } catch (err) {
    results.push({ name, ok: false, err });
    console.log(`FAIL ${name}\n     ${err.message}`);
  }
}

// Generated encoders throw on partially populated int64 fields, so start from
// a decoded default and patch realistic values onto it.
function protoMessage(fn, patch) {
  return Object.assign(fn.decode(new Uint8Array()), patch);
}

function user(id, followStatus) {
  const patched = {
    id: String(id),
    idStr: String(id),
    displayId: `viewer${id}`,
    nickname: `Viewer ${id}`,
  };
  if (followStatus !== undefined) {
    patched.followInfo = protoMessage(FollowInfo, {
      followerCount: '10',
      followStatus: String(followStatus),
    });
  }
  return protoMessage(User, patched);
}

function memberFrame({ source, enterType, clientEnterType, id = 1, followStatus } = {}) {
  const patch = {
    common: protoMessage(CommonMessageData, {
      method: 'WebcastMemberMessage',
      msgId: `74500000000000000${id}`,
      createTime: '1700000000000',
      roomId: '7300000000000000002',
    }),
    user: user(id, followStatus),
    userId: String(id),
  };
  if (source !== undefined) patch.clientEnterSource = source;
  if (enterType !== undefined) patch.enterType = enterType;
  if (clientEnterType !== undefined) patch.clientEnterType = clientEnterType;
  return protoMessage(WebcastMemberMessage, patch);
}

function fetchResult(message) {
  return {
    messages: [
      {
        method: 'WebcastMemberMessage',
        payload: Buffer.alloc(0),
        decodedData: { type: 'WebcastMemberMessage', data: message },
      },
    ],
  };
}

async function withLivePath(fn) {
  const frames = [];
  const connector = new TikTokConnector({
    streamerHandle: 'someone',
    backendWsUrl: 'ws://127.0.0.1:8980/ingest',
    streamId: 'stream-a',
    attemptBudget: new AttemptBudget({ cap: 100 }),
    sharedSocket: { send: (frame) => frames.push(frame) },
  });

  class OfflinePushConnection extends WebcastPushConnection {
    connect() {
      return Promise.resolve({ roomId: '1' });
    }
  }
  connector.WebcastPushConnection = OfflinePushConnection;

  connector.initTikTokConnection();
  await new Promise((resolve) => setImmediate(resolve));

  try {
    return await fn({ connector, frames, push: connector.tiktokLive });
  } finally {
    connector._stopped = true;
  }
}

(async () => {
  await check('an encoded member with clientEnterSource "fyp" tallies and writes no event', () =>
    withLivePath(async ({ connector, frames, push }) => {
      push.processProtoMessageFetchResult(
        fetchResult(
          memberFrame({ source: 'fyp', enterType: 1, clientEnterType: '8', followStatus: 1 })
        )
      );

      // The probe path now also forwards one `arrival` frame per member (see
      // arrivals_frame.test.js); what must never appear is an *event* frame.
      assert.ok(
        frames.every((frame) => frame.type === 'arrival'),
        'member frames must never become event rows'
      );
      const probe = connector.getStatus().member_probe;
      assert.strictEqual(probe.member_frames, 1);
      assert.strictEqual(probe.member_malformed, 0);
      assert.strictEqual(probe.by_enter_source.fyp, 1);
      assert.strictEqual(probe.by_enter_type['1'], 1);
      assert.strictEqual(probe.by_client_enter_type['8'], 1);
      assert.strictEqual(probe.distinct_users_by_source.fyp, 1);
      assert.strictEqual(probe.followers_vs_not.follower, 1);
      assert.strictEqual(probe.followers_vs_not.non_follower, 0);

      const sample = probe.sample_log.find(
        (s) => s.client_enter_source === 'fyp' && s.enter_type === '1'
      );
      assert.ok(sample, 'the triple appears in sample_log');
      assert.strictEqual(sample.count, 1);
      assert.ok(Number.isFinite(sample.first_seen) && sample.first_seen > 0);
      assert.strictEqual(sample.first_seen, sample.last_seen);
    })
  );

  await check('the same user entering twice is one distinct user but two frames', () =>
    withLivePath(async ({ connector, push }) => {
      const frame = memberFrame({ source: 'fyp', enterType: 1, id: 7, followStatus: 1 });
      push.processProtoMessageFetchResult(fetchResult(frame));
      push.processProtoMessageFetchResult(fetchResult(frame));

      const probe = connector.getStatus().member_probe;
      assert.strictEqual(probe.member_frames, 2);
      assert.strictEqual(probe.distinct_users_by_source.fyp, 1);
      assert.strictEqual(probe.by_enter_source.fyp, 2);
    })
  );

  await check('absent clientEnterSource is "<none>"; a numeric one is "<unknown>"', () =>
    withLivePath(async ({ connector, push }) => {
      push.processProtoMessageFetchResult(fetchResult(memberFrame({ enterType: 1, id: 1 })));
      push.processProtoMessageFetchResult(
        fetchResult(memberFrame({ source: 12345, enterType: 1, id: 2 }))
      );

      const probe = connector.getStatus().member_probe;
      assert.strictEqual(probe.by_enter_source['<none>'], 1);
      assert.strictEqual(probe.by_enter_source['<unknown>'], 1);
      assert.strictEqual(probe.distinct_users_by_source['<none>'], 1);
      assert.strictEqual(probe.distinct_users_by_source['<unknown>'], 1);
    })
  );

  await check('followInfo.followStatus splits followers, non-followers and unknown', () =>
    withLivePath(async ({ connector, push }) => {
      push.processProtoMessageFetchResult(
        fetchResult(memberFrame({ source: 'fyp', enterType: 1, id: 1, followStatus: 1 }))
      );
      push.processProtoMessageFetchResult(
        fetchResult(memberFrame({ source: 'fyp', enterType: 1, id: 2, followStatus: 0 }))
      );
      push.processProtoMessageFetchResult(
        fetchResult(memberFrame({ source: 'fyp', enterType: 1, id: 3 }))
      );

      const probe = connector.getStatus().member_probe;
      assert.strictEqual(probe.followers_vs_not.follower, 1);
      assert.strictEqual(probe.followers_vs_not.non_follower, 1);
      assert.strictEqual(probe.followers_vs_not.unknown, 1);
    })
  );

  await check('250 distinct labels collapse into "<other>" and stay bounded', () =>
    withLivePath(async ({ connector }) => {
      for (let i = 0; i < 250; i += 1) {
        connector._recordMemberFrame({
          clientEnterSource: `src-${i}`,
          enterType: 1,
          clientEnterType: `ct-${i}`,
          userId: `user-${i}`,
          followInfo: { followStatus: '1' },
        });
      }

      const probe = connector.getStatus().member_probe;
      const sourceKeys = Object.keys(probe.by_enter_source);
      const clientKeys = Object.keys(probe.by_client_enter_type);
      assert.ok(sourceKeys.length <= 200, `source map capped (got ${sourceKeys.length})`);
      assert.ok(clientKeys.length <= 200, `client-type map capped (got ${clientKeys.length})`);
      assert.ok(sourceKeys.includes('<other>'));
      const summed = Object.values(probe.by_enter_source).reduce((a, b) => a + b, 0);
      assert.strictEqual(summed, 250, 'overflow is still counted');
      assert.strictEqual(probe.by_enter_source['<other>'], 250 - 199);
      assert.ok(probe.sample_log.length <= 20, `sample_log capped (got ${probe.sample_log.length})`);
      const other = probe.sample_log.find((s) => s.client_enter_source === '<other>');
      assert.ok(other, 'sample overflow folds into an "<other>" entry');
      assert.ok(other.count > 0);
    })
  );

  await check('a malformed member frame is counted and the next frame still processes', () =>
    withLivePath(async ({ connector, push }) => {
      connector._recordMemberFrame(null);
      assert.strictEqual(connector.getStatus().member_probe.member_malformed, 1);

      push.processProtoMessageFetchResult(
        fetchResult(memberFrame({ source: 'fyp', enterType: 1, id: 1, followStatus: 1 }))
      );
      const probe = connector.getStatus().member_probe;
      assert.strictEqual(probe.member_frames, 1);
      assert.strictEqual(probe.member_malformed, 1);
      assert.strictEqual(probe.by_enter_source.fyp, 1);
    })
  );

  const failed = results.filter((r) => !r.ok);
  console.log(
    `\n${results.length - failed.length}/${results.length} passed` +
      (failed.length ? `, ${failed.length} failed` : '')
  );
  if (failed.length) process.exitCode = 1;
})();
