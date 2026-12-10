const crypto = require('node:crypto');
const path = require('node:path');
const WebSocket = require('ws');
const log = require('./redact');
const { AttemptBudget } = require('./attempt_budget');

// Retry ladder for the TikTok connection. A flat retry spends the sign budget
// in hours and then stops *everything*, including a room that later goes live.
// The measured server budget is 5/min, 30/hour, 100/day, so: one minute between
// failures at first, then 5, 15 and 60. The budget's rolling windows are the
// hard gate; this ladder is only the spacing between a single stream's tries.
const BACKOFF_STEPS_MS = [60_000, 300_000, 900_000, 3_600_000];
const NOT_LIVE_RECHECK_MS = 3_600_000; // top ladder step: a room can wait an hour
const RATE_LIMITED_MIN_MS = 900_000; // 15 min: never poke a throttled API faster
const AUTH_FAILURE_MS = 3_600_000; // 1 h: a bad key or signature will not fix itself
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
  if (status === 401 || status === 403 || /unauthori[sz]ed|forbidden|invalid api key|signature/i.test(text)) {
    return 'auth';
  }
  if (/not live|offline|room (is )?(not|no longer)|user_not_found|does not exist/i.test(text)) {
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

// Delay before the next connect attempt, given how many have failed in a row.
// Pure so the ladder can be tested without waiting real minutes. A rate limit
// is never scheduled earlier than the server said: `retryAfter` and a later
// `resetTime` both win over the floor, which only sets a minimum.
function computeBackoffDelayMs(consecutiveFailures, classification = 'unknown', hint = {}) {
  if (classification === 'auth') return AUTH_FAILURE_MS;
  const failures = Math.max(1, consecutiveFailures);
  const step =
    failures <= BACKOFF_STEPS_MS.length
      ? BACKOFF_STEPS_MS[failures - 1]
      : NOT_LIVE_RECHECK_MS;
  if (classification !== 'rate_limited') return step;

  const now = Number.isFinite(hint.now) ? hint.now : Date.now();
  const floor = Number.isFinite(hint.floorMs) ? hint.floorMs : RATE_LIMITED_MIN_MS;
  const retryAfter = Number.isFinite(hint.retryAfterMs) ? hint.retryAfterMs : 0;
  const resetDelta = Number.isFinite(hint.resetTime) ? Math.max(0, hint.resetTime - now) : 0;
  return Math.max(floor, retryAfter, resetDelta, 0);
}

function defaultAttemptBudgetPath(eulerApiKey) {
  const key = typeof eulerApiKey === 'string' ? eulerApiKey.trim() : '';
  if (!key) {
    return path.join(__dirname, '..', '..', 'data', 'ingest-attempts-keyless.json');
  }
  const digest = crypto.createHash('sha256').update(key).digest('hex').slice(0, 12);
  // ingest/src -> ingest -> repo root; data/ is the runtime dir and is ignored.
  return path.join(__dirname, '..', '..', 'data', `ingest-attempts-key-${digest}.json`);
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

// A like frame's increment and the room's cumulative total, read from the field
// names proto v3 actually delivers (`count`, `total`) with the library README's
// `likeCount` / `totalLikeCount` as fallbacks. `total` arrives as a string, and
// `count` can be a string too, so both go through Number(). A non-finite or
// negative value is not a count: the increment falls back to 1 (the pre-fix
// "one like per frame", the conservative default) and the total to 0 ("no
// cumulative total known"). A real 0 is kept as 0: the wire is saying this
// message added nothing, and the backend already reads a non-positive
// like_count as a no-op, so SUM(like_count) stays exact.
function likeIncrement(data) {
  const count = Number(data.count ?? data.likeCount);
  return Number.isFinite(count) && count >= 0 ? count : 1;
}

function likeRoomTotal(data) {
  const total = Number(data.total ?? data.totalLikeCount);
  return Number.isFinite(total) && total >= 0 ? total : 0;
}

// A count off the room-user frame, or null when the value is absent or not a
// finite number. Unlike the like helpers there is no safe fallback: storing 0
// would claim an empty room, so the caller skips the frame instead.
function finiteCount(value) {
  if (value === null || value === undefined || value === '') return null;
  const num = Number(value);
  return Number.isFinite(num) ? Math.trunc(num) : null;
}

class TikTokConnector {
  constructor(options = {}) {
    this.streamerHandle = options.streamerHandle || process.env.TIKBOX_STREAMER_HANDLE || 'therealalexv';
    this.backendWsUrl = options.backendWsUrl || process.env.TIKBOX_BACKEND_INGEST_WS || 'ws://127.0.0.1:8980/ingest';
    this.eulerApiKey = options.eulerApiKey || process.env.EULER_API_KEY || '';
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
    // Counts outbound TikTok connect attempts so a dead night cannot spend the
    // whole signer budget. Default cap leaves headroom under the vendor's 1500.
    this.attemptBudget =
      options.attemptBudget ||
      new AttemptBudget({
        filePath:
          options.attemptBudgetPath ||
          process.env.TIKBOX_ATTEMPT_BUDGET_PATH ||
          defaultAttemptBudgetPath(this.eulerApiKey),
        cap: process.env.TIKBOX_ATTEMPT_CAP || options.attemptCap,
      });
    this._consecutiveFailures = 0;
    this._lastFailureClass = null;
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
    this._accountInUse = null;
    // Clock is injectable so the silence-after-throw test does not sleep.
    this._clock = typeof options.now === 'function' ? options.now : Date.now;
    // Mirrors the backend's `last_event_at`: the last moment a TikTok event
    // reached any handler.
    this.lastEventAt = 0;
    // Set by an absorbed library throw, cleared by the next event. Reported as
    // `state: suspect` in the status frame; it never triggers a teardown, a
    // reconnect, or a timer of any kind.
    this._suspect = false;
    this.absorbedThrows = 0;
    // Floor for the teardown escape hatch: one teardown-triggered reconnect per
    // 15 minutes per stream, whatever reason a future caller gives.
    this._lastTeardownReconnectAt = null;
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

  initTikTokConnection() {
    if (this._stopped) return;
    // One account, one socket. A second stream row on the same credential waits
    // its turn instead of opening a duplicate connection against the same
    // budget (one account, and for an anonymous key one IP, is one allowance).
    if (!this.attemptBudget.acquireAccount(this.streamId)) {
      const owner = this.attemptBudget.accountOwner();
      this._accountInUse = owner || 'another stream';
      this._lastError = `account in use by stream ${this._accountInUse}`;
      log.warn(
        `[Ingest] Not connecting @${this.streamerHandle}: account is already held by ` +
          `stream ${this._accountInUse}. One connection per account; retrying in ` +
          `${Math.round(ACCOUNT_IN_USE_RECHECK_MS / 1000)}s.`
      );
      this._scheduleReconnect(ACCOUNT_IN_USE_RECHECK_MS, 'account_in_use');
      return;
    }
    this._accountInUse = null;
    // Budget gate next: an attempt we cannot afford is not made at all, so a
    // dead night cannot spend tomorrow's signing capacity. A refused attempt
    // costs no vendor request.
    const budget = this.attemptBudget.tryConsume();
    if (!budget.allowed) {
      const minutes = Math.ceil(budget.retryAfterMs / 60000);
      log.warn(
        `[Ingest] Connect-attempt budget refused (${budget.reason}, ${budget.used}/${budget.cap} ` +
          `in the last 24h, ${budget.remaining_minute ?? '?'}/min left). Not connecting to ` +
          `@${this.streamerHandle}. Next attempt possible in ~${minutes} min. Raise ` +
          `TIKBOX_ATTEMPT_CAP only if the Euler plan allows more.`
      );
      this._budgetExhausted = true;
      this._lastError = budget.reason;
      // Wait exactly as long as the budget says, not a guessed constant: a
      // 429's retryAfter may be twenty seconds or an hour.
      this._scheduleReconnect(Math.max(budget.retryAfterMs, 1_000), 'budget_exhausted');
      return;
    }
    this._budgetExhausted = false;
    log.info(
      `[Ingest] Initializing TikTok Live connector for @${this.streamerHandle} ` +
        `(connect attempt ${budget.used}/${budget.cap}, ${budget.remaining} left today)...`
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

    this.tiktokLive = new this.WebcastPushConnection(this.streamerHandle, connectionOptions);

    // Chat event
    this.tiktokLive.on('chat', (data) => {
      this._noteEvent();
      // tiktok-live-connector@2.5.0 decodes proto v3, where the chat text is
      // `WebcastChatMessage.content` (field 3). `comment` is the v1 name and
      // does not exist on a v3 message, so reading it here drops every line.
      // Keep `comment` as a fallback for any path that still emits v1 shapes.
      const text = data.content !== undefined ? data.content : data.comment;
      const isCmd = typeof text === 'string' && text.startsWith('!');
      let command = null;
      let commandArgs = null;
      if (isCmd) {
        const parts = text.slice(1).split(' ');
        command = parts[0].toLowerCase();
        commandArgs = parts.slice(1).join(' ');
      }

      const normalized = {
        event_type: 'chat',
        timestamp: Date.now() / 1000,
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
        timestamp: Date.now() / 1000,
        user_id: data.userId || data.uniqueId,
        username: data.uniqueId,
        display_name: data.nickname || data.uniqueId,
        profile_picture_url: data.profilePictureUrl || null,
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
        timestamp: Date.now() / 1000,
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
        timestamp: Date.now() / 1000,
        user_id: data.userId || data.uniqueId,
        username: data.uniqueId,
        display_name: data.nickname || data.uniqueId,
        profile_picture_url: data.profilePictureUrl || null,
        data: { action: 'follow' },
        is_simulated: false
      };
      this.sendToBackend(normalized);
    });

    // Subscribe event
    this.tiktokLive.on('subscribe', (data) => {
      this._noteEvent();
      const normalized = {
        event_type: 'subscribe',
        timestamp: Date.now() / 1000,
        user_id: data.userId || data.uniqueId,
        username: data.uniqueId,
        display_name: data.nickname || data.uniqueId,
        profile_picture_url: data.profilePictureUrl || null,
        data: { tier: data.subMonth || 1, action: 'subscribe' },
        is_simulated: false
      };
      this.sendToBackend(normalized);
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
        timestamp: Date.now() / 1000,
      });
    });

    // Connect
    this.tiktokLive.connect()
      .then((state) => {
        if (this._stopped) return;
        this.isConnectedToTiktok = true;
        this._consecutiveFailures = 0;
        this._lastFailureClass = null;
        this._budgetExhausted = false;
        this._lastError = null;
        log.info(`[Ingest] Successfully connected to TikTok live stream for room: ${state.roomId}`);
      })
      .catch((err) => {
        if (this._stopped) return;
        this.isConnectedToTiktok = false;
        this._lastError = log.redactString(
          err && err.message ? err.message : String(err)
        );
        this._consecutiveFailures += 1;
        const classification = classifyConnectError(err);
        this._lastFailureClass = classification;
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
        if (!this._reconnectOverrideMs || classification === 'rate_limited') {
          this.attemptBudget.deferFor(delayMs);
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
    if (this._reconnectTimer) {
      clearTimeout(this._reconnectTimer);
      this._reconnectTimer = null;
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
    let state = 'connecting';
    if (this._stopped) state = 'stopped';
    else if (this.isConnectedToTiktok && this._suspect) state = 'suspect';
    else if (this.isConnectedToTiktok) state = 'connected';
    else if (this._accountInUse) state = 'account_in_use';
    else if (this._budgetExhausted) state = 'budget_exhausted';
    else if (this._consecutiveFailures > 0) state = 'backoff';
    return {
      id: this.streamId,
      state,
      suspect: Boolean(this._suspect),
      absorbed_library_throws: this.absorbedThrows,
      last_error: this._lastError,
      attempts_used_today: budget.used,
      attempts_cap: budget.cap,
      budget_exhausted: Boolean(this._budgetExhausted),
      remaining_minute: budget.remaining_minute,
      remaining_hour: budget.remaining_hour,
      remaining_day: budget.remaining_day,
      next_allowed_at: budget.next_allowed_at,
      retry_after_ms: budget.retry_after_ms,
      last_failure_class: this._lastFailureClass,
      account_owner: this._accountInUse || null,
      last_event_at: this.lastEventAt || null,
      // Frames the vendored legacy shim could not parse and dropped, and the
      // per-method split of that count. Process-wide (the vendor counter is
      // module-level), surfaced per stream so the operator sees it in the same
      // status row rather than in the journal.
      dropped_messages: messageDropStats.dropped,
      dropped_by_method: { ...messageDropStats.byMethod },
    };
  }
}

module.exports = {
  TikTokConnector,
  computeBackoffDelayMs,
  classifyConnectError,
  defaultAttemptBudgetPath,
  BACKOFF_STEPS_MS,
  NOT_LIVE_RECHECK_MS,
  RATE_LIMITED_MIN_MS,
  AUTH_FAILURE_MS,
  TEARDOWN_RECONNECT_FLOOR_MS,
};
