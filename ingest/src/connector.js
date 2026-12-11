const crypto = require('node:crypto');
const path = require('node:path');
const WebSocket = require('ws');
const log = require('./redact');
const { AttemptBudget } = require('./attempt_budget');
const { resolveKeyPool, maskKey } = require('./key_pool');
const {
  KeyStickiness,
  PoolGuard,
  PIN_TTL_MS,
  MAX_SWITCHES_PER_DAY,
  SWITCH_COOLDOWN_MS,
  POOL_COOLDOWN_MS,
  ANOMALY_ATTEMPTS,
} = require('./key_stickiness');

// Retry ladder for the TikTok connection. A flat retry spends the sign budget
// in hours and then stops *everything*, including a room that later goes live.
// The measured server budget is 5/min, 30/hour, 100/day, so: one minute between
// failures at first, then 5, 15 and 60. The budget's rolling windows are the
// hard gate; this ladder is only the spacing between a single stream's tries.
const BACKOFF_STEPS_MS = [60_000, 300_000, 900_000, 3_600_000];
// A failure that may have spent a vendor request keeps the conservative top:
// an unknown/auth failure can cost a sign request, so 5s flat would be 17,280
// attempts a day against a measured 1,500.
const LADDER_TOP_MS = 3_600_000;

// A rejected WebSocket upgrade answers with a `handshake-msg: DEVICE_BLOCKED`
// header, which the library turns into an Error whose message is "Error
// connecting to WebSocket with message: DEVICE_BLOCKED". The refusal belongs to
// the anonymous device identity (the `ttwid` cookie + `device_id` the library
// mints per connection), not to the Euler key, the room or the account: the
// failing attempt and the succeeding one used the same pinned key 60 s apart.
// So this class gets a short fixed ladder that never reaches the 5/15/60-minute
// rungs (an hour parked on a transient device rejection would take a live stream
// off the air), and it never charges the paid attempt budget.
const DEVICE_BLOCKED_STEPS_MS = [15_000, 30_000, 60_000];
const DEVICE_BLOCKED_TOP_MS = 60_000;

// Member-frame measurement probe. `WebcastMemberMessage` is the richest
// per-viewer frame (clientEnterSource / enterType / clientEnterType plus the
// user's follow info) and is the only in-repo lead for a For-You-Page traffic
// signal. We do not yet know which values appear, so this is discovery, not a
// feature: everything is tallied in memory over a rolling 24 h window, nothing
// is written to the events table. Caps keep a busy stream bounded.
const MEMBER_WINDOW_MS = 24 * 60 * 60 * 1000;
const MEMBER_LABEL_MAX = 200;
const MEMBER_SAMPLE_MAX = 20;
const MEMBER_USERS_PER_SOURCE_MAX = 1000;
const MEMBER_PRUNE_INTERVAL_MS = 60_000;
// An offline room costs the vendor *nothing*: the library's status check runs
// before the signed fetch, so `not_live` never spends a sign request. The old
// 60-minute top step therefore bought no budget and only delayed discovery of
// a room that went live. Probe it in minutes instead, then settle at a steady
// interval an operator can tune.
const NOT_LIVE_STEPS_MS = [60_000, 120_000, 300_000];
const DEFAULT_OFFLINE_RECHECK_MS = 300_000;
const NOT_LIVE_RECHECK_MS = DEFAULT_OFFLINE_RECHECK_MS; // steady offline recheck
const RATE_LIMITED_MIN_MS = 900_000; // 15 min: never poke a throttled API faster
const AUTH_FAILURE_MS = 3_600_000; // 1 h: a bad key or signature will not fix itself
// `attempts_wasted` looks back over the same span the daily budget window uses,
// so the two numbers are comparable.
const WASTED_WINDOW_MS = 24 * 60 * 60 * 1000;

// Silence must never reconnect. A live room sends nothing for minutes at a
// time, and the library emits `disconnected`/`disconnecting` when the socket
// actually dies -- that path is already gated by the persisted attempt budget.
// So an absorbed library throw is a log line and a status note, nothing more.
//
// The only reconnect this file initiates without the library reporting a dead
// socket is the explicit teardown escape hatch below. It is floored at 15
// minutes per stream so even a buggy caller cannot turn into a connect storm
// against the paid signer.
const TEARDOWN_RECONNECT_FLOOR_MS = 900_000;
const ACCOUNT_IN_USE_RECHECK_MS = 60_000; // another stream on this account holds the socket

