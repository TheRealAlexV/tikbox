const WebSocket = require('ws');
const log = require('./redact');

// tiktok-live-connector >= 2.x is published as an ES module: its main entry
// (`./dist/index.js`) exports protobuf message types only, so
// `require('tiktok-live-connector').WebcastPushConnection` is undefined and
// `new` on it throws "is not a constructor". The CommonJS build with the
// connection class lives on the package's `./legacy` subpath (declared in its
// own "exports" map). This daemon is CommonJS, so that is the entry to use.
const { WebcastPushConnection } = require('tiktok-live-connector/legacy');

class TikTokConnector {
  constructor(options = {}) {
    this.streamerHandle = options.streamerHandle || process.env.TIKBOX_STREAMER_HANDLE || 'therealalexv';
    this.backendWsUrl = options.backendWsUrl || process.env.TIKBOX_BACKEND_INGEST_WS || 'ws://127.0.0.1:8980/ingest';
    this.eulerApiKey = options.eulerApiKey || process.env.EULER_API_KEY || '';
    // The backend authenticates the handshake with this header. It is never
    // appended to backendWsUrl: a URL token lands in the access log.
    this.ingestToken = options.ingestToken || process.env.TIKBOX_INGEST_TOKEN || '';
    this.reconnectIntervalMs = options.reconnectIntervalMs || 5000;
    // Injectable so tests can drive connect failures and reconnects without a
    // live TikTok session.
    this.WebcastPushConnection = options.WebcastPushConnection || WebcastPushConnection;
    
    this.wsClient = null;
    this.tiktokLive = null;
    this.isConnectedToTiktok = false;
    this.isWsConnected = false;
    this._reconnectTimer = null;
  }

  start() {
    this.initWebSocket();
    this.initTikTokConnection();
  }

  initWebSocket() {
    log.info(`[Ingest] Connecting to TikBox backend at ${log.redactUrl(this.backendWsUrl)}...`);
    const wsOptions = this.ingestToken
      ? { headers: { Authorization: `Bearer ${this.ingestToken}` } }
      : {};
    this.wsClient = new WebSocket(this.backendWsUrl, wsOptions);

    this.wsClient.on('open', () => {
      this.isWsConnected = true;
      log.info('[Ingest] Connected to TikBox backend ingest WebSocket.');
    });

    this.wsClient.on('close', () => {
      this.isWsConnected = false;
      log.info('[Ingest] Disconnected from TikBox backend. Retrying in 3s...');
      setTimeout(() => this.initWebSocket(), 3000);
    });

    this.wsClient.on('error', (err) => {
      log.error('[Ingest] WebSocket error:', err.message);
    });
  }

  sendToBackend(eventPayload) {
    if (this.wsClient && this.isWsConnected && this.wsClient.readyState === WebSocket.OPEN) {
      try {
        this.wsClient.send(JSON.stringify(eventPayload));
      } catch (err) {
        log.error('[Ingest] Error sending event to backend:', err);
      }
    }
  }

  initTikTokConnection() {
    log.info(`[Ingest] Initializing TikTok Live connector for @${this.streamerHandle}...`);

    // v2.5.0 reads the Euler key from `signApiKey` (or the SIGN_API_KEY env
    // var). The v1.x `clientParams.apiKey` option is silently ignored by
    // v2.5.0, so it is gone. `enableWebsocketUpgrade` and
    // `requestPollingIntervalMs` were also v1.x options and are dead here.
    //
    // `enableExtendedGiftInfo` stays at the library default (false). Setting
    // it true fetches webcast/gift/list/ through Euler's generic signer
    // (/tiktok/sign_url), which is a Business-plan endpoint, and is the one
    // thing that made this daemon fail to connect. The WebSocket connect uses
    // Euler's free Community tier. Gift name/cost still arrive: the legacy
    // build this daemon uses flattens the message's own `giftDetails`.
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
          command_args: commandArgs
        },
        is_simulated: false
      };
      this.sendToBackend(normalized);
    });

    // Gift event
    this.tiktokLive.on('gift', (data) => {
      const normalized = {
        event_type: 'gift',
        timestamp: Date.now() / 1000,
        user_id: data.userId || data.uniqueId,
        username: data.uniqueId,
        display_name: data.nickname || data.uniqueId,
        profile_picture_url: data.profilePictureUrl || null,
        data: {
          gift_id: data.giftId || 0,
          // The legacy build flattens the message's own `giftDetails` into the
          // event, so the name/cost/icon survive without enableExtendedGiftInfo.
          // They can still be absent (e.g. combo repeats), and the backend's
          // GiftEventData requires a string name, so degrade honestly to
          // "Gift #<id>" instead of letting JSON drop the key.
          gift_name: data.giftName || `Gift #${data.giftId || 0}`,
          diamond_count: data.diamondCount ?? 0,
          repeat_count: data.repeatCount || 1,
          combo_count: data.combo || data.repeatCount || 1,
          repeat_end: data.repeatEnd !== undefined ? data.repeatEnd : true,
          gift_type: data.giftType || 1,
          icon_url: data.giftPictureUrl || null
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
          total_likes: data.totalLikeCount || 0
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
        this.isConnectedToTiktok = true;
        log.info(`[Ingest] Successfully connected to TikTok live stream for room: ${state.roomId}`);
      })
      .catch((err) => {
        this.isConnectedToTiktok = false;
        log.warn(`[Ingest] Failed to connect to TikTok Live for @${this.streamerHandle}: ${err.message}. Retrying in ${this.reconnectIntervalMs / 1000}s...`);
        this._scheduleReconnect();
      });

    this.tiktokLive.on('disconnected', () => {
      this.isConnectedToTiktok = false;
      log.warn('[Ingest] TikTok Live disconnected. Scheduling reconnect...');
      this._scheduleReconnect();
    });

    this.tiktokLive.on('error', (err) => {
      log.error('[Ingest] TikTok Live error:', err);
    });
  }

  _scheduleReconnect() {
    if (this._reconnectTimer) clearTimeout(this._reconnectTimer);
    this._reconnectTimer = setTimeout(() => {
      this.initTikTokConnection();
    }, this.reconnectIntervalMs);
  }
}

module.exports = { TikTokConnector };
