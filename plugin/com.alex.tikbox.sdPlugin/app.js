/**
 * TikBox Stream Deck Plugin Runtime
 *
 * Runs twice: as a Stream Deck SDK v2 webview plugin (from index.html), and as a
 * plain CommonJS module under test_plugin.js. Everything is wrapped so importing
 * it in Node touches no browser API.
 *
 * Every action below is bound to a route that exists in backend/app/routers/.
 * ROUTES records the HTTP method and path so the test suite can prove that no
 * key is a dead key. It deliberately holds no file or line number: the test
 * matches the decorator by method and path, so inserting code above a route
 * never invalidates this table.
 */
(function (root) {
  'use strict';

  // ---------------------------------------------------------------- config
  // Written to disk next to app.js. Never contains a token: the admin token is
  // read at runtime from %APPDATA%\com.alex.tikbox.sdPlugin\admin-token.txt so
  // it survives a plugin update that rewrites this directory. Precedence is
  // env TIKBOX_ADMIN_TOKEN > token file > (deprecated) config.json adminToken.
  const DEFAULT_CONFIG = {
    baseUrl: 'http://127.0.0.1:8980',
    // optional override; empty means the per-user default below
    tokenFile: '',
    adminToken: '',
    // per-key defaults the property inspector writes over
    smartplugEntity: 'switch.stream_plug',
    haDomain: 'light',
    haService: 'turn_on',
    haEntity: 'light.stream',
    goalKey: 'gifts',
    pointsUserId: 'operator',
    pointsDelta: 100,
    sceneName: 'Scenes 1',
    webhookUrl: '',
    auctionItem: 'TikBox Auction',
    auctionDuration: 120,
    auctionExtendSeconds: 30,
    alertType: 'gift',
    goalResetKind: 'all',
    throneUserId: 'operator',
    throneUsername: 'Alex',
    throneDiamonds: 100,
    // Volume the Alerts Volume key sends when its Settings carry no `volume`.
    alertsVolume: 100
  };

  // A destructive key (season reset) stays armed this long after its first press.
  const CONFIRM_WINDOW_MS = 2000;
  // ctx -> timestamp of the arming press. Never leaves the process.
  const seasonResetArmed = new Map();

  // ctx -> last known key state (0/1). Seeded from willAppear/didReceiveSettings
  // and from the backend's own state where one exists; never assumed 0, because
  // a hardcoded 0 made every second toggle press repeat the first.
  const keyStates = new Map();

  /** Read the remembered state for a context (0 when never seen). */
  function keyState(ctx) {
    return keyStates.has(ctx) ? keyStates.get(ctx) : 0;
  }

  /** Remember a state and paint it on the deck in one place. */
  function applyState(deck, ctx, state) {
    const normalized = state ? 1 : 0;
    keyStates.set(ctx, normalized);
    if (deck && deck.setState) deck.setState(ctx, normalized);
    return normalized;
  }

  /**
   * Persist a client-side toggle state into the action's Settings so it survives
   * a plugin restart; willAppear seeds keyStates from it again.
   */
  function persistState(deck, ctx, settings, state) {
    if (!deck || !deck.setSettings) return;
    const next = Object.assign({}, settings || {}, { tikboxState: state ? 1 : 0 });
    deck.setSettings(ctx, next);
  }

  let config = Object.assign({}, DEFAULT_CONFIG);
  let tokenConfigured = false;
  let tokenSource = 'none';

  const PLUGIN_ID = 'com.alex.tikbox.sdPlugin';
  const TOKEN_FILE_NAME = 'admin-token.txt';

  // Every route this plugin can press. The suite proves each one exists by
  // matching method and path in backend/app/routers/, not a line number.
  const ROUTES = {
    'com.alex.tikbox.connect': ['GET', '/api/ingest/status'],
    'com.alex.tikbox.ttsmute': ['GET', '/api/v1/tts/mute'],
    'com.alex.tikbox.ttsskip': ['POST', '/api/v1/tts/skip'],
    'com.alex.tikbox.simulate': ['POST', '/api/simulator/events/batch'],
    'com.alex.tikbox.clearoverlays': ['POST', '/api/overlay/clear'],
    'com.alex.tikbox.timercontrol': ['POST', '/api/overlay/timer/extend'],
    'com.alex.tikbox.timeradd': ['POST', '/api/overlay/timer/extend'],
    'com.alex.tikbox.wheelspin': ['POST', '/api/overlay/wheel/spin'],
    'com.alex.tikbox.songnext': ['POST', '/api/jockeybox/skip'],
    'com.alex.tikbox.songpause': ['POST', '/api/jockeybox/toggle-pause'],
    'com.alex.tikbox.thronereset': ['POST', '/api/overlay/throne/reset'],
    'com.alex.tikbox.throneclaim': ['POST', '/api/actions/throne/claim'],
    'com.alex.tikbox.auctiontoggle': ['POST', '/api/overlay/auction/toggle'],
    'com.alex.tikbox.auctionstart': ['POST', '/api/actions/auction/start'],
    'com.alex.tikbox.smartplug': ['POST', '/api/homeassistant/call_service'],
    'com.alex.tikbox.haentity': ['POST', '/api/homeassistant/call_service'],
    'com.alex.tikbox.rotatornext': ['POST', '/api/overlay/rotator/next'],
    'com.alex.tikbox.goalprogress': ['POST', '/api/actions/goals/update'],
    'com.alex.tikbox.pointstopup': ['POST', '/api/points/{user_id}/adjust'],
    'com.alex.tikbox.simgift': ['POST', '/api/simulator/gift'],
    'com.alex.tikbox.simfollow': ['POST', '/api/simulator/follow'],
    'com.alex.tikbox.simlike': ['POST', '/api/simulator/like'],
    'com.alex.tikbox.simchat': ['POST', '/api/simulator/chat'],
    'com.alex.tikbox.sceneswitch': ['POST', '/api/actions/trigger'],
    'com.alex.tikbox.webhookfire': ['POST', '/api/actions/trigger'],
    'com.alex.tikbox.overlayvis': ['POST', '/api/overlay/visibility'],
    'com.alex.tikbox.auctioncancel': ['POST', '/api/actions/auction/cancel'],
    'com.alex.tikbox.thronecrown': ['POST', '/api/actions/throne/crown'],
    'com.alex.tikbox.ttsblacklist': ['POST', '/api/v1/tts/blacklist/enabled'],
    'com.alex.tikbox.alertstest': ['POST', '/api/alerts/test'],
    'com.alex.tikbox.goalreset': ['POST', '/api/actions/goals/reset'],
    'com.alex.tikbox.auctionextend': ['POST', '/api/actions/auction/extend'],
    'com.alex.tikbox.ttsvoice': ['POST', '/api/v1/tts/voice'],
    'com.alex.tikbox.ttsclear': ['POST', '/api/v1/tts/queue/clear'],
    'com.alex.tikbox.simclear': ['POST', '/api/simulator/events/clear'],
    'com.alex.tikbox.alertsmute': ['POST', '/api/alerts/mute'],
    'com.alex.tikbox.alertsvolume': ['POST', '/api/alerts/volume'],
    'com.alex.tikbox.eventfeedclear': ['POST', '/api/overlay/eventfeed/clear'],
    'com.alex.tikbox.eventfeedpause': ['POST', '/api/overlay/eventfeed/pause'],
    'com.alex.tikbox.auctionclose': ['POST', '/api/actions/auction/close'],
    'com.alex.tikbox.wheelreset': ['POST', '/api/actions/wheel/reset'],
    'com.alex.tikbox.rotatorpause': ['POST', '/api/overlay/rotator/pause'],
    'com.alex.tikbox.seasonreset': ['POST', '/api/points/season/reset']
  };

  // Secrets that must never reach a log line.
  const SECRETS = [];

  function redact(value) {
    let out = String(value === undefined ? '' : value);
    for (const secret of SECRETS) {
      if (secret && secret.length >= 4) out = out.split(secret).join('[redacted]');
    }
    // belt and braces: a bearer token that slipped through a message body
    return out.replace(/(Bearer\s+)[A-Za-z0-9._~+\/=-]{8,}/g, '$1[redacted]');
  }

  function log(level, message, extra) {
    const line = redact(`[TikBox] ${message}${extra === undefined ? '' : ' ' + safeJson(extra)}`);
    if (level === 'error') console.error(line);
    else if (level === 'warn') console.warn(line);
    else console.log(line);
  }

  function safeJson(obj) {
    try {
      return JSON.stringify(obj);
    } catch (e) {
      return String(obj);
    }
  }

  /**
   * Where the admin token file lives. Order:
   *   1. config.tokenFile (explicit override)
   *   2. TIKBOX_ADMIN_TOKEN_FILE env var (test/CI)
   *   3. %APPDATA%\com.alex.tikbox.sdPlugin\admin-token.txt
   *   4. the same path derived from the plugin page URL inside the webview
   */
  function tokenFilePath(cfg) {
    const c = cfg || config;
    if (c && typeof c.tokenFile === 'string' && c.tokenFile.trim()) return c.tokenFile.trim();
    const env = (typeof process !== 'undefined' && process.env) || {};
    if (typeof env.TIKBOX_ADMIN_TOKEN_FILE === 'string' && env.TIKBOX_ADMIN_TOKEN_FILE) {
      return env.TIKBOX_ADMIN_TOKEN_FILE;
    }
    if (typeof env.APPDATA === 'string' && env.APPDATA) {
      return env.APPDATA + '\\' + PLUGIN_ID + '\\' + TOKEN_FILE_NAME;
    }
    // Webview: location is <APPDATA>/Elgato/StreamDeck/Plugins/<id>/index.html
    try {
      const page = decodeURIComponent((root.location && root.location.pathname) || '').replace(/\\/g, '/');
      const marker = '/Elgato/StreamDeck/Plugins/' + PLUGIN_ID + '/';
      const at = page.toLowerCase().lastIndexOf(marker.toLowerCase());
      if (at >= 0) return page.slice(0, at).replace(/^\//, '') + '/' + PLUGIN_ID + '/' + TOKEN_FILE_NAME;
    } catch (e) { /* not a webview */ }
    return '';
  }

  /**
   * Read the token file. Node (the test suite) uses fs; the Stream Deck webview
   * uses XHR because fetch() refuses the file: scheme. Never throws: a missing
   * or unreadable file comes back as (null, reason) so the caller fails closed.
   */
  function readTokenFile(filePath, done) {
    const cb = typeof done === 'function' ? done : function () {};
    if (!filePath) { cb(null, 'no path resolved'); return; }
    if (typeof process !== 'undefined' && process.versions && process.versions.node) {
      try {
        cb(require('fs').readFileSync(filePath, 'utf8'), null);
      } catch (e) {
        cb(null, e && e.code === 'ENOENT' ? 'missing' : 'unreadable');
      }
      return;
    }
    try {
      const url = /^[a-z][a-z0-9+.-]*:/i.test(filePath) ? filePath : 'file:///' + filePath.replace(/\\/g, '/');
      const xhr = new root.XMLHttpRequest();
      xhr.open('GET', url, true);
      xhr.onload = function () {
        if ((xhr.status === 200 || xhr.status === 0) && typeof xhr.responseText === 'string' && xhr.responseText.trim()) {
          cb(xhr.responseText, null);
        } else {
          cb(null, xhr.status === 404 ? 'missing' : 'unreadable');
        }
      };
      xhr.onerror = function () { cb(null, 'unreadable'); };
      xhr.send();
    } catch (e) {
      cb(null, 'unreadable');
    }
  }

  /**
   * Merge config.json, an environment bag and the token file into the active
   * config. Precedence: env.TIKBOX_ADMIN_TOKEN > token file > file.adminToken
   * (deprecated). An absent token is not fatal: the plugin fails closed later.
   * The source is recorded for logging; the value never is.
   */
  function applyConfig(file, env, fileToken) {
    const bag = env || {};
    const fromFile = file || {};
    config = Object.assign({}, DEFAULT_CONFIG, fromFile);
    if (typeof bag.TIKBOX_BASE_URL === 'string' && bag.TIKBOX_BASE_URL.length) {
      config.baseUrl = bag.TIKBOX_BASE_URL;
    }
    const inline = typeof config.adminToken === 'string' ? config.adminToken.trim() : '';
    const fromEnv = typeof bag.TIKBOX_ADMIN_TOKEN === 'string' ? bag.TIKBOX_ADMIN_TOKEN.trim() : '';
    const fromTokenFile = typeof fileToken === 'string' ? fileToken.trim() : '';
    if (fromEnv) {
      config.adminToken = fromEnv;
      tokenSource = 'env TIKBOX_ADMIN_TOKEN';
    } else if (fromTokenFile) {
      config.adminToken = fromTokenFile;
      tokenSource = 'token file';
    } else {
      config.adminToken = inline;
      tokenSource = inline ? 'config.json adminToken (deprecated)' : 'none';
    }
    config.baseUrl = String(config.baseUrl || DEFAULT_CONFIG.baseUrl).replace(/\/+$/, '');

    SECRETS.length = 0;
    if (config.adminToken) SECRETS.push(config.adminToken);
    tokenConfigured = config.adminToken.length > 0;
    return config;
  }

  function getConfig() {
    return config;
  }

  function hasToken() {
    return tokenConfigured;
  }

  /** Headers for every backend call. One place adds the bearer token. */
  function buildHeaders(extra) {
    const headers = Object.assign({ 'Content-Type': 'application/json' }, extra || {});
    if (config.adminToken) headers.Authorization = `Bearer ${config.adminToken}`;
    return headers;
  }

  // Injected in tests; the webview uses the global.
  let fetchImpl = typeof fetch === 'function' ? fetch.bind(root) : null;

  function setFetch(fn) {
    fetchImpl = fn;
  }

  /**
   * The single HTTP path. Returns {ok, status, data} in every case, so callers
   * never get an unhandled rejection and a 401 is a value, not a throw.
   */
  async function callTikBox(endpoint, method, body) {
    const url = `${config.baseUrl}${endpoint}`;
    const opts = { method: method || 'GET', headers: buildHeaders() };
    if (body !== undefined && body !== null) opts.body = JSON.stringify(body);
    if (typeof fetchImpl !== 'function') {
      return { ok: false, status: 0, data: null, error: 'fetch unavailable' };
    }
    try {
      const res = await fetchImpl(url, opts);
      const status = res && typeof res.status === 'number' ? res.status : 0;
      let data = null;
      try {
        data = res && typeof res.json === 'function' ? await res.json() : null;
      } catch (e) {
        data = null;
      }
      if (status === 401 || status === 403) {
        return { ok: false, status, data, unauthorized: true };
      }
      return { ok: status >= 200 && status < 300, status, data };
    } catch (err) {
      log('error', `request failed ${method || 'GET'} ${endpoint}:`, { message: redact(err && err.message) });
      return { ok: false, status: 0, data: null, error: redact(err && err.message) };
    }
  }

  /**
   * Result handling shared by every key: a 401 is shown, never swallowed.
   * `deck` is the Stream Deck surface (real or a test stub).
   */
  function reportResult(deck, ctx, result, okTitle) {
    if (result.unauthorized) {
      if (!tokenConfigured) {
        log('warn', 'bad token: request rejected and no token is configured');
        if (deck && deck.showAlert) deck.showAlert(ctx);
        if (deck && deck.setTitle) deck.setTitle(ctx, 'No token');
      } else {
        log('warn', 'bad token: backend rejected the configured token');
        if (deck && deck.showAlert) deck.showAlert(ctx);
        if (deck && deck.setTitle) deck.setTitle(ctx, 'Bad token');
      }
      return false;
    }
    if (!result.ok) {
      if (deck && deck.showAlert) deck.showAlert(ctx);
      return false;
    }
    if (okTitle && deck && deck.setTitle) deck.setTitle(ctx, okTitle);
    return true;
  }

  // ---------------------------------------------------------------- settings
  function s(settings, key, fallback) {
    if (!settings) return fallback;
    const v = settings[key];
    return v === undefined || v === null || v === '' ? fallback : v;
  }

  // ---------------------------------------------------------------- actions
  // Each handler receives (settings, deck, ctx, state) and returns true on success.
  const HANDLERS = {
    async 'com.alex.tikbox.connect'(settings, deck, ctx) {
      if (!tokenConfigured) {
        log('warn', 'missing token: env, admin-token.txt and config.json adminToken are all empty');
        if (deck && deck.setTitle) deck.setTitle(ctx, 'No token');
        if (deck && deck.showAlert) deck.showAlert(ctx);
      }
      // Live ingest state, read-only by design: the daemon is a systemd unit, so
      // this key reports it and never pretends to start or stop it.
      const res = await callTikBox('/api/ingest/status', 'GET');
      if (res.unauthorized) {
        if (deck && deck.setTitle) deck.setTitle(ctx, tokenConfigured ? 'Bad token' : 'No token');
        if (deck && deck.showAlert) deck.showAlert(ctx);
        if (deck && deck.setState) deck.setState(ctx, 0);
        return false;
      }
      const up = res.ok;
      const state = (res.data && typeof res.data.state === 'string')
        ? res.data.state
        : (up ? 'connected' : 'disconnected');
      const live = state === 'connected';
      if (deck && deck.setState) deck.setState(ctx, live ? 1 : 0);
      if (deck && deck.setTitle) {
        let title;
        if (!up) title = tokenConfigured ? 'Offline' : 'No token';
        else if (state === 'reconnecting') title = 'Reconnect';
        else if (state === 'disconnected') title = 'Offline';
        else title = 'Live';
        deck.setTitle(ctx, title);
      }
      if (!live && deck && deck.showAlert) deck.showAlert(ctx);
      return up;
    },

    async 'com.alex.tikbox.ttsmute'(settings, deck, ctx) {
      // Ask the backend what is true. The old local `state === 1` guess was
      // always 0, so a second press muted a second time instead of unmuting.
      const current = await callTikBox('/api/v1/tts/mute', 'GET');
      if (current.unauthorized) return reportResult(deck, ctx, current);
      if (!current.ok || !current.data || typeof current.data.muted !== 'boolean') {
        if (deck && deck.showAlert) deck.showAlert(ctx);
        return false;
      }
      const muted = !current.data.muted;
      const res = await callTikBox('/api/v1/tts/mute', 'POST', { muted });
      if (!reportResult(deck, ctx, res)) return false;
      // The response is authoritative; never paint what we merely asked for.
      const applied = (res.data && typeof res.data.muted === 'boolean') ? res.data.muted : muted;
      applyState(deck, ctx, applied ? 1 : 0);
      if (deck && deck.setTitle) deck.setTitle(ctx, applied ? 'Muted' : 'Unmuted');
      return true;
    },

    async 'com.alex.tikbox.ttsskip'(settings, deck, ctx) {
      return reportResult(deck, ctx, await callTikBox('/api/v1/tts/skip', 'POST'), 'Skipped');
    },

    async 'com.alex.tikbox.simulate'(settings, deck, ctx) {
      const res = await callTikBox('/api/simulator/events/batch', 'POST', {
        preset: s(settings, 'preset', 'gift_combo'),
        count: Number(s(settings, 'count', 1)),
        interval_ms: Number(s(settings, 'intervalMs', 100))
      });
      return reportResult(deck, ctx, res, 'Sim');
    },

    async 'com.alex.tikbox.clearoverlays'(settings, deck, ctx) {
      return reportResult(deck, ctx, await callTikBox('/api/overlay/clear', 'POST'), 'Cleared');
    },

    async 'com.alex.tikbox.timercontrol'(settings, deck, ctx, state) {
      const paused = state === 1;
      const action = paused ? 'resume' : 'pause';
      const res = await callTikBox('/api/overlay/timer/extend', 'POST', { action });
      if (!reportResult(deck, ctx, res)) return false;
      if (deck && deck.setState) deck.setState(ctx, paused ? 0 : 1);
      if (deck && deck.setTitle) deck.setTitle(ctx, paused ? 'Running' : 'Paused');
      return true;
    },

    async 'com.alex.tikbox.timeradd'(settings, deck, ctx) {
      const seconds = Number(s(settings, 'seconds', 60));
      const res = await callTikBox('/api/overlay/timer/extend', 'POST', { action: 'add', seconds });
      return reportResult(deck, ctx, res, `+${seconds}s`);
    },

    async 'com.alex.tikbox.wheelspin'(settings, deck, ctx) {
      return reportResult(deck, ctx, await callTikBox('/api/overlay/wheel/spin', 'POST'), 'Spin');
    },

    async 'com.alex.tikbox.songnext'(settings, deck, ctx) {
      return reportResult(deck, ctx, await callTikBox('/api/jockeybox/skip', 'POST'), 'Skipped');
    },

    async 'com.alex.tikbox.songpause'(settings, deck, ctx) {
      return reportResult(deck, ctx, await callTikBox('/api/jockeybox/toggle-pause', 'POST'), 'Paused');
    },

    async 'com.alex.tikbox.thronereset'(settings, deck, ctx) {
      return reportResult(deck, ctx, await callTikBox('/api/overlay/throne/reset', 'POST'), 'Reset');
    },

    async 'com.alex.tikbox.throneclaim'(settings, deck, ctx) {
      const res = await callTikBox('/api/actions/throne/claim', 'POST', {
        user_id: String(s(settings, 'userId', config.throneUserId)),
        username: String(s(settings, 'username', config.throneUsername)),
        diamonds: Number(s(settings, 'diamonds', config.throneDiamonds))
      });
      return reportResult(deck, ctx, res, 'Crowned');
    },

    async 'com.alex.tikbox.auctiontoggle'(settings, deck, ctx) {
      // No server-side auction-visibility state exists, so the desired value is
      // explicit ('show'/'hide') and persisted in Settings: a double press or a
      // lost response cannot leave the icon opposite to the overlay.
      const visible = keyState(ctx) === 1;
      const desired = !visible;
      const res = await callTikBox('/api/overlay/auction/toggle', 'POST', {
        action: desired ? 'show' : 'hide'
      });
      if (!reportResult(deck, ctx, res)) return false;
      const applied = applyState(deck, ctx, desired ? 1 : 0);
      persistState(deck, ctx, settings, applied);
      return true;
    },

    async 'com.alex.tikbox.auctionstart'(settings, deck, ctx) {
      const res = await callTikBox('/api/actions/auction/start', 'POST', {
        item_name: String(s(settings, 'itemName', config.auctionItem)),
        duration_seconds: Number(s(settings, 'durationSeconds', config.auctionDuration)),
        min_bid: Number(s(settings, 'minBid', 10)),
        min_increment: Number(s(settings, 'minIncrement', 10))
      });
      return reportResult(deck, ctx, res, 'Started');
    },

    async 'com.alex.tikbox.smartplug'(settings, deck, ctx) {
      // Home Assistant owns the plug; the route has no read-back, so send the
      // explicit service for the desired state instead of a blind "toggle".
      const desired = keyState(ctx) !== 1;
      const res = await callTikBox('/api/homeassistant/call_service', 'POST', {
        domain: 'switch',
        service: desired ? 'turn_on' : 'turn_off',
        entity_id: String(s(settings, 'entityId', config.smartplugEntity))
      });
      if (!reportResult(deck, ctx, res)) return false;
      const applied = applyState(deck, ctx, desired ? 1 : 0);
      persistState(deck, ctx, settings, applied);
      return true;
    },

    async 'com.alex.tikbox.haentity'(settings, deck, ctx) {
      const service = String(s(settings, 'service', config.haService));
      const res = await callTikBox('/api/homeassistant/call_service', 'POST', {
        domain: String(s(settings, 'domain', config.haDomain)),
        service,
        entity_id: String(s(settings, 'entityId', config.haEntity)),
        service_data: s(settings, 'serviceData', null)
      });
      if (!reportResult(deck, ctx, res)) return false;
      // Only the requested service tells us the resulting state; 'toggle' has no
      // answer, so that one flips the remembered state.
      let applied;
      if (service === 'turn_on') applied = 1;
      else if (service === 'turn_off') applied = 0;
      else applied = keyState(ctx) === 1 ? 0 : 1;
      applyState(deck, ctx, applied);
      persistState(deck, ctx, settings, applied);
      return true;
    },

    async 'com.alex.tikbox.rotatornext'(settings, deck, ctx) {
      return reportResult(deck, ctx, await callTikBox('/api/overlay/rotator/next', 'POST'), 'Next');
    },

    async 'com.alex.tikbox.goalprogress'(settings, deck, ctx) {
      const res = await callTikBox('/api/actions/goals/update', 'POST', {
        goal_key: String(s(settings, 'goalKey', config.goalKey)),
        increment: Number(s(settings, 'increment', 1))
      });
      return reportResult(deck, ctx, res, 'Goal +');
    },

    async 'com.alex.tikbox.pointstopup'(settings, deck, ctx) {
      const userId = encodeURIComponent(String(s(settings, 'userId', config.pointsUserId)));
      const res = await callTikBox(`/api/points/${userId}/adjust`, 'POST', {
        points_delta: Number(s(settings, 'pointsDelta', config.pointsDelta)),
        reason: String(s(settings, 'reason', 'streamdeck_topup'))
      });
      return reportResult(deck, ctx, res, 'Topped up');
    },

    async 'com.alex.tikbox.simgift'(settings, deck, ctx) {
      const res = await callTikBox('/api/simulator/gift', 'POST', {
        username: String(s(settings, 'username', 'SimGiftUser')),
        user_id: 'sim_gift_sd',
        gift_name: String(s(settings, 'giftName', 'Rose')),
        combo_count: Number(s(settings, 'comboCount', 1))
      });
      return reportResult(deck, ctx, res, 'Gift');
    },

    async 'com.alex.tikbox.simfollow'(settings, deck, ctx) {
      const res = await callTikBox('/api/simulator/follow', 'POST', {
        username: String(s(settings, 'username', 'SimFollowUser')),
        user_id: 'sim_follow_sd'
      });
      return reportResult(deck, ctx, res, 'Follow');
    },

    async 'com.alex.tikbox.simlike'(settings, deck, ctx) {
      // SimulateLikeRequest takes only username + like_count
      const res = await callTikBox('/api/simulator/like', 'POST', {
        username: String(s(settings, 'username', 'SimLikeUser')),
        like_count: Number(s(settings, 'likeCount', 10))
      });
      return reportResult(deck, ctx, res, 'Like');
    },

    async 'com.alex.tikbox.simchat'(settings, deck, ctx) {
      const res = await callTikBox('/api/simulator/chat', 'POST', {
        username: String(s(settings, 'username', 'SimChatUser')),
        user_id: 'sim_chat_sd',
        comment: String(s(settings, 'comment', '!points'))
      });
      return reportResult(deck, ctx, res, 'Chat');
    },

    async 'com.alex.tikbox.sceneswitch'(settings, deck, ctx) {
      const res = await callTikBox('/api/actions/trigger', 'POST', {
        action_type: 'obs_scene',
        parameters: { scene_name: String(s(settings, 'sceneName', config.sceneName)) }
      });
      return reportResult(deck, ctx, res, 'Scene');
    },

    async 'com.alex.tikbox.webhookfire'(settings, deck, ctx) {
      const url = String(s(settings, 'url', config.webhookUrl));
      if (!url) {
        log('warn', 'webhook url not configured');
        if (deck && deck.showAlert) deck.showAlert(ctx);
        if (deck && deck.setTitle) deck.setTitle(ctx, 'No URL');
        return false;
      }
      const res = await callTikBox('/api/actions/trigger', 'POST', {
        action_type: 'webhook',
        parameters: { url, method: 'POST', payload: { source: 'streamdeck' } }
      });
      return reportResult(deck, ctx, res, 'Fired');
    },

    async 'com.alex.tikbox.overlayvis'(settings, deck, ctx) {
      // Ask the backend what is true rather than trusting the key's own state:
      // the flag is persisted there and every overlay follows it.
      const current = await callTikBox('/api/overlay/visibility', 'GET');
      if (current.unauthorized) return reportResult(deck, ctx, current);
      if (!current.ok || !current.data || typeof current.data.visible !== 'boolean') {
        if (deck && deck.showAlert) deck.showAlert(ctx);
        return false;
      }
      const visible = !current.data.visible;
      const res = await callTikBox('/api/overlay/visibility', 'POST', { visible });
      if (!reportResult(deck, ctx, res)) return false;
      // The response is authoritative; never paint what we merely asked for.
      const applied = (res.data && typeof res.data.visible === 'boolean') ? res.data.visible : visible;
      // States: 0 = Showing, 1 = Hidden.
      applyState(deck, ctx, applied ? 0 : 1);
      if (deck && deck.setTitle) deck.setTitle(ctx, applied ? 'Showing' : 'Hidden');
      return true;
    },






    async 'com.alex.tikbox.auctioncancel'(settings, deck, ctx) {
      return reportResult(deck, ctx, await callTikBox('/api/actions/auction/cancel', 'POST'), 'Cancelled');
    },





    async 'com.alex.tikbox.thronecrown'(settings, deck, ctx) {
      return reportResult(deck, ctx, await callTikBox('/api/actions/throne/crown', 'POST'), 'Crowned');
    },

    async 'com.alex.tikbox.ttsblacklist'(settings, deck, ctx) {
      // Filter On is state 0 (the icon convention the manifest declares); read the
      // real persisted flag rather than deriving it from a stale key state.
      const current = await callTikBox('/api/v1/tts/blacklist/enabled', 'GET');
      if (current.unauthorized) return reportResult(deck, ctx, current);
      if (!current.ok || !current.data || typeof current.data.enabled !== 'boolean') {
        if (deck && deck.showAlert) deck.showAlert(ctx);
        return false;
      }
      const enabled = !current.data.enabled;
      const res = await callTikBox('/api/v1/tts/blacklist/enabled', 'POST', { enabled });
      if (!reportResult(deck, ctx, res)) return false;
      const applied = (res.data && typeof res.data.enabled === 'boolean') ? res.data.enabled : enabled;
      applyState(deck, ctx, applied ? 0 : 1);
      if (deck && deck.setTitle) deck.setTitle(ctx, applied ? 'On' : 'Off');
      return true;
    },

    async 'com.alex.tikbox.alertstest'(settings, deck, ctx) {
      const alertType = (settings && settings.alertType) || 'follow';
      return reportResult(deck, ctx, await callTikBox('/api/alerts/test', 'POST', { alert_type: alertType }), 'Fired');
    },

    async 'com.alex.tikbox.goalreset'(settings, deck, ctx) {
      const kind = (settings && settings.goalResetKind) || 'all';
      return reportResult(deck, ctx, await callTikBox('/api/actions/goals/reset', 'POST', { kind }), `Reset ${kind}`);
    },

    async 'com.alex.tikbox.auctionextend'(settings, deck, ctx) {
      const seconds = Number((settings && settings.auctionExtendSeconds) || 30);
      return reportResult(deck, ctx, await callTikBox('/api/actions/auction/extend', 'POST', { seconds }), `+${seconds}s`);
    },

    async 'com.alex.tikbox.ttsvoice'(settings, deck, ctx) {
      const voice = (settings && settings.ttsVoice) || 'piper_en';
      return reportResult(deck, ctx, await callTikBox('/api/v1/tts/voice', 'POST', { voice }), voice);
    },

    async 'com.alex.tikbox.ttsclear'(settings, deck, ctx) {
      return reportResult(deck, ctx, await callTikBox('/api/v1/tts/queue/clear', 'POST'), 'Cleared');
    },

    async 'com.alex.tikbox.simclear'(settings, deck, ctx) {
      return reportResult(deck, ctx, await callTikBox('/api/simulator/events/clear', 'POST'), 'Cleared');
    },

    async 'com.alex.tikbox.alertsmute'(settings, deck, ctx) {
      // The overlay reads mute from the backend; read it back so pressing twice
      // unmutes rather than muting again.
      const current = await callTikBox('/api/alerts/state', 'GET');
      if (current.unauthorized) return reportResult(deck, ctx, current);
      if (!current.ok || !current.data || typeof current.data.muted !== 'boolean') {
        if (deck && deck.showAlert) deck.showAlert(ctx);
        return false;
      }
      const muted = !current.data.muted;
      const res = await callTikBox('/api/alerts/mute', 'POST', { muted });
      if (!reportResult(deck, ctx, res)) return false;
      const applied = (res.data && typeof res.data.muted === 'boolean') ? res.data.muted : muted;
      applyState(deck, ctx, applied ? 1 : 0);
      if (deck && deck.setTitle) deck.setTitle(ctx, applied ? 'Muted' : 'Alerts');
      return true;
    },

    async 'com.alex.tikbox.alertsvolume'(settings, deck, ctx) {
      // The key carries no value of its own: Settings.volume (0-100) sets it, and
      // an unconfigured key sends the full-volume default rather than erroring.
      const raw = Number(s(settings, 'volume', config.alertsVolume));
      const volume = Number.isFinite(raw) ? Math.max(0, Math.min(100, Math.round(raw))) : 100;
      const res = await callTikBox('/api/alerts/volume', 'POST', { volume });
      if (!reportResult(deck, ctx, res)) return false;
      if (deck && deck.setTitle) deck.setTitle(ctx, `Vol ${volume}`);
      return true;
    },

    async 'com.alex.tikbox.eventfeedclear'(settings, deck, ctx) {
      return reportResult(deck, ctx, await callTikBox('/api/overlay/eventfeed/clear', 'POST'), 'Feed Clear');
    },

    async 'com.alex.tikbox.eventfeedpause'(settings, deck, ctx, state) {
      const paused = state === 1 ? false : true;
      const res = await callTikBox('/api/overlay/eventfeed/pause', 'POST', { paused });
      if (!reportResult(deck, ctx, res)) return false;
      if (deck && deck.setState) deck.setState(ctx, paused ? 1 : 0);
      if (deck && deck.setTitle) deck.setTitle(ctx, paused ? 'Feed Off' : 'Feed On');
      return true;
    },

    async 'com.alex.tikbox.auctionclose'(settings, deck, ctx) {
      return reportResult(deck, ctx, await callTikBox('/api/actions/auction/close', 'POST'), 'Closed');
    },

    async 'com.alex.tikbox.wheelreset'(settings, deck, ctx) {
      return reportResult(deck, ctx, await callTikBox('/api/actions/wheel/reset', 'POST'), 'Wheel');
    },

    async 'com.alex.tikbox.rotatorpause'(settings, deck, ctx, state) {
      const paused = state === 1 ? false : true;
      const res = await callTikBox('/api/overlay/rotator/pause', 'POST', { paused });
      if (!reportResult(deck, ctx, res)) return false;
      if (deck && deck.setState) deck.setState(ctx, paused ? 1 : 0);
      if (deck && deck.setTitle) deck.setTitle(ctx, paused ? 'Rot Off' : 'Rotating');
      return true;
    },

    async 'com.alex.tikbox.seasonreset'(settings, deck, ctx) {
      // Destructive: wipes every balance and there is no undo. The route demands
      // {"confirm": true}, so the key arms first and only fires on a second press
      // inside CONFIRM_WINDOW_MS. A lone stray press expires and resets nothing.
      // Settings.confirm === true opts into single-press for a scripted rehearsal.
      const preConfirmed = !!(settings && (settings.confirm === true || settings.confirm === 'true'));
      const now = Date.now();
      const armedAt = seasonResetArmed.get(ctx);
      const armed = armedAt !== undefined && now - armedAt < CONFIRM_WINDOW_MS;
      if (!preConfirmed && !armed) {
        seasonResetArmed.set(ctx, now);
        if (deck && deck.setTitle) deck.setTitle(ctx, 'Press again');
        log('warn', 'season reset armed: a second press within 2s wipes every balance');
        return true; // handled: the key is armed, nothing was reset
      }
      seasonResetArmed.delete(ctx);
      const res = await callTikBox('/api/points/season/reset', 'POST', { confirm: true });
      return reportResult(deck, ctx, res, 'Season');
    },


  };

  async function handleAction(deck, ctx, actionUUID, settings, state) {
    const handler = HANDLERS[actionUUID];
    if (!handler) {
      log('error', `no handler for action ${actionUUID}`);
      if (deck && deck.showAlert) deck.showAlert(ctx);
      return false;
    }
    try {
      // A caller that knows the state (willAppear, didReceiveSettings) seeds it;
      // otherwise the per-context memory is the only honest source, never a 0
      // default that repeats the previous press forever.
      if (typeof state === 'number') keyStates.set(ctx, state === 1 ? 1 : 0);
      return await handler(settings || {}, deck, ctx, keyState(ctx));
    } catch (err) {
      log('error', `action ${actionUUID} threw:`, { message: redact(err && err.message) });
      if (deck && deck.showAlert) deck.showAlert(ctx);
      return false;
    }
  }

  // ---------------------------------------------------------------- sdk glue
  const ACTION_STATE = {};

  function makeDeck(ws, uuid, actionId) {
    return {
      setTitle(ctx, title) {
        log('info', `${actionId} title=${redact(title)}`);
        if (ws && ws.readyState === 1) {
          ws.send(JSON.stringify({ event: 'setTitle', context: ctx, payload: { title: redact(title), target: 0 } }));
        }
      },
      setState(ctx, state) {
        ACTION_STATE[actionId] = state;
        if (ws && ws.readyState === 1) {
          ws.send(JSON.stringify({ event: 'setState', context: ctx, payload: { state } }));
        }
      },
      showAlert(ctx) {
        if (ws && ws.readyState === 1) {
          ws.send(JSON.stringify({ event: 'showAlert', context: ctx }));
        }
      },
      setSettings(ctx, settings) {
        if (ws && ws.readyState === 1) {
          ws.send(JSON.stringify({ event: 'setSettings', context: ctx, payload: settings }));
        }
      }
    };
  }

  function bootstrap(win) {
    let websocket = null;
    let pluginUUID = null;

    function connectTikBoxWs() {
      try {
        const wsUrl = config.baseUrl.replace(/^http/, 'ws') + '/events/ws';
        const sock = new win.WebSocket(wsUrl);
        sock.onopen = () => log('info', 'connected to TikBox event bus');
        sock.onclose = () => {
          log('warn', 'TikBox WS closed, retrying in 3s');
          win.setTimeout(connectTikBoxWs, 3000);
        };
        sock.onerror = () => log('warn', 'TikBox WS error');
      } catch (e) {
        log('warn', 'TikBox WS unavailable');
      }
    }

    win.connectElgatoStreamDeckSocket = function (inPort, inPluginUUID, inRegisterEvent) {
      pluginUUID = inPluginUUID;
      websocket = new win.WebSocket(`ws://127.0.0.1:${inPort}`);
      const socket = websocket;
      socket.onopen = () => {
        socket.send(JSON.stringify({ event: inRegisterEvent, uuid: inPluginUUID }));
        connectTikBoxWs();
        // paint the status key from real backend state rather than deck state
        callTikBox('/healthz', 'GET').then((res) => {
          log('info', `backend health: ${res.ok ? 'up' : 'down'} (${res.status})`);
        });
      };
      socket.onmessage = (ev) => {
        let msg;
        try {
          msg = JSON.parse(ev.data);
        } catch (e) {
          return;
        }
        const msgSettings = msg.payload && msg.payload.settings;
        if (msg.event === 'willAppear' || msg.event === 'didReceiveSettings') {
          // Seed from what the key itself persisted, then replace it with backend
          // truth wherever a state route exists. Never assume 0.
          const seeded = msgSettings && Number(msgSettings.tikboxState) === 1 ? 1 : 0;
          keyStates.set(msg.context, seeded);
          const deck = makeDeck(socket, pluginUUID, msg.action);
          if (deck.setState) deck.setState(msg.context, seeded);
          refreshKeyState(deck, msg.context, msg.action);
          return;
        }
        if (msg.event !== 'keyDown') return;
        const deck = makeDeck(socket, pluginUUID, msg.action);
        handleAction(deck, msg.context, msg.action, msgSettings, undefined);
      };
    };

    /**
     * Replace a key's remembered state with the backend's for the keys whose
     * state the backend owns. Fire-and-forget: a failed read leaves the seeded
     * value in place instead of painting a guess.
     */
    async function refreshKeyState(deck, ctx, actionUUID) {
      try {
        if (actionUUID === 'com.alex.tikbox.alertsmute') {
          const res = await callTikBox('/api/alerts/state', 'GET');
          if (res.ok && res.data && typeof res.data.muted === 'boolean') {
            applyState(deck, ctx, res.data.muted ? 1 : 0);
          }
        } else if (actionUUID === 'com.alex.tikbox.ttsmute') {
          const res = await callTikBox('/api/v1/tts/mute', 'GET');
          if (res.ok && res.data && typeof res.data.muted === 'boolean') {
            applyState(deck, ctx, res.data.muted ? 1 : 0);
          }
        } else if (actionUUID === 'com.alex.tikbox.ttsblacklist') {
          const res = await callTikBox('/api/v1/tts/blacklist/enabled', 'GET');
          if (res.ok && res.data && typeof res.data.enabled === 'boolean') {
            applyState(deck, ctx, res.data.enabled ? 0 : 1);
          }
        }
      } catch (e) {
        log('warn', 'state refresh failed; keeping seeded state');
      }
    }

    // config.json is a sibling file; absent is fine (token stays unconfigured)
    const loadConfig = (done) => {
      const finish = (json) => {
        applyConfig(json, {});
        const file = tokenFilePath();
        readTokenFile(file, (text, why) => {
          if (typeof text === 'string') {
            applyConfig(json, {}, text);
          } else {
            // Say why and where, never what. If nothing else supplied a token the
            // next request carries no Authorization header and the key fails closed.
            log('warn', `token file not readable: ${file || '(no path resolved)'} (${why || 'unknown'})`);
          }
          log('info', `admin token source: ${tokenSource}`);
          if (!tokenConfigured) {
            log('warn', 'failing closed: no admin token, keys will answer No token');
          }
          done();
        });
      };
      try {
        win
          .fetch('config.json')
          .then((r) => (r.ok ? r.json() : null))
          .then(finish)
          .catch(() => {
            log('warn', 'config.json not readable; using defaults (missing token)');
            finish(null);
          });
      } catch (e) {
        finish(null);
      }
    };
    loadConfig(() => {
      if (!tokenConfigured) return;
      // Boot-time proof that the configured credential is accepted, with one
      // non-secret field name so the log shows what was read. Read-only.
      callTikBox('/api/ingest/status', 'GET')
        .then((res) => {
          const fields = res && res.data && typeof res.data === 'object' ? Object.keys(res.data) : [];
          log('info', `ingest status: HTTP ${res.status}` +
            (fields.length ? ` (fields: ${fields.slice(0, 6).join(', ')})` : ''));
        })
        .catch(() => log('warn', 'ingest status: request failed'));
    });
  }

  const api = {
    DEFAULT_CONFIG,
    ROUTES,
    applyConfig,
    tokenFilePath,
    readTokenFile,
    getConfig,
    hasToken,
    buildHeaders,
    callTikBox,
    handleAction,
    reportResult,
    redact,
    setFetch,
    log,
    HANDLERS
  };

  root.TikBox = api;
  if (typeof module !== 'undefined' && module.exports) {
    module.exports = api;
  } else if (typeof window !== 'undefined') {
    bootstrap(window);
  }
})(typeof globalThis !== 'undefined' ? globalThis : this);
