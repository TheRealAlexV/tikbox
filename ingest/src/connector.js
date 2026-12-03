const crypto = require('node:crypto');
const path = require('node:path');
const WebSocket = require('ws');
const log = require('./redact');
const { AttemptBudget } = require('./attempt_budget');

// Retry ladder for the TikTok connection. A flat 5s retry is 17,280 attempts a
// day per stream, which burns Euler's free 1,500/day Community budget in about
// two hours and then stops *everything*, including a room that later goes live.
// So: escalate, then settle into a cheap recheck.
const BACKOFF_STEPS_MS = [15_000, 30_000, 60_000, 120_000];
const NOT_LIVE_RECHECK_MS = 600_000; // 10 min: the room is simply offline
const RATE_LIMITED_MIN_MS = 900_000; // 15 min: never poke a throttled API faster
const AUTH_FAILURE_MS = 3_600_000; // 1 h: a bad key or signature will not fix itself

// Classifies a connect failure into the three states the retry policy treats
// differently. The library throws plain Errors with the provider's text, so the
// match is on message/status text and anything unrecognised is 'unknown'.
function classifyConnectError(err) {
  const status = Number(err && (err.status || err.statusCode || err.code));
  const text = String((err && err.message) || err || '');
  if (status === 401 || status === 403 || /unauthori[sz]ed|forbidden|invalid api key|signature/i.test(text)) {
    return 'auth';
  }
  if (status === 429 || /rate.?limit|too many requests|429/i.test(text)) {
    return 'rate_limited';
  }
  if (/not live|offline|room (is )?(not|no longer)|user_not_found|does not exist/i.test(text)) {
    return 'not_live';
  }
  return 'unknown';
}

// Delay before the next connect attempt, given how many have failed in a row.
// Pure so the ladder can be tested without waiting real minutes.
function computeBackoffDelayMs(consecutiveFailures, classification = 'unknown') {
  if (classification === 'auth') return AUTH_FAILURE_MS;
  const failures = Math.max(1, consecutiveFailures);
  const step =
    failures <= BACKOFF_STEPS_MS.length
      ? BACKOFF_STEPS_MS[failures - 1]
      : NOT_LIVE_RECHECK_MS;
  return classification === 'rate_limited' ? Math.max(step, RATE_LIMITED_MIN_MS) : step;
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
const { WebcastPushConnection } = require('tiktok-live-connector/legacy');
// The v3 message schema, used to re-read the gift payload the legacy
// simplifier throws away (see the `decodedData` listener in
// initTikTokConnection). Same package, same proto version the library decodes
// with: tiktok-live-proto/v3, not v1/v2 where `giftDetails` lived.
const { WebcastGiftMessage } = require('tiktok-live-connector');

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
    // Budget gate first: an attempt we cannot afford is not made at all, so a
    // dead night cannot spend tomorrow's signing capacity. A refused attempt
    // costs no vendor request.
    const budget = this.attemptBudget.tryConsume();
    if (!budget.allowed) {
      const minutes = Math.ceil(budget.retryAfterMs / 60000);
      log.warn(
        `[Ingest] Daily connect-attempt budget exhausted (${budget.used}/${budget.cap} in ` +
          `the last 24h). Not connecting to @${this.streamerHandle}. Next attempt possible ` +
          `in ~${minutes} min. Raise TIKBOX_ATTEMPT_CAP only if the Euler plan allows more.`
      );
      this._budgetExhausted = true;
      this._lastError = 'daily-attempt-budget-exhausted';
      this._scheduleReconnect(NOT_LIVE_RECHECK_MS);
      return;
    }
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
      const isCmd = data.comment && data.comment.startsWith('!');
      let command = null;
      let commandArgs = null;
      if (isCmd) {
        const parts = data.comment.slice(1).split(' ');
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
          comment: data.comment,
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
      const normalized = {
        event_type: 'like',
        timestamp: Date.now() / 1000,
        user_id: data.userId || data.uniqueId,
        username: data.uniqueId,
        display_name: data.nickname || data.uniqueId,
        profile_picture_url: data.profilePictureUrl || null,
        data: {
          like_count: data.likeCount || 1,
          total_likes: data.totalLikeCount || 0,
          follow_role: data.followRole ?? 0,
          follow_status: (data.followInfo && data.followInfo.followStatus) ?? 0
        },
        is_simulated: false
      };
      this.sendToBackend(normalized);
    });

    // Follow event
    this.tiktokLive.on('follow', (data) => {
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
        const delayMs = computeBackoffDelayMs(this._consecutiveFailures, classification);
        log.warn(
          `[Ingest] Failed to connect to TikTok Live for @${this.streamerHandle} ` +
            `(${classification}, failure ${this._consecutiveFailures}): ${err.message}. ` +
            `Retrying in ${Math.round(delayMs / 1000)}s.`
        );
        this._scheduleReconnect(delayMs);
      });

    this.tiktokLive.on('disconnected', () => {
      this.isConnectedToTiktok = false;
      this._consecutiveFailures += 1;
      this._lastError = 'disconnected from TikTok live';
      log.warn('[Ingest] TikTok Live disconnected. Scheduling reconnect...');
      this._scheduleReconnect(computeBackoffDelayMs(this._consecutiveFailures, 'not_live'));
    });

    this.tiktokLive.on('error', (err) => {
      log.error('[Ingest] TikTok Live error:', err);
    });
  }

  _scheduleReconnect(delayMs = this.reconnectIntervalMs) {
    if (this._stopped) return;
    if (this._reconnectTimer) clearTimeout(this._reconnectTimer);
    const waitMs = this._reconnectOverrideMs || delayMs;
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
    else if (this.isConnectedToTiktok) state = 'connected';
    else if (this._budgetExhausted) state = 'budget_exhausted';
    else if (this._consecutiveFailures > 0) state = 'backoff';
    return {
      id: this.streamId,
      state,
      last_error: this._lastError,
      attempts_used_today: budget.used,
      attempts_cap: budget.cap,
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
};