// Classifies a connect failure into the states the retry policy treats
// differently. A rate limit is checked first: `SignatureRateLimitError` extends
// the signature-error class, and its message carries Euler's own "too many
// connections" text, not an HTTP 429. The library exposes `retryAfter` (ms) and
// `resetTime` (unix ms) on that error, so the server's answer is used instead
// of a guess.
function classifyConnectError(err) {
  const status = Number(err && (err.status || err.statusCode || err.code));
  const name = String((err && err.name) || '');
  const text = String((err && err.message) || err || '');
  const hasServerHint = Boolean(err) &&
    (Number.isFinite(err.retryAfter) || Number.isFinite(err.resetTime));
  if (
    status === 429 ||
    hasServerHint ||
    /SignatureRateLimit/i.test(name) ||
    /rate.?limit|too many (requests|connections)|429/i.test(text)
  ) {
    return 'rate_limited';
  }
  // A device handshake refusal is first-class, and it is checked ahead of the
  // auth and unknown buckets: it is neither. The text arrives as the library's
  // "Error connecting to WebSocket with message: DEVICE_BLOCKED" (the header the
  // upgrade was rejected with), so the token can sit inside a longer message and
  // its case is not stable. Treat any spelling of device-blocked as that class.
  if (/device[_\s-]?blocked/i.test(text) || /device[_\s-]?blocked/i.test(name)) {
    return 'device_blocked';
  }
  if (status === 401 || status === 403 || /unauthori[sz]ed|forbidden|invalid api key|signature/i.test(text)) {
    return 'auth';
  }
  if (
    /not live|offline|room (is )?(not|no longer)|user_not_found|does not exist/i.test(text) ||
    // The vendor's own wording when a room is not broadcasting right now:
    // "The requested user isn't online :(". It is a normal offline room, not an
    // unknown failure, so it must take the offline ladder and be labelled
    // "streamer is offline".
    /\bisn['\u2019]t online\b|\bis not online\b/i.test(text)
  ) {
    return 'not_live';
  }
  return 'unknown';
}

// The wait the server itself asked for, in the terms the error provides.
function serverWaitHint(err, now = Date.now()) {
  const retryAfterMs = Number(err && err.retryAfter);
  const resetTime = Number(err && err.resetTime);
  return {
    retryAfterMs: Number.isFinite(retryAfterMs) ? Math.max(0, retryAfterMs) : 0,
    resetTime: Number.isFinite(resetTime) ? resetTime : null,
    now,
  };
}

// Steady offline recheck. Env wins so an operator can retune a deployment
// without a code change; garbage falls back to the 5-minute default.
function offlineRecheckMs(env = process.env) {
  const n = Number(env && env.TIKBOX_OFFLINE_RECHECK_MS);
  return Number.isFinite(n) && n > 0 ? Math.floor(n) : DEFAULT_OFFLINE_RECHECK_MS;
}

// Delay before the next connect attempt, given how many have failed in a row.
// Pure so the ladder can be tested without waiting real minutes. A rate limit
// is never scheduled earlier than the server said: `retryAfter` and a later
// `resetTime` both win over the floor, which only sets a minimum.
function computeBackoffDelayMs(consecutiveFailures, classification = 'unknown', hint = {}) {
  if (classification === 'auth') return AUTH_FAILURE_MS;
  const failures = Math.max(1, consecutiveFailures);
  // A device rejection is not a spent resource, so a short fixed ladder is
  // enough: 15 s, 30 s, then 60 s and stay there. Aiming at the 5/15/60-minute
  // rungs would park a live stream for an hour over a transient refusal of the
  // anonymous device identity.
  if (classification === 'device_blocked') {
    return failures <= DEVICE_BLOCKED_STEPS_MS.length
      ? DEVICE_BLOCKED_STEPS_MS[failures - 1]
      : DEVICE_BLOCKED_TOP_MS;
  }
  if (classification === 'not_live') {
    return failures <= NOT_LIVE_STEPS_MS.length
      ? NOT_LIVE_STEPS_MS[failures - 1]
      : offlineRecheckMs(hint.env);
  }
  const step =
    failures <= BACKOFF_STEPS_MS.length
      ? BACKOFF_STEPS_MS[failures - 1]
      : LADDER_TOP_MS;
  if (classification !== 'rate_limited') return step;

  const now = Number.isFinite(hint.now) ? hint.now : Date.now();
  const floor = Number.isFinite(hint.floorMs) ? hint.floorMs : RATE_LIMITED_MIN_MS;
  const retryAfter = Number.isFinite(hint.retryAfterMs) ? hint.retryAfterMs : 0;
  const resetDelta = Number.isFinite(hint.resetTime) ? Math.max(0, hint.resetTime - now) : 0;
  return Math.max(floor, retryAfter, resetDelta, 0);
}

function defaultAttemptBudgetPath(eulerApiKey, dataDir) {
  const key = typeof eulerApiKey === 'string' ? eulerApiKey.trim() : '';
  const dir = dataDir || path.join(__dirname, '..', '..', 'data');
  if (!key) {
    return path.join(dir, 'ingest-attempts-keyless.json');
  }
  const digest = crypto.createHash('sha256').update(key).digest('hex').slice(0, 12);
  // ingest/src -> ingest -> repo root; data/ is the runtime dir and is ignored.
  return path.join(dir, `ingest-attempts-key-${digest}.json`);
}

// tiktok-live-connector >= 2.x is published as an ES module: its main entry
// (`./dist/index.js`) exports protobuf message types only, so
// `require('tiktok-live-connector').WebcastPushConnection` is undefined and
// `new` on it throws "is not a constructor". The CommonJS build with the
// connection class lives on the package's `./legacy` subpath (declared in its
// own "exports" map). This daemon is CommonJS, so that is the entry to use.
//
// FLAGGED, not fixed: `./legacy` is a deprecated 1.x shim in 2.x. It still
// works on the installed 2.5.0 (package.json + lockfile), and 2.5.0 predates
// the 2.4.3 fix for the 429-as-TypeError bug, so `SignatureRateLimitError`
// exposes `retryAfter` (ms) and `resetTime` (unix ms) at runtime -- verified
// against `dist/lib-DWhiWLli.js`. A downgrade below 2.4.3 would silently lose
// both fields and leave only the message text and the /webcast/rate_limits
// reset timestamps to work from.
const { WebcastPushConnection } = require('tiktok-live-connector/legacy');
// The v3 message schema, used to re-read the gift payload the legacy
// simplifier throws away (see the `decodedData` listener in
// initTikTokConnection). Same package, same proto version the library decodes
// with: tiktok-live-proto/v3, not v1/v2 where `giftDetails` lived.
const { WebcastGiftMessage } = require('tiktok-live-connector');
// The vendored shim's per-message drop counter. Module-level in the vendor (one
// process, one counter), so requiring it here and in the composition root
// returns the same object. Reported in getStatus so an operator can see frames
// lost to a defect without tailing the journal.
const { messageDropStats } = require('../vendor/tiktok-live-connector-legacy.mjs');
const { LinkEventTracker, LINK_LAYER, LINK_MIC_LAYOUT } = require('./link_events');

// A like frame's increment and the room's cumulative total, read from the field
// names proto v3 actually delivers (`count`, `total`) with the library README's
// `likeCount` / `totalLikeCount` as fallbacks. `total` arrives as a string, and
// `count` can be a string too, so both go through Number(). A non-finite or
// negative value is not a count: the increment falls back to 1 (the pre-fix
// "one like per frame", the conservative default) and the total to 0 ("no
// cumulative total known"). A real 0 is kept as 0: the wire is saying this
// message added nothing, and the backend already reads a non-positive
// like_count as a no-op, so SUM(like_count) stays exact.
// Who a gift was addressed to. Proto v3 carries it as `toUser` on
// WebcastGiftMessage (tiktok-live-proto v3.d.ts:6976); there is no `toUserId`,
// `giftReceiver` or `receiverUserId` field on that message, and `giftStruct` /
// `common` carry no recipient at all. The raw message is read first because it
// is the wire truth and survives every simplifier change; the vendored shim's
// Patch 5 lift (`toUserId`/`toUsername`/`toNickname`) is the fallback for the
// one case where the raw decode failed but the frame was still emitted.
//
// A frame with no recipient yields null for all three. It is NEVER filled from
// the sender: "gifted by a boxed guest to another guest" and "gifted to the
// anchor" must stay distinguishable from "recipient not recorded".
function giftRecipient(raw, simplified) {
  const toUser = (raw && raw.toUser) || null;
  // `id` decodes to the string '0' when unset (ts-proto default), so '0' is
  // "no identity", never a user id.
  const rawId =
    toUser && typeof toUser === 'object'
      ? toUser.idStr || (toUser.id && toUser.id !== '0' ? toUser.id : '')
      : '';
  if (rawId) {
    return {
      to_user_id: String(rawId),
      to_username: toUser.displayId || null,
      to_display_name: toUser.nickname || null,
    };
  }
  if (simplified && simplified.toUserId) {
    return {
      to_user_id: String(simplified.toUserId),
      to_username: simplified.toUsername || null,
      to_display_name: simplified.toNickname || null,
    };
  }
  return { to_user_id: null, to_username: null, to_display_name: null };
}

function likeIncrement(data) {
  const count = Number(data.count ?? data.likeCount);
  return Number.isFinite(count) && count >= 0 ? count : 1;
}

function likeRoomTotal(data) {
  const total = Number(data.total ?? data.totalLikeCount);
  return Number.isFinite(total) && total >= 0 ? total : 0;
}

// Every event is stamped with the message's own creation time, not the moment
// this daemon happened to read it. v3 carries it in `common.createTime` as a
// string int64 of MILLISECONDS, which the legacy simplifier flattens onto the
// event (`data.createTime`); event timestamps are epoch SECONDS as floats.
//
// Without this, a backlog delivered in one burst after a reconnect all shared
// the same second, and six messages sent over an hour read as "just now".
//
// A value is only trusted when it can plausibly be a send time: non-zero,
// numeric, no earlier than 2016 and no more than five minutes ahead of this
// host's clock. Anything else falls back to `Date.now() / 1000` and is counted
// in the status frame, so a broken field is visible rather than silent.
const EARLIEST_PLAUSIBLE_MS = 1451606400000; // 2016-01-01T00:00:00Z
const MAX_CLOCK_SKEW_MS = 300_000;

function eventTimestampSeconds(data, nowMs) {
  const now = Number.isFinite(nowMs) ? nowMs : Date.now();
  const raw = data && data.createTime;
  // int64 on the wire can arrive as a string or a Long; both stringify cleanly.
  const text = raw === null || raw === undefined ? '' : String(raw).trim();
  const ms = Number(text);
  const plausible =
    text !== '' &&
    Number.isFinite(ms) &&
    ms >= EARLIEST_PLAUSIBLE_MS &&
    ms <= now + MAX_CLOCK_SKEW_MS;
  return { seconds: plausible ? ms / 1000 : now / 1000, fallback: !plausible };
}

// Emote (sticker) images are rendered by the browser from a URL that arrived on
// the wire, so the scheme and the origin both have to be constrained here: a
// foreign URL would let a chat frame point the page at any origin. Only https on
// a TikTok-owned CDN is stored; anything else is dropped and counted.
const EMOTE_URL_HOSTS = [
  'tiktokcdn.com',
  'tiktokcdn-us.com',
  'tiktok.com',
  'ibytedtos.com',
  'byteoversea.com',
];

function sanitiseEmoteUrl(raw) {
  if (typeof raw !== 'string' || raw.length === 0) return null;
  let url;
  try {
    url = new URL(raw);
  } catch (err) {
    return null;
  }
  if (url.protocol !== 'https:') return null;
  const host = url.hostname.toLowerCase();
  // Dot boundary, not a bare suffix: 'eviltiktokcdn.com' must not pass.
  const allowed = EMOTE_URL_HOSTS.some(
    (domain) => host === domain || host.endsWith(`.${domain}`)
  );
  return allowed ? url.toString() : null;
}

// A count off the room-user frame, or null when the value is absent or not a
// finite number. Unlike the like helpers there is no safe fallback: storing 0
// would claim an empty room, so the caller skips the frame instead.
function finiteCount(value) {
  if (value === null || value === undefined || value === '') return null;
  const num = Number(value);
  return Number.isFinite(num) ? Math.trunc(num) : null;
}

// A refusal reason that means a counter is spent, as opposed to a wait the
// budget is still serving (`next-attempt-not-allowed-yet`). Only the former is
// exhaustion; conflating them labelled a never-attempted stream "Budget spent".
function isCounterRefusal(reason) {
  return typeof reason === 'string' && reason.endsWith('-attempt-budget-exhausted');
}

class TikTokConnector {
  constructor(options = {}) {
    this.streamerHandle = options.streamerHandle || process.env.TIKBOX_STREAMER_HANDLE || 'therealalexv';
    // The numeric TikTok live room id, learned from the library's connect()
    // state and never guessed from the handle. Null until the first successful
    // connect; kept across reconnects because it is the only copy the backend
    // gets (Euler's details endpoint takes it, not an @handle).
    this._roomId = null;
    this.backendWsUrl = options.backendWsUrl || process.env.TIKBOX_BACKEND_INGEST_WS || 'ws://127.0.0.1:8980/ingest';
    // Every key this stream may sign with, in rotation order. A per-stream key
    // file is a pool of one; the daemon's staged pool arrives as an array.
    this.eulerApiKeys = resolveKeyPool(
      { eulerApiKey: options.eulerApiKey, eulerApiKeys: options.eulerApiKeys },
      process.env
    );
    this.eulerApiKey = this.eulerApiKeys[0] || '';
    // The backend authenticates the handshake with this header. It is never
    // appended to backendWsUrl: a URL token lands in the access log.
    this.ingestToken = options.ingestToken || process.env.TIKBOX_INGEST_TOKEN || '';
    // Which stream this connector feeds. Every frame carries it so the backend
    // can attribute the event; 'default' is what a legacy single-stream setup
    // already means.
    this.streamId = options.streamId || process.env.TIKBOX_STREAM_ID || 'default';
    // One process, one backend socket: when the reconciler passes a shared
    // socket the connector never opens its own, so closing one stream's TikTok
    // connection cannot disturb the others' transport.
    this.sharedSocket = options.sharedSocket || null;
    // Fallback only: the TikTok side uses the backoff ladder below. A caller
    // that pins reconnectIntervalMs explicitly (tests, a manual run) gets that
    // fixed interval instead of the ladder.
    this.reconnectIntervalMs = options.reconnectIntervalMs || 5000;
    this._reconnectOverrideMs = options.reconnectIntervalMs || null;
    // One credential = one budget file = one account lock. `keys_total` is how
    // many allowances this stream can walk; the counters stay independent
    // because the file path hashes the key.
    const budgetDir = options.budgetDir || null;
    const cap = process.env.TIKBOX_ATTEMPT_CAP || options.attemptCap;
    this._credentials = (this.eulerApiKeys.length ? this.eulerApiKeys : ['']).map((key) => ({
      key,
      id: maskKey(key),
      budget: new AttemptBudget({
        filePath:
          this.eulerApiKeys.length <= 1
            ? options.attemptBudgetPath ||
              process.env.TIKBOX_ATTEMPT_BUDGET_PATH ||
              defaultAttemptBudgetPath(key, budgetDir)
            : defaultAttemptBudgetPath(key, budgetDir),
        streamId: this.streamId,
        keyed: Boolean(key),
        apiKey: key,
        cap,
        // Same clock as the connector, so a test's injected time drives both.
        now: options.now,
      }),
    }));
    // A caller that built the budget itself (single-key deployments, tests)
    // keeps ownership of it; a pool has one budget per key by construction.
    if (options.attemptBudget && this._credentials.length === 1) {
      this._credentials[0].budget = options.attemptBudget;
    }
    // Index of the credential the last attempt used. Rotation starts here, so a
    // stream stays on a key that still has capacity and only moves when it
    // cannot afford another attempt.
    this._credentialIndex = 0;
    this._keyId = this._credentials[0].id;
    this.attemptBudget = this._credentials[0].budget;
    this._consecutiveFailures = 0;
    this._lastFailureClass = null;
    // The attempt whose connect() promise has not settled yet, with the charge
    // it made. A superseding attempt refunds it, and a late settlement of a
    // stale attempt must not touch the budget or the connection state.
    this._activeAttempt = null;
    // One entry per connect attempt that ended in a failure classification,
    // with its timestamp. `attempts_wasted` is this log pruned to the trailing
    // 24h in getStatus, so it can be compared with the budget's own day window.
    this._failureLog = [];
    // Device handshake rejections, one timestamp each. They are kept OUT of
    // `_failureLog` on purpose: nothing here costs the paid vendor budget, so
    // counting them as `attempts_wasted` would claim a wasted attempt that never
    // happened. They still need to be visible, so they get their own trailing
    // 24 h counter (`device_blocked_today`).
    this._deviceBlockedLog = [];
    // Injectable so tests can drive connect failures and reconnects without a
    // live TikTok session.
    this.WebcastPushConnection = options.WebcastPushConnection || WebcastPushConnection;
    this.WebSocketImpl = options.WebSocket || WebSocket;
    
    this.wsClient = null;
    this.tiktokLive = null;
    this.isConnectedToTiktok = false;
    this.isWsConnected = false;
    this._reconnectTimer = null;
    this._wsRetryTimer = null;
    this._stopped = false;
    this._lastError = null;
    this._budgetExhausted = false;
    // When a refused attempt may next run, in epoch ms; 0 means no wait. A wait
    // is not an exhaustion, so it gets its own state and its own field.
    this._waitUntil = 0;
    this._accountInUse = null;
    // Clock is injectable so the silence-after-throw test does not sleep.
    this._clock = typeof options.now === 'function' ? options.now : Date.now;
    // Sticky pin per stream, plus the pool-wide abuse guards. Both files live
    // beside the attempt counters, so a test's temp dir keeps its own state and
    // a deployment's `data/` keeps one shared state. No file path (an injected
    // in-memory budget) means memory-only: a unit test must never write into
    // the deployment's data dir, and an unrelated 30-minute pool cool-down in a
    // test would otherwise block the live daemon.
    const stateDir = budgetDir
      || (this._credentials[0].budget.filePath
        ? path.dirname(this._credentials[0].budget.filePath)
        : null);
    this._stickiness = options.stickiness || new KeyStickiness({
      filePath: options.stickinessPath !== undefined
        ? options.stickinessPath
        : stateDir
          ? path.join(stateDir, 'key-stickiness.json')
          : null,
      now: this._clock,
    });
    this._pool = options.poolGuard || new PoolGuard({
      filePath: options.poolGuardPath !== undefined
        ? options.poolGuardPath
        : stateDir
          ? path.join(stateDir, 'pool-attempts.json')
          : null,
      ceiling: options.poolCeiling,
      now: this._clock,
    });
    // Mirrors the backend's `last_event_at`: the last moment a TikTok event
    // reached any handler.
    this.lastEventAt = 0;
    // Events that carried no usable send time and were stamped with the read
    // clock instead. Surfaced in the status frame: a non-zero count means the
    // wire field is missing or the clocks disagree, and those rows are "now".
    this._timestampFallbacks = 0;
    // Emote subscriptions: emitted as chat events with `emote_only: true`. A
    // silent zero is the bug this counter exists to expose — before the `emote`
    // subscription a room full of stickers produced no row, no log, no counter.
    this._emoteEvents = 0;
    // Emotes that arrived with nothing usable (no list, empty list, no image, or
    // every URL refused). They are still emitted as `[emote]` so the message is
    // visible, and counted so the degradation is visible too.
    this._emoteMalformed = 0;
    // Emotes whose image URL was present but not https on a TikTok-owned host.
    this._emoteUrlRejected = 0;
    // Chat frames that arrived with no usable text (missing or empty). They are
    // still emitted as `chat` rows (with `comment: ''`), but counted: before
    // this, a text-less `WebcastChatMessage` produced a row with
    // `comment`/`is_command` serialized away entirely, which is
    // indistinguishable from a genuinely empty message.
    this._chatWithoutText = 0;
    // Social frames whose follow/share marker was absent or unknown. Counted
    // instead of guessed: a zero here means every social frame was classified,
    // not that nobody followed.
    this._socialUnclassified = 0;
    // Co-host / guest-box transitions from the link-layer frames. The tracker
    // keeps the last roster per group channel so a transition is a measured
    // diff and a replayed frame is not a second event.
    this._linkTracker = new LinkEventTracker({ now: this._clock });
    // One timer, armed to the earliest pending roster change, so a leave that
    // is the last frame of a session still emits after its settle window even
    // when no further frame arrives to flush it.
    this._linkSettleTimer = null;
    // Set by an absorbed library throw, cleared by the next event. Reported as
    // `state: suspect` in the status frame; it never triggers a teardown, a
    // reconnect, or a timer of any kind.
    this._suspect = false;
    this.absorbedThrows = 0;
    // Floor for the teardown escape hatch: one teardown-triggered reconnect per
    // 15 minutes per stream, whatever reason a future caller gives.
    this._lastTeardownReconnectAt = null;
    // In-memory member-frame probe (see the constants above). Counts are pruned
    // to the rolling window lazily; nothing here is persisted and no member
    // frame is ever sent to the backend as an event row.
    this._memberProbe = {
      window_start: 0,
      last_prune: 0,
      member_frames: 0,
      member_malformed: 0,
      by_enter_source: new Map(),
      by_enter_type: new Map(),
      by_client_enter_type: new Map(),
      distinct_users_by_source: new Map(),
      by_follow: new Map(),
      samples: new Map(),
    };
  }

  start() {
    if (!this.sharedSocket) this.initWebSocket();
    this.initTikTokConnection();
  }

  initWebSocket() {
    if (this.sharedSocket) return;
    log.info(`[Ingest] Connecting to TikBox backend at ${log.redactUrl(this.backendWsUrl)}...`);
    const wsOptions = this.ingestToken
      ? { headers: { Authorization: `Bearer ${this.ingestToken}` } }
      : {};
    this.wsClient = new this.WebSocketImpl(this.backendWsUrl, wsOptions);

    this.wsClient.on('open', () => {
      this.isWsConnected = true;
      log.info('[Ingest] Connected to TikBox backend ingest WebSocket.');
    });

    this.wsClient.on('close', () => {
      this.isWsConnected = false;
      if (this._stopped) return;
      log.info('[Ingest] Disconnected from TikBox backend. Retrying in 3s...');
      this._wsRetryTimer = setTimeout(() => {
        this._wsRetryTimer = null;
        if (this._stopped) return;
        this.initWebSocket();
      }, 3000);
    });

    this.wsClient.on('error', (err) => {
      log.error('[Ingest] WebSocket error:', err.message);
    });
  }

  sendToBackend(eventPayload) {
    if (this._stopped) return;
    // Attribution is stamped here, once, rather than in each of the five event
    // builders: a payload that reaches the backend without a stream_id would be
    // silently attributed to 'default', which is only correct for one stream.
    const frame = Object.assign({ stream_id: this.streamId }, eventPayload);
    if (this.sharedSocket) {
      this.sharedSocket.send(frame);
      return;
    }
    if (this.wsClient && this.isWsConnected && this.wsClient.readyState === WebSocket.OPEN) {
      try {
        this.wsClient.send(JSON.stringify(frame));
      } catch (err) {
        log.error('[Ingest] Error sending event to backend:', err);
      }
    }
  }

  // --- Credential rotation --------------------------------------------------
  // Rank the usable keys by what they have left today, most first, tie-broken
  // by rotation order from the key the last attempt used. Round-robin alone
  // lets one key sit idle while another is drained to zero; ranking spreads the
  // pool evenly and still starts on the key already in hand when capacities
  // tie, so a stream stays put instead of flapping between equal keys.
  // `exclude` drops one credential from ranking: the pinned key is already
  // spent or locked when a rotation asks for "the best of the rest".
  _selectCredential(exclude = -1) {
    const creds = this._credentials;
    const count = creds.length;
    const start = this._credentialIndex >= 0 && this._credentialIndex < count
      ? this._credentialIndex
      : 0;
    const refusals = [];
    const locked = [];
    const candidates = [];
    for (let step = 0; step < count; step += 1) {
      const index = (start + step) % count;
      if (index === exclude) continue;
      const credential = creds[index];
      // One connection per credential file, and the lock is per file: two
      // streams on two keys are two independent allowances and may connect at
      // the same time, while two streams on one key still take turns.
      const owner = credential.budget.accountOwner();
      if (owner && owner !== this.streamId) {
        locked.push(index);
        continue;
      }
      let remainingDay = 0;
      try {
        const snapshot = credential.budget.status();
        remainingDay = Number.isFinite(snapshot.remaining_day) ? snapshot.remaining_day : 0;
      } catch (err) {
        // An unreadable counter must not remove the key: ranking it last still
        // lets tryConsume make the real decision.
        remainingDay = 0;
      }
      candidates.push({ index, credential, remainingDay, order: step });
    }
    // Array.sort is stable, but the explicit order tiebreak makes the
    // equal-capacity case round-robin by construction rather than by runtime.
    candidates.sort((a, b) => b.remainingDay - a.remainingDay || a.order - b.order);
    for (const { index, credential } of candidates) {
      // A refused attempt costs no vendor request and no budget, so a locked or
      // refused key is skipped without being charged.
      const verdict = credential.budget.tryConsume();
      if (!verdict.allowed) {
        refusals.push({
          index,
          credential,
          verdict,
          exhausted: isCounterRefusal(verdict.reason),
        });
        continue;
      }
      if (!credential.budget.acquireAccount(this.streamId)) {
        // Unreachable single-threaded, but never connect with an unheld seat.
        locked.push(index);
        continue;
      }
      return { ok: true, index, credential, verdict };
    }
    return { ok: false, refusals, locked };
  }

  // --- Sticky pin ------------------------------------------------------------
  // The pin is the whole point: while it is younger than 24 h and the key still
  // has day capacity, the stream signs with that key and nothing else. A time
  // wait, a 429 or a transient failure makes it *wait* (the ladder below); it
  // does not become a reason to look like a different client.
  _resolveSelection() {
    const now = this._clock();
    const pin = this._stickiness.get(this.streamId);
    if (!pin) {
      // First attempt: pin whatever the capacity-balanced ranking chose.
      const selection = this._selectCredential();
      if (selection.ok) {
        this._stickiness.pin(this.streamId, selection.credential.id);
        log.info(
          `[Ingest] Stream ${this.streamId} pinned to Euler key ${selection.credential.id} ` +
            `for ${Math.round(PIN_TTL_MS / 3_600_000)} h.`
        );
      }
      return selection;
    }
    const index = this._credentials.findIndex((credential) => credential.id === pin.key_id);
    if (index < 0) {
      // The pinned key left the pool (removed from env). Not exhaustion: the
      // credential was retired. Re-pin to the best remaining key.
      const selection = this._selectCredential();
      if (selection.ok) {
        this._stickiness.rotate(this.streamId, {
          from: pin.key_id,
          to: selection.credential.id,
          reason: 'retired',
        });
        log.info(
          `[Ingest] Stream ${this.streamId} re-pinned ${pin.key_id} -> ` +
            `${selection.credential.id} (pinned key retired from the pool).`
        );
      }
      return selection;
    }
    const credential = this._credentials[index];
    const snapshot = this._safeSnapshot(credential);
    const ageMs = now - (Number.isFinite(pin.pinned_at) ? pin.pinned_at : 0);
    const fresh = ageMs >= 0 && ageMs < PIN_TTL_MS;
    if (snapshot.remaining_day > 0) {
      // Still has day capacity: stay. A pin older than 24 h is simply renewed
      // (pinned_at reset, no switch recorded) rather than sent back through the
      // ranking -- the least churn is the whole point.
      if (!fresh) {
        this._stickiness.pin(this.streamId, pin.key_id);
        log.info(
          `[Ingest] Stream ${this.streamId} renewed its Euler key pin ` +
            `${pin.key_id} for another ${Math.round(PIN_TTL_MS / 3_600_000)} h.`
        );
      }
      return this._tryPinned(index, credential);
    }
    // The pinned counter is spent: one rotation, guarded.
    return this._rotateFromPin(pin, index, credential, null, 'exhausted');
  }

  _safeSnapshot(credential) {
    try {
      const snapshot = credential.budget.status();
      const remaining = Number(snapshot.remaining_day);
      // Infinity is a legitimate cap (tests use it), so only NaN/negative is
      // "unknown" -- and unknown must not retire a key.
      return { remaining_day: Number.isNaN(remaining) ? 1 : Math.max(0, remaining) };
    } catch (err) {
      // An unreadable counter must not remove the key: let tryConsume decide.
      return { remaining_day: 1 };
    }
  }

  // The hard pin: try the pinned key and only the pinned key. A refusal is a
  // wait (state 'waiting'), never a rotation -- that is the behaviour change.
  _tryPinned(index, credential) {
    // One connection per credential file: a seat held by another stream is a
    // refusal *before* any charge, so a locked key spends no attempt.
    const owner = credential.budget.accountOwner();
    if (owner && owner !== this.streamId) {
      return this._rotateFromPin({ key_id: credential.id }, index, credential, null, 'locked');
    }
    const verdict = credential.budget.tryConsume();
    if (!verdict.allowed) {
      const exhausted = isCounterRefusal(verdict.reason);
      if (exhausted) {
        // remaining_day looked positive but the counter refused: treat as spent.
        return this._rotateFromPin({ key_id: credential.id }, index, credential, verdict, 'exhausted');
      }
      return {
        ok: false,
        refusals: [{ index, credential, verdict, exhausted: false }],
        locked: [],
        pinnedOnly: true,
      };
    }
    if (!credential.budget.acquireAccount(this.streamId)) {
      // Unreachable single-threaded, but never connect with an unheld seat.
      return { ok: false, refusals: [], locked: [index], pinnedOnly: true };
    }
    return { ok: true, index, credential, verdict };
  }

  // Rotate away from the pinned key, through the abuse guards. Exhaustion
  // overrides the 5-minute cooldown (otherwise a stream dies on a spent key);
  // the switch ceiling binds even then, because churn is what looks automated.
  _rotateFromPin(pin, fromIndex, credential, verdict, reason) {
    const now = this._clock();
    const switches = this._stickiness.switchesToday(this.streamId, now);
    if (switches >= MAX_SWITCHES_PER_DAY) {
      return this._refuseRotation(fromIndex, credential, verdict, reason, 'switch_cap_reached');
    }
    const last = this._stickiness.lastSwitchAt(this.streamId);
    const withinCooldown = last !== null && now - last < SWITCH_COOLDOWN_MS;
    if (reason !== 'exhausted' && withinCooldown) {
      return this._refuseRotation(fromIndex, credential, verdict, reason, 'switch_cooldown');
    }
    const selection = this._selectCredential(fromIndex);
    if (!selection.ok) {
      // Nothing else can serve an attempt: report the pool as it is. A locked
      // key is reported as account-in-use, not as a spent budget.
      if (reason === 'locked') {
        return { ok: false, refusals: [], locked: [fromIndex], pinnedOnly: true };
      }
      if (!verdict) {
        const refused = credential.budget.tryConsume();
        return {
          ok: false,
          refusals: [{ index: fromIndex, credential, verdict: refused, exhausted: isCounterRefusal(refused.reason) }],
          locked: [],
          pinnedOnly: true,
        };
      }
      return {
        ok: false,
        refusals: [{ index: fromIndex, credential, verdict, exhausted: isCounterRefusal(verdict && verdict.reason) }],
        locked: reason === 'locked' ? [fromIndex] : [],
        pinnedOnly: true,
      };
    }
    this._stickiness.rotate(this.streamId, {
      from: pin.key_id,
      to: selection.credential.id,
      reason,
    });
    log.info(
      `[Ingest] Stream ${this.streamId} rotated ${pin.key_id} -> ` +
        `${selection.credential.id} (${reason}); the new key is pinned.`
    );
    return selection;
  }

  // A rotation was needed but a guard said no. Stay on the pinned key, say why
  // in the log, and retry on a spacing that cannot become a connect storm.
  _refuseRotation(fromIndex, credential, verdict, reason, block) {
    const now = this._clock();
    const exhausted = isCounterRefusal(verdict && verdict.reason) || reason === 'exhausted';
    const ms = exhausted ? LADDER_TOP_MS : SWITCH_COOLDOWN_MS;
    this._accountInUse = reason === 'locked'
      ? (credential.budget.accountOwner() || 'another stream')
      : null;
    this._budgetExhausted = exhausted;
    this._waitUntil = exhausted ? 0 : now + ms;
    this._lastError = reason === 'locked'
      ? `account in use by stream ${this._accountInUse}`
      : exhausted
        ? 'the pinned key is counter-exhausted and the switch guard refused'
        : `key switch refused: ${block}`;
    log.warn(
      `[Ingest] Stream ${this.streamId} stays on Euler key ${credential.id}: ` +
        `${block}${reason === 'locked' ? ', key held by another stream' : ''}` +
        `${exhausted ? ', and its day counter is spent' : ''}. ` +
        `Retrying in ~${Math.round(ms / 60_000)} min.`
    );
    this._scheduleReconnect(ms, exhausted ? 'budget_exhausted' : block);
    return { ok: false, handled: true };
  }

  // A new attempt replaces one whose connect() never settled (a scheduled
  // reconnect fired while the old promise was still pending). That attempt is
  // abandoned: refund the charge it made -- it produced nothing and spent no
  // vendor request -- and mark it, so its late settlement is ignored and cannot
  // refund a second time.
  _supersedeInFlightAttempt() {
    const prior = this._activeAttempt;
    if (!prior) return;
    this._activeAttempt = null;
    if (prior.settled) return;
    prior.settled = true;
    prior.superseded = true;
    if (prior.attemptId && prior.budget) prior.budget.refund(prior.attemptId);
  }

  // The chosen key is sticky: this pointer is what `signApiKey` and every
  // failure handler (`deferFor`, `releaseAccount`) act on until the next attempt.
  _activateCredential(selection) {
    this._credentialIndex = selection.index;
    this.eulerApiKey = selection.credential.key;
    this.attemptBudget = selection.credential.budget;
    if (this._keyId !== selection.credential.id) {
      this._keyId = selection.credential.id;
      log.info(
        `[Ingest] Stream ${this.streamId} rotated to Euler key ${selection.credential.id} ` +
          `(${selection.index + 1}/${this._credentials.length}).`
      );
    }
  }

  // A connect attempt that ended in a failure classification spent a vendor
  // request (or was refused by the room) without producing a connection. That
  // is the waste `attempts_wasted` makes visible; a socket that connected and
  // later dropped is not counted, because it did produce a connection.
  _recordWastedAttempt(classification) {
    const at = this._clock();
    this._failureLog.push({ at, class: classification || 'unknown' });
    const cutoff = at - WASTED_WINDOW_MS;
    while (this._failureLog.length && this._failureLog[0].at < cutoff) {
      this._failureLog.shift();
    }
  }

  // A device handshake refusal. Deliberately NOT routed through
  // `_recordWastedAttempt`: it spends no vendor request (the upgrade is refused
  // before the signed fetch) and the operator cannot influence it, so it must
  // not inflate the "wasted attempts" picture of the paid budget. It gets its own
  // trailing 24 h counter instead, so it stays visible.
  _recordDeviceBlocked() {
    const at = this._clock();
    this._deviceBlockedLog.push(at);
    const cutoff = at - WASTED_WINDOW_MS;
    while (this._deviceBlockedLog.length && this._deviceBlockedLog[0] < cutoff) {
      this._deviceBlockedLog.shift();
    }
  }

  _deviceBlockedToday() {
    const cutoff = this._clock() - WASTED_WINDOW_MS;
    let count = 0;
    for (const at of this._deviceBlockedLog) {
      if (at >= cutoff) count += 1;
    }
    return count;
  }

  _wastedAttempts() {
    const cutoff = this._clock() - WASTED_WINDOW_MS;
    const byClass = {};
    let total = 0;
    for (const entry of this._failureLog) {
      if (entry.at < cutoff) continue;
      total += 1;
      byClass[entry.class] = (byClass[entry.class] || 0) + 1;
    }
    return { total, byClass };
  }

  _reportPoolCooldown(remainingMs) {
    const minutes = Math.max(1, Math.ceil(remainingMs / 60_000));
    this._accountInUse = null;
    this._budgetExhausted = false;
    this._waitUntil = this._clock() + remainingMs;
    this._lastError = `pool cooled down after every key was throttled; ${minutes} min left`;
    this._scheduleReconnect(remainingMs, 'pool_cooled_down');
  }

  _reportPoolGate(gate) {
    const now = this._clock();
    const ms = Math.max(Number(gate.retryAfterMs) || 0, 1_000);
    this._accountInUse = null;
    this._budgetExhausted = false;
    this._waitUntil = now + ms;
    this._lastError = `pool attempt ceiling reached (${gate.attempts_hour}/${gate.ceiling} in the last hour)`;
    log.warn(
      `[Ingest] Stream ${this.streamId} refused: the pool has spent ` +
        `${gate.attempts_hour}/${gate.ceiling} connect attempts in the last hour. ` +
        `Next attempt possible in ~${Math.ceil(ms / 60_000)} min.`
    );
    this._scheduleReconnect(ms, 'pool_ceiling');
  }

  _reportNoCredential(selection) {
    const now = this._clock();
    if (!selection.refusals.length) {
      // Every usable key is held by another stream. One connection per
      // credential; wait for the seat rather than open a duplicate socket.
      const owner = selection.locked.length
        ? this._credentials[selection.locked[0]].budget.accountOwner()
        : null;
      this._accountInUse = owner || 'another stream';
      this._budgetExhausted = false;
      this._waitUntil = 0;
      this._lastError = `account in use by stream ${this._accountInUse}`;
      log.warn(
        `[Ingest] Not connecting @${this.streamerHandle}: every key is already held ` +
          `(stream ${this._accountInUse}). One connection per key; retrying in ` +
          `${Math.round(ACCOUNT_IN_USE_RECHECK_MS / 1000)}s.`
      );
      this._scheduleReconnect(ACCOUNT_IN_USE_RECHECK_MS, 'account_in_use');
      return;
    }
    this._accountInUse = null;
    const refusals = selection.refusals.map((refusal) => {
      const snapshot = refusal.credential.budget.status();
      const retryAfterMs = Math.max(Number(refusal.verdict.retryAfterMs) || 0, 0);
      return {
        ...refusal,
        snapshot,
        // The earliest moment this key could grant an attempt: a recorded wait
        // if there is one, otherwise the end of the spent window.
        until: Math.max(snapshot.next_allowed_at || 0, now + retryAfterMs, now + 1_000),
      };
    });
    // Exhaustion needs every key spent. One key in a time wait still means
    // "waiting", not "Budget spent".
    const exhausted =
      refusals.length === this._credentials.length &&
      refusals.every((refusal) => refusal.exhausted);
    const earliest = Math.min(...refusals.map((refusal) => refusal.until));
    const waitMs = Math.max(earliest - now, 1_000);
    const first = refusals[0];
    this._budgetExhausted = exhausted;
    this._waitUntil = exhausted ? 0 : earliest;
    this._lastError = exhausted
      ? first.verdict.reason
      : 'waiting until the next attempt is allowed';
    const ids = refusals
      .map((refusal) => `${refusal.credential.id} ${refusal.snapshot.used}/${refusal.snapshot.cap}`)
      .join(', ');
    const detail = exhausted
      ? 'every key is counter-exhausted; raise TIKBOX_ATTEMPT_CAP or add a key.'
      : 'a wait, not a spent budget; no counter is at zero.';
    const minutes = Math.ceil(waitMs / 60000);
    log.warn(
      `[Ingest] Connect-attempt budget refused on ${refusals.length} of ` +
        `${this._credentials.length} key(s) ` +
        `(${ids}). Not connecting to @${this.streamerHandle}. Next attempt possible in ` +
        `~${minutes} min: ${detail}`
    );
    this._scheduleReconnect(waitMs, exhausted ? 'budget_exhausted' : 'waiting');
  }

  credentialBudgets() {
    return this._credentials.map((credential) => credential.budget);
  }

  // Keys with capacity left and no wait in force. A key held by another stream
  // still counts: it is available to that stream, and the lock is not capacity.
  _keysAvailable() {
    const now = this._clock();
    let available = 0;
    for (const { budget } of this._credentials) {
      const snapshot = budget.status();
      const waiting = snapshot.next_allowed_at && snapshot.next_allowed_at > now;
      if (
        !waiting &&
        snapshot.remaining_minute > 0 &&
        snapshot.remaining_hour > 0 &&
        snapshot.remaining_day > 0
      ) {
        available += 1;
      }
    }
    return available;
  }

  // Every credential is in a server-asked wait at the same time. Only used to
  // distinguish an IP-level block from one throttled key.
  _allKeysParked() {
    const now = this._clock();
    return this._credentials.every(({ budget }) => {
      try {
        const snapshot = budget.status();
        return Boolean(snapshot.next_allowed_at && snapshot.next_allowed_at > now);
      } catch (err) {
        return false;
      }
    });
  }

  initTikTokConnection() {
    if (this._stopped) return;
    // Before ranking keys, give back a charge from an attempt that never
    // settled (see _supersedeInFlightAttempt).
    this._supersedeInFlightAttempt();
    // A cooled-down pool is not poked at all: every key being parked at once is
    // an IP-level block, and retrying it is how a suspension happens.
    const now = this._clock();
    const cooledMs = this._pool.cooledDownRemaining(now);
    if (cooledMs > 0) {
      this._reportPoolCooldown(cooledMs);
      return;
    }
    // Rotation happens here, between attempts, never mid-connection: the key a
    // stream connects with stays with that connection for its life, because
    // `signApiKey` is read once below and `this.attemptBudget` then points at
    // that key's counters until the next attempt.
    const selection = this._resolveSelection();
    if (!selection || selection.handled) return;
    if (!selection.ok) {
      this._reportNoCredential(selection);
      return;
    }
    // The pool ceiling is independent of every per-key cap, so three keys
    // cannot triple the request rate. A refused attempt costs nothing: give
    // back the charge the selection just made and let go of the account seat.
    const gate = this._pool.tryConsume(now);
    if (!gate.allowed) {
      if (selection.verdict.attempt_id) selection.credential.budget.refund(selection.verdict.attempt_id);
      selection.credential.budget.releaseAccount(this.streamId);
      this._reportPoolGate(gate);
      return;
    }
    this._activateCredential(selection);
    const attempt = {
      attemptId: selection.verdict.attempt_id,
      budget: selection.credential.budget,
      settled: false,
      superseded: false,
    };
    this._activeAttempt = attempt;
    const budget = selection.verdict;
    this._accountInUse = null;
    this._budgetExhausted = false;
    this._waitUntil = 0;
    log.info(
      `[Ingest] Initializing TikTok Live connector for @${this.streamerHandle} ` +
        `(key ${selection.credential.id}, connect attempt ${budget.used}/${budget.cap}, ` +
        `${budget.remaining} left today)...`
    );

    // v2.5.0 reads the Euler key from `signApiKey` (or the SIGN_API_KEY env
    // var). The v1.x `clientParams.apiKey` option is silently ignored by
    // v2.5.0, so it is gone. `enableWebsocketUpgrade` and
    // `requestPollingIntervalMs` were also v1.x options and are dead here.
    //
    // `enableExtendedGiftInfo` stays at the library default (false). Setting
    // it true fetches webcast/gift/list/ through Euler's generic signer
    // (/tiktok/sign_url), which is a Business-plan endpoint, and is the one
    // thing that made this daemon fail to connect. The WebSocket connect uses
    // Euler's free Community tier.
    //
    // Gift name/cost do NOT arrive through this flag or through the event
    // object: v3 `WebcastGiftMessage` has no `giftDetails` at all (that field
    // exists only in tiktok-live-proto v1/v2), and the legacy simplifier
    // overwrites `message.gift` with a four-field stub. They are recovered from
    // the message's own payload instead, which needs no paid endpoint: see the
    // `decodedData` listener below.
    const connectionOptions = {
      processInitialData: false
    };
    if (this.eulerApiKey) {
      connectionOptions.signApiKey = this.eulerApiKey;
    }

    // A new connection object re-receives the CURRENT roster on subscribe.
    // Forgetting the msgIds is right (a new socket can legitimately redeliver
    // one), forgetting the rosters is not: it would turn that replay into a
    // second cohost_start. reset() clears exactly the msgId memory.
    this._linkTracker.reset();
    this.tiktokLive = new this.WebcastPushConnection(this.streamerHandle, connectionOptions);

    // Chat event
    this.tiktokLive.on('chat', (data) => {
      this._noteEvent();
      // tiktok-live-connector@2.5.0 decodes proto v3, where the chat text is
      // `WebcastChatMessage.content` (field 3). `comment` is the v1 name and
      // does not exist on a v3 message, so reading it here drops every line.
      // Keep `comment` as a fallback for any path that still emits v1 shapes.
      const rawText = data.content !== undefined ? data.content : data.comment;
      // A text-less `WebcastChatMessage` must not leave `text` undefined: the
      // frame is JSON-serialized by the backend socket, and `JSON.stringify`
      // drops undefined values, which removes `comment` and `is_command` from
      // the row entirely. Always emit a string, and count the case so it is
      // visible rather than silent. Empty strings count too: they are the same
      // thing to a translator, and the production DB already holds a few.
      const hasText = typeof rawText === 'string' && rawText.length > 0;
      if (!hasText) this._chatWithoutText += 1;
      const text = hasText ? rawText : '';
      const isCmd = text.startsWith('!');
      let command = null;
      let commandArgs = null;
      if (isCmd) {
        const parts = text.slice(1).split(' ');
        command = parts[0].toLowerCase();
        commandArgs = parts.slice(1).join(' ');
      }

      const normalized = {
        event_type: 'chat',
        timestamp: this._eventTimestamp(data),
        user_id: data.userId || data.uniqueId,
        username: data.uniqueId,
        display_name: data.nickname || data.uniqueId,
        profile_picture_url: data.profilePictureUrl || null,
        data: {
          comment: text,
          is_command: isCmd,
          command: command,
          command_args: commandArgs,
          // follow_role: 0 = none, 1 = follower, 2 = mutual friend.
          // follow_status: the upstream followInfo.followStatus, passed through.
          // For both, absent or 0 means unknown, not "not following": these are
          // display badges and no behaviour may gate on them.
          follow_role: data.followRole ?? 0,
          follow_status: (data.followInfo && data.followInfo.followStatus) ?? 0
        },
        is_simulated: false
      };
      this.sendToBackend(normalized);
    });

    // Emote / sticker message. `WebcastEmoteChatMessage` carries no text field at
    // all (`emoteList` instead), so the vendored shim emits it as `emote`, not
    // `chat` (vendor/tiktok-live-connector-legacy.mjs:313-314), and the shim has
    // already flattened `emoteList` onto `emotes` as
    // `[{ emoteId, emoteImageUrl }]`. Nothing subscribed, so every emote vanished
    // silently. It is normalised into the chat shape so the existing pipeline,
    // schema and filters apply unchanged.
    this.tiktokLive.on('emote', (data) => {
      try {
        // Every field read that can fail happens before a counter moves, so a
        // throw cannot count the same degradation twice.
        const { emotes, comment, malformed, rejected } = this._buildEmotes(data);
        const frame = {
          event_type: 'chat',
          timestamp: this._eventTimestamp(data),
          user_id: data.userId || data.uniqueId,
          username: data.uniqueId,
          display_name: data.nickname || data.uniqueId,
          profile_picture_url: data.profilePictureUrl || null,
          data: {
            comment,
            emotes,
            is_command: false,
            emote_only: true,
          },
          is_simulated: false,
        };
        this._noteEvent();
        this._emoteEvents += 1;
        if (malformed) this._emoteMalformed += 1;
        this._emoteUrlRejected += rejected;
        this.sendToBackend(frame);
      } catch (err) {
        // Last resort: a payload whose own field access throws must still not
        // cost the batch (the vendor isolates per message; this mirrors it for
        // the handler itself). Emit the bare fallback and count the damage.
        this._emoteMalformed += 1;
        this._emoteEvents += 1;
        this.sendToBackend({
          event_type: 'chat',
          timestamp: Date.now() / 1000,
          user_id: null,
          username: null,
          display_name: null,
          profile_picture_url: null,
          data: {
            comment: '[emote]',
            emotes: [],
            is_command: false,
            emote_only: true,
          },
          is_simulated: false,
        });
      }
    });

    // Co-host and guest-box transitions. The vendored shim emits the DECODED
    // proto object for these two methods (the simplifier strips the nested
    // roster); everything downstream of that is in link_events.js, which
    // returns zero or more normalized frames. Nothing here re-reads the room.
    this.tiktokLive.on('linkLayer', (raw) => this._handleLinkFrame(LINK_LAYER, raw));
    this.tiktokLive.on('linkMicLayout', (raw) => this._handleLinkFrame(LINK_MIC_LAYOUT, raw));

    // Per-connection map from the simplified gift object to the raw v3 message.
    // The library emits `decodedData(method, simplifiedObj, payload)` first and
    // the `gift` event with that same simplified object second
    // (node_modules/tiktok-live-connector/dist/legacy.js:184-208), so the entry
    // is always in place by the time the gift handler runs.
    const rawGiftMessages = new WeakMap();
    this.tiktokLive.on('decodedData', (method, simplified, payload) => {
      this._noteEvent();
      if (method !== 'WebcastGiftMessage' || !simplified || !payload) return;
      try {
        rawGiftMessages.set(simplified, WebcastGiftMessage.decode(payload));
      } catch (err) {
        // The payload itself is what a live message carries, so a decode
        // failure here is a schema drift, not a reason to drop the gift.
        log.warn('[Ingest] Could not decode gift payload; name/count sent as unknown:', err && err.message);
      }
    });

    // Gift event.
    //
    // What the legacy simplifier leaves on the event (dist/legacy.js:47-72):
    // giftId, groupId, repeatCount, comboCount, repeatEnd (coerced to boolean)
    // and msgId (flattened out of `common`). It also REPLACES `message.gift`
    // with {gift_id, repeat_count, repeat_end, gift_type}, where gift_type is
    // read from `giftDetails?.giftType` — a field proto v3 does not define, so
    // it is always undefined and the real v3 `gift` struct is lost. There is no
    // giftName/diamondCount/giftType on the event at all; those are recovered
    // from the raw payload above.
    this.tiktokLive.on('gift', (data) => {
      this._noteEvent();
      const raw = rawGiftMessages.get(data) || null;
      const gift = raw && raw.gift;
      // `?? null` and not `|| 0`: an unreadable diamond count is unknown, and 0
      // would let the backend price the gift as free.
      const diamondCount = gift && Number.isFinite(gift.diamondCount) ? gift.diamondCount : null;
      const repeatCount = data.repeatCount || 1;
      const repeatEnd = data.repeatEnd !== undefined ? data.repeatEnd : true;
      const icon = (gift && ((gift.icon && gift.icon.url) || (gift.image && gift.image.url))) || [];

      const normalized = {
        event_type: 'gift',
        timestamp: this._eventTimestamp(data),
        user_id: data.userId || data.uniqueId,
        username: data.uniqueId,
        display_name: data.nickname || data.uniqueId,
        profile_picture_url: data.profilePictureUrl || null,
        ...giftRecipient(raw, data),
        data: {
          gift_id: Number.parseInt(data.giftId, 10) || 0,
          gift_name: (gift && gift.name) || `Gift #${data.giftId || 0}`,
          diamond_count: diamondCount,
          repeat_count: repeatCount,
          combo_count: (raw && raw.comboCount) || repeatCount,
          repeat_end: repeatEnd,
          // v3 streak id (`WebcastGiftMessage.groupId`): unique per combo, so
          // combo accounting can be keyed on it exactly instead of inferring
          // streak boundaries from counts.
          group_id: data.groupId || null,
          // Per-message id, flattened out of `common`: the exact dedupe handle.
          msg_id: data.msgId || null,
          // Derived from fields that exist: a streak is either still open
          // (repeatEnd false) or has already been counted more than once.
          is_streak: !repeatEnd || repeatCount > 1,
          icon_url: icon[0] || null,
          follow_role: data.followRole ?? 0,
          follow_status: (data.followInfo && data.followInfo.followStatus) ?? 0
        },
        is_simulated: false
      };
      this.sendToBackend(normalized);
    });

    // Like event
    this.tiktokLive.on('like', (data) => {
      this._noteEvent();
      const normalized = {
        event_type: 'like',
        timestamp: this._eventTimestamp(data),
        user_id: data.userId || data.uniqueId,
        username: data.uniqueId,
        display_name: data.nickname || data.uniqueId,
        profile_picture_url: data.profilePictureUrl || null,
        data: {
          // tiktok-live-connector@2.5.0 decodes proto v3, where the increment
          // is `WebcastLikeMessage.count` (int32) and the cumulative room total
          // is `WebcastLikeMessage.total` (int64, string on the wire). The
          // README names `likeCount` / `totalLikeCount` come from a later
          // simplifier that has no `like` case in this build, so reading only
          // them stored 1 and 0 on every frame. Old names stay as fallbacks.
          like_count: likeIncrement(data),
          total_likes: likeRoomTotal(data),
          follow_role: data.followRole ?? 0,
          follow_status: (data.followInfo && data.followInfo.followStatus) ?? 0
        },
        is_simulated: false
      };
      this.sendToBackend(normalized);
    });

    // Follow event
    this.tiktokLive.on('follow', (data) => {
      this._noteEvent();
      const normalized = {
        event_type: 'follow',
        timestamp: this._eventTimestamp(data),
        user_id: data.userId || data.uniqueId,
        username: data.uniqueId,
        display_name: data.nickname || data.uniqueId,
        profile_picture_url: data.profilePictureUrl || null,
        data: { action: 'follow' },
        is_simulated: false
      };
      this.sendToBackend(normalized);
    });

    // Share event. Same `WebcastSocialMessage` source as follow; the shim
    // separates them on the display-text marker, so without this handler a
    // share would be classified upstream and then dropped here.
    this.tiktokLive.on('share', (data) => {
      this._noteEvent();
      const normalized = {
        event_type: 'share',
        timestamp: this._eventTimestamp(data),
        user_id: data.userId || data.uniqueId,
        username: data.uniqueId,
        display_name: data.nickname || data.uniqueId,
        profile_picture_url: data.profilePictureUrl || null,
        data: { action: 'share' },
        is_simulated: false
      };
      this.sendToBackend(normalized);
    });

    // Subscribe event
    this.tiktokLive.on('subscribe', (data) => {
      this._noteEvent();
      const normalized = {
        event_type: 'subscribe',
        timestamp: this._eventTimestamp(data),
        user_id: data.userId || data.uniqueId,
        username: data.uniqueId,
        display_name: data.nickname || data.uniqueId,
        profile_picture_url: data.profilePictureUrl || null,
        data: { tier: data.subMonth || 1, action: 'subscribe' },
        is_simulated: false
      };
      this.sendToBackend(normalized);
    });

    // Member frames: a viewer entering the room. `member` is deliberately
    // absent from the stored event types, so this path never writes an
    // `events` row. Each frame is tallied in `_memberProbe` (in-memory, shown
    // in getStatus()) *and* forwarded as one `arrival` frame so the backend can
    // persist the arrival-source vocabulary and answer queries over a window.
    this.tiktokLive.on('member', (data) => {
      try {
        this._recordMemberFrame(data);
        const arrival = this._memberArrivalFrame(data);
        if (arrival) this.sendToBackend(arrival);
      } catch (err) {
        // Never let one bad frame stop the next. The inner recorder already
        // counts malformed input; this is the last-resort guard.
        this._memberProbe.member_malformed += 1;
      }
    });

    // Social frames whose follow/share marker was absent or unknown. Counted
    // instead of guessed: a zero here means every social frame was classified,
    // not that nobody followed.
    this.tiktokLive.on('socialUnclassified', () => {
      this._socialUnclassified += 1;
    });

    // Concurrent viewer count. `WebcastRoomUserSeqMessage` arrives about every
    // 3 s on a live room and carries `total` (proto v3; v2 called it
    // viewerCount, same wire tag), `totalUser` (cumulative distinct users) and
    // `anonymous` (guests). The frame already rides this socket, so forwarding
    // it costs no connect budget -- but it is NOT an event: it goes out as its
    // own frame type so the backend stores it in stream_viewers instead of
    // writing one events row every 3 s forever.
    this.tiktokLive.on('roomUser', (data) => {
      const viewers = finiteCount(data && data.total);
      if (viewers === null) return; // no usable total: skip, never claim 0
      this._noteEvent();
      this.sendToBackend({
        type: 'viewers',
        viewers,
        // optional counts have no safe fallback either; the backend stores
        // NULL and the summary reports it as null.
        total_users: finiteCount(data && data.totalUser),
        anonymous: finiteCount(data && data.anonymous),
        // A viewer count is a live gauge, not a stored event: it is stamped
        // with the read clock on purpose.
        timestamp: Date.now() / 1000,
      });
    });

    // Connect
    this.tiktokLive.connect()
      .then((state) => {
        if (this._stopped) return;
        if (attempt.superseded) return; // a later attempt owns the socket now
        attempt.settled = true;
        if (this._activeAttempt === attempt) this._activeAttempt = null;
        this.isConnectedToTiktok = true;
        this._consecutiveFailures = 0;
        this._lastFailureClass = null;
        this._budgetExhausted = false;
        this._waitUntil = 0;
        this._lastError = null;
        // The library hands back the numeric room id here. This is the only
        // place it exists, so it is captured before anything else can fail and
        // rides the status frame to the backend (which persists it). A missing
        // field leaves the previous id in place rather than clearing it: the
        // last known room is still the right one for the last known stream.
        if (state && state.roomId !== undefined && state.roomId !== null) {
          this._roomId = String(state.roomId);
        }
        log.info(`[Ingest] Successfully connected to TikTok live stream for room: ${state.roomId}`);
      })
      .catch((err) => {
        if (this._stopped) return;
        // A superseded attempt already had its charge refunded by the attempt
        // that replaced it. Settling late must not touch the budget (a second
        // refund) or the state (it is not the live attempt).
        if (attempt.superseded) return;
        attempt.settled = true;
        if (this._activeAttempt === attempt) this._activeAttempt = null;
        this.isConnectedToTiktok = false;
        this._lastError = log.redactString(
          err && err.message ? err.message : String(err)
        );
        this._consecutiveFailures += 1;
        const classification = classifyConnectError(err);
        this._lastFailureClass = classification;
        const deviceBlocked = classification === 'device_blocked';
        // A device handshake refusal keeps its own counter instead of the
        // wasted-attempt log: it never reached the signed fetch, so nothing paid
        // for it and `attempts_wasted` must not claim otherwise.
        if (deviceBlocked) this._recordDeviceBlocked();
        else this._recordWastedAttempt(classification);
        // An offline room never reaches the signed fetch, so it spent no vendor
        // request: give the charge back. A refund is exactly-once, and a
        // connection is never refunded because this branch did not connect.
        // `device_blocked` is refused at the WebSocket upgrade, before the
        // signed request, so the daily attempt budget is untouched there too:
        // the operator cannot influence the anonymous device identity, and
        // charging a paid attempt for it would make a free failure look like
        // budget waste.
        if ((classification === 'not_live' || deviceBlocked) && attempt.attemptId) {
          attempt.budget.refund(attempt.attemptId);
        }
        // The socket never came up; let another stream row on this account take
        // the next attempt. The shared budget still spaces the attempts.
        this.attemptBudget.releaseAccount(this.streamId);
        const delayMs = computeBackoffDelayMs(
          this._consecutiveFailures,
          classification,
          serverWaitHint(err)
        );
        // Persist the wait on the shared budget: with two stream rows on one
        // account, the other connector must not retry in the gap either. A test
        // override is exempt from the ladder spacing (it only exists to make
        // retries deterministic) but never from a server-asked wait.
        // `device_blocked` is exempt: the refusal is per anonymous device
        // identity, not per key, so parking the shared key would stop another
        // stream for a reason that has nothing to do with it. This stream's own
        // wait is carried by `_waitUntil` below and reported as next_allowed_at.
        if ((!this._reconnectOverrideMs || classification === 'rate_limited') && !deviceBlocked) {
          this.attemptBudget.deferFor(delayMs);
        }
        if (deviceBlocked) {
          // Report the retry time even though no budget deferral was made: the
          // settings page renders "next attempt in Ns" from next_allowed_at.
          this._waitUntil = this._clock() + delayMs;
          // Drop the instance so the next attempt builds a fresh
          // WebcastPushConnection rather than reusing this one. In 2.5.0 that is
          // where the anonymous identity is minted: `getWebConfig()` gives each
          // instance a new `device_id` (`generateDeviceId()`) and a new
          // `WebcastCookieJar`, which is what fetches the `ttwid` cookie. So
          // recreating the object does regenerate the identity the server
          // refused. If a future library version hoists either the device id or
          // the cookie jar to module scope, this recreation stops helping and
          // the retry ladder alone is what remains.
          this.tiktokLive = null;
          log.warn(
            `[Ingest] DEVICE_BLOCKED (device handshake) — retrying in ` +
              `${Math.round(delayMs / 1000)}s with a fresh device id; ` +
              `not a key or account problem.`
          );
          this._scheduleReconnect(delayMs, classification);
          return;
        }
        // Every key throttled at once is the signature of an IP-level block.
        // Stop poking the signer from this host for 30 minutes; a single 429 on
        // one key is already parked above and needs nothing more.
        if (classification === 'rate_limited' && this._allKeysParked()) {
          const until = this._pool.coolDown(this._clock(), POOL_COOLDOWN_MS);
          this._poolCooledDownAt = this._clock();
          log.warn(
            `[Ingest] pool_cooled_down: every Euler key is throttled at once. No attempts ` +
              `from this host until ${new Date(until).toISOString()}. An all-key 429 is an ` +
              `IP-level block; hammering it is how an account is suspended.`
          );
        }
        log.warn(
          `[Ingest] Failed to connect to TikTok Live for @${this.streamerHandle} ` +
            `(${classification}, failure ${this._consecutiveFailures}): ${err.message}. ` +
            `Retrying in ${Math.round(delayMs / 1000)}s.`
        );
        this._scheduleReconnect(delayMs, classification);
      });

    this.tiktokLive.on('disconnected', (info) => {
      this.isConnectedToTiktok = false;
      this._consecutiveFailures += 1;
      this._lastError = 'disconnected from TikTok live';
      // The socket is gone, so another stream row on this account may take the
      // next attempt. The budget still serialises them.
      this.attemptBudget.releaseAccount(this.streamId);
      // The library emits { code, reason } for a close, but a caller or test may
      // pass a plain string. Classify from the disconnect text when it carries
      // one (TikTok puts a rate-limit/auth refusal there); otherwise fall back to
      // the class of the last connect rejection. Only with no evidence at all do
      // we assume the room simply went offline.
      const reasonText =
        typeof info === 'string' ? info : String((info && info.reason) || '');
      const classification = reasonText
        ? classifyConnectError(reasonText)
        : this._lastFailureClass || 'not_live';
      const delayMs = computeBackoffDelayMs(
        this._consecutiveFailures,
        classification,
        serverWaitHint(info)
      );
      if (classification === 'device_blocked') {
        // Same rule as a rejected upgrade: the wait belongs to this stream's
        // anonymous device identity, so the shared key is not parked, the
        // failure is not charged, and the instance is dropped so the next
        // attempt mints a new device id.
        this._recordDeviceBlocked();
        this._waitUntil = this._clock() + delayMs;
        this.tiktokLive = null;
        log.warn(
          `[Ingest] DEVICE_BLOCKED (device handshake) — retrying in ` +
            `${Math.round(delayMs / 1000)}s with a fresh device id; ` +
            `not a key or account problem.`
        );
        this._scheduleReconnect(delayMs, classification);
        return;
      }
      this.attemptBudget.deferFor(delayMs);
      log.warn(
        `[Ingest] TikTok Live disconnected (${classification}). Scheduling reconnect...`
      );
      this._scheduleReconnect(delayMs, classification);
    });

    this.tiktokLive.on('error', (err) => {
      log.error('[Ingest] TikTok Live error:', err);
    });
  }

  // ---- Co-host / guest-box events -----------------------------------------
  // One frame can describe several transitions (a roster diff can both start a
  // session and admit a guest), so the tracker returns a list. Each returned
  // event is stamped and sent exactly once, here.
  _handleLinkFrame(method, raw) {
    let events;
    try {
      events = this._linkTracker.handle(method, raw);
    } catch (err) {
      // The tracker already isolates malformed frames; this guards the guard so
      // a link frame can never cost the connection.
      log.warn('[Ingest] Link frame handler failed:', err && err.message);
      return;
    }
    this._emitLinkEvents(events);
    this._armLinkSettle();
  }

  // Emit whatever the tracker has settled (or is emitting immediately) and
  // stamp each row exactly once.
  _emitLinkEvents(events) {
    if (!events || !events.length) return;
    for (const event of events) {
      this._noteEvent();
      const { create_time: createTime, ...rest } = event;
      this.sendToBackend(
        Object.assign({}, rest, {
          timestamp: this._eventTimestamp({ createTime }),
          is_simulated: false,
        })
      );
    }
  }

  // Public so a test with an injected clock can advance time and drain, and so
  // the settle timer below has one entry point.
  flushLinkEvents() {
    if (this._stopped) return;
    let events;
    try {
      events = this._linkTracker.flush(this._clock());
    } catch (err) {
      log.warn('[Ingest] Link settle flush failed:', err && err.message);
      return;
    }
    this._emitLinkEvents(events);
    this._armLinkSettle();
  }

  // Arm one timer for the earliest pending roster change. Re-armed after every
  // frame and every flush; cleared when nothing is pending.
  _armLinkSettle() {
    if (this._linkSettleTimer) {
      clearTimeout(this._linkSettleTimer);
      this._linkSettleTimer = null;
    }
    if (this._stopped) return;
    const due = this._linkTracker.nextDueAt();
    if (due === null) return;
    const delay = Math.max(0, due - this._clock());
    this._linkSettleTimer = setTimeout(() => {
      this._linkSettleTimer = null;
      this.flushLinkEvents();
    }, delay);
    if (typeof this._linkSettleTimer.unref === 'function') this._linkSettleTimer.unref();
  }

  // Every TikTok event touches this. The last event time is published in the
  // status frame, and an event is the only thing that clears a suspect note
  // left by an absorbed library throw.
  _noteEvent() {
    this.lastEventAt = this._clock();
    if (this._suspect) {
      this._suspect = false;
      log.info(
        '[Ingest] An event arrived after an absorbed library throw; the connection is no longer suspect.'
      );
    }
  }

  // The event's own send time, or the read clock when the wire value is absent
  // or implausible. A fallback is counted so the status frame can show that the
  // stored times are this host's clock and not the message's.
  _eventTimestamp(data) {
    const { seconds, fallback } = eventTimestampSeconds(data);
    if (fallback) this._timestampFallbacks += 1;
    return seconds;
  }

  // ---- Member-frame measurement probe -------------------------------------
  // `member` frames are tallied only in memory over a rolling 24 h window.
  // Nothing here writes an event row; the probe exists to discover which
  // enter-source/type labels actually appear before any feature is built on
  // them. Every map is capped and every helper is total (never throws).

  _pruneMemberProbe(now) {
    const p = this._memberProbe;
    if (!p.window_start) {
      p.window_start = now;
      p.last_prune = now;
      return;
    }
    if (now - p.window_start >= MEMBER_WINDOW_MS) {
      // The whole window has elapsed with no recent frame: drop it and start
      // a fresh one. (Rolling eviction below keeps a continuously busy probe
      // bounded between resets.)
      p.member_frames = 0;
      p.by_enter_source.clear();
      p.by_enter_type.clear();
      p.by_client_enter_type.clear();
      p.distinct_users_by_source.clear();
      p.by_follow.clear();
      p.samples.clear();
      p.window_start = now;
      p.last_prune = now;
      return;
    }
    if (now - p.last_prune < MEMBER_PRUNE_INTERVAL_MS) return;
    p.last_prune = now;
    const cutoff = now - MEMBER_WINDOW_MS;
    for (const [key, entry] of p.by_enter_source) {
      if (entry.last_at < cutoff) {
        p.member_frames -= entry.count;
        p.by_enter_source.delete(key);
      }
    }
    if (p.member_frames < 0) p.member_frames = 0;
    for (const map of [p.by_enter_type, p.by_client_enter_type, p.by_follow]) {
      for (const [key, entry] of map) {
        if (entry.last_at < cutoff) map.delete(key);
      }
    }
    for (const [label, users] of p.distinct_users_by_source) {
      for (const [id, at] of users) {
        if (at < cutoff) users.delete(id);
      }
      if (!users.size) p.distinct_users_by_source.delete(label);
    }
    for (const [key, sample] of p.samples) {
      if (sample.last_seen < cutoff) p.samples.delete(key);
    }
  }

  // Absent -> "<none>", a string stays raw, anything else -> "<unknown>".
  // Proto3 decodes an unset string as "", which is indistinguishable from an
  // absent field on the wire, so it counts as absent too.
  _memberClientLabel(value) {
    if (value === undefined || value === null || value === '') return '<none>';
    return typeof value === 'string' ? value : '<unknown>';
  }

  // `enterType` is an int32 on the wire, so a finite number labels as itself.
  _memberTypeLabel(value) {
    if (value === undefined || value === null || value === '') return '<none>';
    if (typeof value === 'number' && Number.isFinite(value)) return String(value);
    if (typeof value === 'string') return value;
    return '<unknown>';
  }

  // Increment one label bucket, folding past `MEMBER_LABEL_MAX` into "<other>".
  // Returns the label the frame actually landed under.
  _memberBump(map, label, now) {
    let entry = map.get(label);
    if (!entry && map.size >= MEMBER_LABEL_MAX - 1) {
      label = '<other>';
      entry = map.get(label);
      if (!entry) {
        entry = { count: 0, last_at: now };
        map.set(label, entry);
      }
    } else if (!entry) {
      entry = { count: 0, last_at: now };
      map.set(label, entry);
    }
    entry.count += 1;
    entry.last_at = now;
    return label;
  }

  _memberAddUser(label, userId, now) {
    if (userId === undefined || userId === null || userId === '') return;
    const p = this._memberProbe;
    let users = p.distinct_users_by_source.get(label);
    if (!users && p.distinct_users_by_source.size >= MEMBER_LABEL_MAX - 1) {
      label = '<other>';
      users = p.distinct_users_by_source.get(label);
    }
    if (!users) {
      users = new Map();
      p.distinct_users_by_source.set(label, users);
    }
    const id = String(userId);
    if (!users.has(id) && users.size >= MEMBER_USERS_PER_SOURCE_MAX) return;
    users.set(id, now);
  }

  _memberFollowBucket(data) {
    const info = data && typeof data.followInfo === 'object' ? data.followInfo : null;
    let status = info && info.followStatus;
    if (status !== undefined && status !== null && status !== '') {
      const n = typeof status === 'number' ? status : Number(status);
      if (Number.isFinite(n)) return n >= 1 ? 'follower' : 'non_follower';
    }
    // Some payloads carry the relation directly instead of followStatus.
    const direct = data && (data.isFollowerOfAnchor ?? data.userIdentity?.isFollowerOfAnchor);
    if (typeof direct === 'boolean') return direct ? 'follower' : 'non_follower';
    return 'unknown';
  }

  _memberRecordSample(enterType, source, clientEnterType, now) {
    const p = this._memberProbe;
    const key = `${enterType}\u0000${source}\u0000${clientEnterType}`;
    const existing = p.samples.get(key);
    if (existing) {
      existing.count += 1;
      existing.last_seen = now;
      return;
    }
    if (p.samples.size < MEMBER_SAMPLE_MAX - 1) {
      p.samples.set(key, {
        enter_type: enterType,
        client_enter_source: source,
        client_enter_type: clientEnterType,
        first_seen: now,
        last_seen: now,
        count: 1,
      });
      return;
    }
    let other = p.samples.get('\u0000<other>');
    if (!other) {
      other = {
        enter_type: '<other>',
        client_enter_source: '<other>',
        client_enter_type: '<other>',
        first_seen: now,
        last_seen: now,
        count: 0,
      };
      p.samples.set('\u0000<other>', other);
    }
    // Each distinct triple past the cap is one overflow occurrence.
    other.count += 1;
    other.last_seen = now;
  }

  // Viewer identity for the distinct-user counts. Observed member frames carry
  // no reliable top-level `userId`, which is why `distinct_users_by_source` was
  // exporting `{}` despite ~47 frames: every frame keyed on `undefined` and was
  // dropped. So the id is taken from the widest set of fields first and, when
  // none is present, the username is used as the key (prefixed `name:` so it
  // can never collide with a numeric id).
  _memberIdentity(data) {
    const user = data && typeof data.user === 'object' && data.user ? data.user : null;
    const idRaw =
      (data && data.userId) ||
      (user && (user.idStr || user.id)) ||
      (data && data.uniqueId);
    const userId =
      idRaw === undefined || idRaw === null || idRaw === '' ? null : String(idRaw);
    const nameRaw =
      (data && data.uniqueId) || (user && (user.uniqueId || user.displayId)) || null;
    const username = nameRaw ? String(nameRaw) : null;
    return { user_id: userId, username, key: userId ? userId : username ? `name:${username}` : null };
  }

  // One durable `arrival` frame per member message. `source` stays the raw wire
  // string and is `null` when absent: the vocabulary is the point, so nothing is
  // ever invented. `is_follower` reuses the probe's bucket mapping
  // (true/false/null). A frame that is not an object yields null and the
  // recorder has already counted it malformed.
  _memberArrivalFrame(data) {
    if (!data || typeof data !== 'object') return null;
    const sourceRaw = data.clientEnterSource;
    const clientRaw = data.clientEnterType;
    const bucket = this._memberFollowBucket(data);
    const identity = this._memberIdentity(data);
    return {
      type: 'arrival',
      source: typeof sourceRaw === 'string' && sourceRaw !== '' ? sourceRaw : null,
      client_type: typeof clientRaw === 'string' && clientRaw !== '' ? clientRaw : null,
      user_id: identity.user_id,
      username: identity.username,
      is_follower: bucket === 'follower' ? true : bucket === 'non_follower' ? false : null,
      timestamp: this._eventTimestamp(data),
    };
  }

  // Total by construction: a malformed frame is counted and skipped, never
  // thrown, so the next frame still processes.
  _recordMemberFrame(data) {
    const p = this._memberProbe;
    const now = this._clock();
    this._pruneMemberProbe(now);
    if (!data || typeof data !== 'object') {
      p.member_malformed += 1;
      return;
    }
    p.member_frames += 1;
    const sourceLabel = this._memberBump(
      p.by_enter_source,
      this._memberClientLabel(data.clientEnterSource),
      now
    );
    this._memberBump(p.by_enter_type, this._memberTypeLabel(data.enterType), now);
    this._memberBump(
      p.by_client_enter_type,
      this._memberClientLabel(data.clientEnterType),
      now
    );
    this._memberAddUser(sourceLabel, this._memberIdentity(data).key, now);
    this._memberBump(p.by_follow, this._memberFollowBucket(data), now);
    this._memberRecordSample(
      this._memberTypeLabel(data.enterType),
      this._memberClientLabel(data.clientEnterSource),
      this._memberClientLabel(data.clientEnterType),
      now
    );
  }

  _memberProbeStatus() {
    const p = this._memberProbe;
    const countsToObject = (map) =>
      Object.fromEntries([...map].map(([key, entry]) => [key, entry.count]));
    const distinct = {};
    for (const [label, users] of p.distinct_users_by_source) {
      distinct[label] = users.size;
    }
    const followers = { follower: 0, non_follower: 0, unknown: 0 };
    for (const [label, entry] of p.by_follow) {
      if (label in followers) followers[label] = entry.count;
    }
    return {
      window_start: p.window_start || null,
      window_ms: MEMBER_WINDOW_MS,
      member_frames: p.member_frames,
      member_malformed: p.member_malformed,
      by_enter_source: countsToObject(p.by_enter_source),
      by_enter_type: countsToObject(p.by_enter_type),
      by_client_enter_type: countsToObject(p.by_client_enter_type),
      distinct_users_by_source: distinct,
      followers_vs_not: followers,
      sample_log: [...p.samples.values()]
        .sort((a, b) => a.first_seen - b.first_seen)
        .slice(0, MEMBER_SAMPLE_MAX)
        .map((entry) => ({ ...entry })),
    };
  }

  // Turns the shim's flattened `emotes` list into the stored shape and a plain
  // text label. `EmoteModel` has no name field (emoteId, image, uuid, emoteType,
  // createTime, …), so the label names the id: `[emote 1234]`. The shim already
  // picked `image.urlList[0]`, the only URL it surfaces. A missing list, a bad
  // entry, an image-less emote or a refused URL degrades to no entry and the
  // `[emote]` label instead of throwing.
  _buildEmotes(data) {
    const list = data && Array.isArray(data.emotes) ? data.emotes : null;
    const emotes = [];
    const labels = [];
    let rejected = 0;
    if (list) {
      for (const item of list) {
        if (!item || typeof item !== 'object') continue;
        const id =
          item.emoteId === undefined || item.emoteId === null
            ? ''
            : String(item.emoteId).trim();
        if (id) labels.push(`[emote ${id}]`);
        const offered =
          item.emoteImageUrl !== undefined && item.emoteImageUrl !== null;
        const url = sanitiseEmoteUrl(item.emoteImageUrl);
        if (offered && url === null) rejected += 1;
        if (id && url) emotes.push({ id, url });
      }
    }
    return {
      emotes,
      comment: labels.length ? labels.join(' ') : '[emote]',
      malformed: emotes.length === 0,
      rejected,
    };
  }

  // Called by the CrashGuard subscription for every throw it absorbed. This is
  // accounting only: a counter plus a suspect note in the status frame. Silence
  // after a throw is NOT evidence of a dead socket -- a live room can send
  // nothing for minutes -- and reconnecting on a timer spent 48 of 100 paid
  // sign attempts by 04:12 on a real stream. The library's own `disconnected`
  // event is the authoritative dead-socket signal, and that path is already
  // budget-gated.
  noteCaughtLibraryError() {
    if (this._stopped || !this.tiktokLive) return;
    this.absorbedThrows += 1;
    this._suspect = true;
    log.warn(
      `[Ingest] Absorbed a library throw on stream ${this.streamId} ` +
        `(${this.absorbedThrows} absorbed); connection kept, no reconnect scheduled.`
    );
  }

  // The teardown escape hatch: the only reconnect this connector initiates
  // without the library reporting a dead socket. It is never called on a timer.
  // Floored at one per 15 minutes per stream, and the reconnect re-enters
  // initTikTokConnection, where the persisted AttemptBudget.tryConsume is the
  // hard gate -- so even a future buggy caller cannot spend the signer.
  // Returns true only when a teardown actually happened.
  requestTeardownReconnect(reason = 'teardown') {
    if (this._stopped) return false;
    const at = this._clock();
    if (
      this._lastTeardownReconnectAt !== null &&
      at - this._lastTeardownReconnectAt < TEARDOWN_RECONNECT_FLOOR_MS
    ) {
      const waitMin = Math.ceil(
        (TEARDOWN_RECONNECT_FLOOR_MS - (at - this._lastTeardownReconnectAt)) / 60_000
      );
      log.warn(
        `[Ingest] Refusing teardown reconnect (${reason}) on stream ${this.streamId}: ` +
          `one per ${Math.round(TEARDOWN_RECONNECT_FLOOR_MS / 60_000)} min per stream, ` +
          `~${waitMin} min left.`
      );
      return false;
    }
    if (!this.tiktokLive || !this.isConnectedToTiktok) return false;
    this._lastTeardownReconnectAt = at;
    this.isConnectedToTiktok = false;
    this._suspect = false;
    if (typeof this.tiktokLive.disconnect === 'function') {
      try {
        this.tiktokLive.disconnect();
      } catch (err) {
        // The connection is already unusable; nothing to release.
      }
    }
    this.tiktokLive = null;
    this._consecutiveFailures += 1;
    this._lastFailureClass = 'unknown';
    const delayMs = computeBackoffDelayMs(this._consecutiveFailures, 'unknown');
    this._scheduleReconnect(delayMs, 'unknown');
    return true;
  }

  _scheduleReconnect(delayMs = this.reconnectIntervalMs, classification = 'unknown') {
    if (this._stopped) return;
    if (this._reconnectTimer) clearTimeout(this._reconnectTimer);
    // A fixed override exists for deterministic tests and manual tuning, so it
    // normally wins. But it must never shorten the wait the server asked for:
    // delayMs already carries that hint, so take the max instead of the
    // override alone for a rate-limited wait.
    let waitMs = delayMs;
    if (this._reconnectOverrideMs) {
      waitMs =
        classification === 'rate_limited'
          ? Math.max(this._reconnectOverrideMs, delayMs)
          : this._reconnectOverrideMs;
    }
    this._reconnectTimer = setTimeout(() => {
      this._reconnectTimer = null;
      this.initTikTokConnection();
    }, waitMs);
  }

  // Count and remaining budget, for health output and tests.
  getAttemptBudgetStatus() {
    return this.attemptBudget.status();
  }

  /**
   * Stop this stream without touching anything else.
   *
   * Clears the pending reconnect timer first: a timer that fires after stop
   * would resurrect the connector, and a reconciler that removed the stream
   * would never hear about it again.
   */
  stop() {
    this._stopped = true;
    // A promise that never settled still holds a charge for a connect that can
    // no longer happen; hand it back (exactly once, guarded in the budget).
    this._supersedeInFlightAttempt();
    if (this._reconnectTimer) {
      clearTimeout(this._reconnectTimer);
      this._reconnectTimer = null;
    }
    if (this._linkSettleTimer) {
      clearTimeout(this._linkSettleTimer);
      this._linkSettleTimer = null;
    }
    this._suspect = false;
    if (this._wsRetryTimer) {
      clearTimeout(this._wsRetryTimer);
      this._wsRetryTimer = null;
    }
    this.isConnectedToTiktok = false;
    if (this.tiktokLive && typeof this.tiktokLive.disconnect === 'function') {
      try {
        this.tiktokLive.disconnect();
      } catch (err) {
        // Already gone; nothing to release.
      }
    }
    this.tiktokLive = null;
    this.attemptBudget.releaseAccount(this.streamId);
    // A connector that owns its socket (single-connector mode) closes it; a
    // shared one must not, or it would cut every other stream off.
    if (!this.sharedSocket && this.wsClient) {
      try {
        this.wsClient.close();
      } catch (err) {
        // Already closed.
      }
      this.wsClient = null;
      this.isWsConnected = false;
    }
    log.info(`[Ingest] Connector for stream ${this.streamId} (@${this.streamerHandle}) stopped.`);
  }

  getStatus() {
    const budget = this.attemptBudget.status();
    const wasted = this._wastedAttempts();
    const now = this._clock();
    const pin = this._stickiness.get(this.streamId);
    const pinAgeS = pin && Number.isFinite(pin.pinned_at) && pin.pinned_at > 0
      ? Math.max(0, Math.floor((now - pin.pinned_at) / 1000))
      : null;
    const switchesToday = this._stickiness.switchesToday(this.streamId, now);
    const pool = this._pool.status(now);
    const keys = this._credentials.map((credential) => {
      let snapshot = null;
      try {
        snapshot = credential.budget.status();
      } catch (err) {
        snapshot = null; // an unreadable counter must not break the frame
      }
      const used = snapshot && Number.isFinite(snapshot.used) ? snapshot.used : 0;
      return {
        key_id: credential.id,
        used,
        cap: snapshot ? snapshot.cap : null,
        remaining_day: snapshot ? snapshot.remaining_day : null,
        // Guard 5: a spike is either a bug or abuse, so it is visible, not
        // blocked. `used` is the same rolling 24 h counter the budget spends.
        anomaly: used > ANOMALY_ATTEMPTS,
        // Guard 4: a 429 parks this key; the deadline is when it may sign again.
        parked_until: snapshot && snapshot.next_allowed_at ? snapshot.next_allowed_at : null,
      };
    });
    let state = 'connecting';
    if (this._stopped) state = 'stopped';
    else if (this.isConnectedToTiktok && this._suspect) state = 'suspect';
    else if (this.isConnectedToTiktok) state = 'connected';
    else if (this._accountInUse) state = 'account_in_use';
    // A spent counter is exhaustion; a wait is a time gate. They are reported
    // apart so the page can say "Budget spent" only when it is true.
    else if (this._budgetExhausted) state = 'budget_exhausted';
    else if (this._waitUntil && this._clock() < this._waitUntil) state = 'waiting';
    else if (this._consecutiveFailures > 0) state = 'backoff';
    return {
      id: this.streamId,
      state,
      // The numeric live room id the connector learned at connect time, or
      // null before the first connect. The backend persists this on
      // ``streams.last_room_id`` only when it changes; Euler's analytics
      // endpoint requires it as a path segment.
      room_id: this._roomId || null,
      suspect: Boolean(this._suspect),
      absorbed_library_throws: this.absorbedThrows,
      last_error: this._lastError,
      attempts_used_today: budget.used,
      attempts_cap: budget.cap,
      // Attempts in the trailing 24h that ended in a failure classification
      // (not_live, auth, rate_limited, unknown) instead of a connection. The
      // split is included so the operator can see what the waste was.
      attempts_wasted: wasted.total,
      attempts_wasted_by_class: wasted.byClass,
      budget_exhausted: Boolean(this._budgetExhausted),
      remaining_minute: budget.remaining_minute,
      remaining_hour: budget.remaining_hour,
      remaining_day: budget.remaining_day,
      // Charges given back because the attempt turned out to be free (the room
      // was offline). A stream can probe for a whole day without spending it.
      refunded_today: budget.refunded_today || 0,
      // How long an offline room waits between probes at the ladder's steady
      // step; env-tunable via TIKBOX_OFFLINE_RECHECK_MS.
      offline_recheck_ms: offlineRecheckMs(),
      // While a stream waits, the deadline is the earliest any key could grant
      // an attempt, not the last-used key's own wait: that is when the stream
      // will actually retry.
      next_allowed_at: this._waitUntil || budget.next_allowed_at,
      retry_after_ms: this._waitUntil
        ? Math.max(0, this._waitUntil - this._clock())
        : budget.retry_after_ms,
      last_failure_class: this._lastFailureClass,
      // Device handshake refusals in the trailing 24 h. They are not counted in
      // attempts_wasted or against the attempt budget, so this is the only place
      // that shows how often the anonymous device identity was refused.
      device_blocked_today: this._deviceBlockedToday(),
      account_owner: this._accountInUse || null,
      // Which key this stream signed with, and how much of the pool is left.
      // The value is the masked id only: a status frame is logged and stored.
      key_id: this._keyId,
      keys_total: this._credentials.length,
      keys_available: this._keysAvailable(),
      // Sticky pin, and the switch guards that bound it (the settings page
      // renders all of these).
      key_pinned_at: pin && Number.isFinite(pin.pinned_at) && pin.pinned_at > 0 ? pin.pinned_at : null,
      key_pin_age_s: pinAgeS,
      switches_today: switchesToday,
      switch_cap_reached: switchesToday >= MAX_SWITCHES_PER_DAY,
      keys,
      // Pool-wide abuse guards: 60 attempts/hour across every key, and a
      // 30-minute cool-down when all keys are throttled at once.
      pool_attempts_hour: pool.attempts_hour,
      pool_ceiling: pool.ceiling,
      pool_cooled_down: pool.cooled_down,
      pool_cooled_until: pool.cooled_until,
      last_event_at: this.lastEventAt || null,
      // Events whose wire send time was absent or implausible and were stamped
      // with the read clock instead. Non-zero means those rows say "now".
      timestamp_fallbacks: this._timestampFallbacks,
      // Emote frames normalised into chat events, and the two ways that
      // normalisation degraded: nothing usable in the payload, and an image URL
      // refused by the https + TikTok-host allowlist.
      emote_events: this._emoteEvents,
      emote_malformed: this._emoteMalformed,
      emote_url_rejected: this._emoteUrlRejected,
      // Chat frames that carried no text field. Emitted as `comment: ''`; the
      // count is what tells an operator they were frames, not empty messages.
      chat_without_text: this._chatWithoutText,
      // WebcastSocialMessage frames the shim could not classify as follow or
      // share. Non-zero means those frames were dropped (never guessed), not
      // that the room had no follows.
      social_unclassified: this._socialUnclassified,
      // In-memory member-frame probe. Bounded, never persisted, and not an
      // event: it exists to discover which enter-source labels (a For-You
      // signal) actually appear on the wire.
      member_probe: this._memberProbeStatus(),
      // Frames the vendored legacy shim could not parse and dropped, and the
      // per-method split of that count. Process-wide (the vendor counter is
      // module-level), surfaced per stream so the operator sees it in the same
      // status row rather than in the journal.
      dropped_messages: messageDropStats.dropped,
      dropped_by_method: { ...messageDropStats.byMethod },
      // Roster changes suppressed as flaps (they reverted inside the settle
      // window). Counted so silent suppression is visible instead of looking
      // like a lost event.
      flapped_today: this._linkTracker.stats.flapped_today,
    };
  }
}

module.exports = {
  TikTokConnector,
  computeBackoffDelayMs,
  classifyConnectError,
  defaultAttemptBudgetPath,
  BACKOFF_STEPS_MS,
  DEVICE_BLOCKED_STEPS_MS,
  DEVICE_BLOCKED_TOP_MS,
  NOT_LIVE_STEPS_MS,
  NOT_LIVE_RECHECK_MS,
  DEFAULT_OFFLINE_RECHECK_MS,
  offlineRecheckMs,
  RATE_LIMITED_MIN_MS,
  AUTH_FAILURE_MS,
  TEARDOWN_RECONNECT_FLOOR_MS,
};
