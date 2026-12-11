/**
 * TikBox Overlay Client Library
 * Handles WebSocket reconnection, event dispatching, and sound playback.
 */

/**
 * Build the overlay WebSocket URL from the page that served the overlay.
 *
 * Same-origin, always: an https page gets wss, an http page gets ws, and the
 * page's own port is used when it has one. Nothing is hardcoded, so the socket
 * survives the production TLS vhost. The old form pointed at the backend port with
 * the http scheme, which is mixed content on an https page (blocked by Chromium) and
 * named a port the API never publishes off-box, so every overlay connected to nothing.
 *
 * Pure and DOM-free so it is testable in plain Node: pass any location-like
 * object (`{ protocol, hostname, port }`).
 *
 * The location is REQUIRED. It used to default to `ws://localhost/ws` when
 * omitted, which is the same mixed-content class of bug that blanked every
 * overlay: a silent wrong URL instead of an error. A missing or partial
 * location now throws, so a new widget that forgets it fails loudly at load.
 */
function resolveWsUrl(override, loc) {
  if (override) return override;
  if (!loc || typeof loc !== 'object') {
    throw new Error(
      'resolveWsUrl() requires a location object - pass window.location, e.g. resolveWsUrl(undefined, window.location)'
    );
  }
  if (!loc.hostname) {
    throw new Error(
      'resolveWsUrl() requires loc.hostname - pass the real page location (window.location), not a partial object'
    );
  }
  if (loc.protocol !== 'http:' && loc.protocol !== 'https:') {
    throw new Error(
      `resolveWsUrl() requires an http: or https: page, got "${loc.protocol}" - pass window.location`
    );
  }
  const scheme = loc.protocol === 'https:' ? 'wss:' : 'ws:';
  const port = loc.port ? `:${loc.port}` : '';
  return `${scheme}//${loc.hostname}${port}/ws`;
}

/**
 * The CSS visibility value an overlay takes for the operator's show/hide flag.
 * Pure and DOM-free so the contract is testable in plain Node.
 */
function visibilityStyle(visible) {
  return visible === false ? 'hidden' : '';
}

/** Apply the flag to a document. Never throws; a widget without a body is fine. */
function applyOverlayVisibility(doc, visible) {
  if (!doc) return;
  const el = doc.body || doc.documentElement;
  if (el && el.style) el.style.visibility = visibilityStyle(visible);
}

/**
 * Control frames: operator state every overlay must follow, whatever stream it
 * shows. They carry no stream_id today, but a page scoped to one stream must
 * never lose its visibility/mute/volume/status updates even if one ever does.
 */
const CONTROL_FRAMES = new Set([
  'overlay_visibility',
  'alerts_mute',
  'alerts_volume',
  'clear_overlays',
  'state',
  'status',
  'ping',
  'pong',
]);

/**
 * Read `?stream=` once from a location's search string.
 *
 * Absent, empty or ``all`` means unscoped -- the compatibility rule that keeps
 * an existing OBS browser source working, and never blank, once a second stream
 * exists. Any other value is a stream id to scope to.
 */
function readStreamScope(search) {
  let raw = null;
  try {
    raw = new URLSearchParams(search || '').get('stream');
  } catch (e) {
    raw = null;
  }
  raw = (raw || '').trim();
  if (!raw || raw === 'all') return null;
  return raw;
}

/**
 * Decide whether a frame belongs on a page scoped to ``scope``.
 *
 * ``scope`` null (no parameter / ``all``) accepts everything: the unscoped page
 * behaves exactly as before. Otherwise a frame passes when it carries no
 * ``stream_id`` (old daemon, or a control frame) or when the id matches.
 * Control frames are never dropped, whatever their shape.
 */
function acceptsStreamFrame(msg, scope) {
  if (!scope || scope === 'all') return true;
  if (!msg || typeof msg !== 'object') return true;
  const type = msg.event_type || msg.type;
  if (type && CONTROL_FRAMES.has(type)) return true;
  if (!msg.stream_id) return true;
  return msg.stream_id === scope;
}

/**
 * The gift's real diamond count, or 0 when the frame carries none.
 *
 * Mirrors the backend's `_known_diamond_count`: `diamond_count` (v3) with the
 * legacy `diamonds` alias as fallback; null, malformed and negative values are
 * 0. An unpriced gift is worth zero diamonds to the backend, so it must be
 * worth zero here too -- never a fabricated 1.
 */
function giftDiamonds(payload) {
  const data = payload || {};
  let raw = data.diamond_count;
  if (raw === undefined || raw === null) raw = data.diamonds;
  const n = Number(raw);
  return Number.isFinite(n) ? Math.max(0, Math.floor(n)) : 0;
}

class TikBoxOverlay {
  constructor(options = {}) {
    this.wsUrl = resolveWsUrl(
      options.wsUrl,
      typeof window !== 'undefined' ? window.location : undefined
    );
    // Client-side stream scoping. The backend broadcasts every event to every
    // client on purpose; the page decides which stream it follows.
    this.stream = readStreamScope(
      typeof window !== 'undefined' && window.location ? window.location.search : ''
    );
    this.handlers = {};
    this.reconnectInterval = options.reconnectInterval || 3000;
    this.audioContext = null;
    this.ws = null;
    // Playback level for alerts (0..1) and a hard mute, driven by the backend
    // alerts_mute / alerts_volume frames so one operator control reaches every
    // overlay on every OBS browser source.
    this.volume = 1;
    this.muted = false;
    this.visibility = true;
    this.installVisibility();
    this.showStreamBadge();
    this.init();
  }

  /**
   * Label the corner with the stream this page follows, so two OBS browser
   * sources can be told apart at a glance. Scoped pages only: an unscoped page
   * looks exactly as it does today. Purely visual -- no widget geometry changes.
   */
  showStreamBadge() {
    if (!this.stream || typeof document === 'undefined' || !document.body) return this;
    const tag = document.createElement('div');
    tag.textContent = `stream: ${this.stream}`;
    tag.setAttribute('data-tikbox-stream', this.stream);
    tag.style.cssText =
      'position:fixed;right:.5rem;bottom:.5rem;z-index:2147483647;' +
      'font:11px/1.4 ui-monospace,SFMono-Regular,Menlo,monospace;letter-spacing:.04em;' +
      'color:#fff;background:rgba(0,0,0,.55);padding:.15rem .4rem;border-radius:3px;' +
      'pointer-events:none;user-select:none;';
    document.body.appendChild(tag);
    return this;
  }

  /**
   * Honour the operator's overlay show/hide bit.
   *
   * Reads the persisted flag once on load (so a fresh OBS browser source starts
   * hidden when the operator left it hidden) and follows every live
   * `overlay_visibility` frame. Every widget loads this library, so one control
   * reaches all of them, the same way `clear_overlays` does.
   */
  installVisibility() {
    this.on('overlay_visibility', (e) => {
      this.visibility = !(e && e.visible === false);
      if (typeof document !== 'undefined') applyOverlayVisibility(document, this.visibility);
    });
    if (typeof document === 'undefined' || typeof fetch !== 'function') return this;
    const load = () => {
      fetch('/api/overlay/visibility')
        .then((r) => (r.ok ? r.json() : null))
        .then((d) => {
          if (d && typeof d.visible === 'boolean') {
            this.visibility = d.visible;
            applyOverlayVisibility(document, d.visible);
          }
        })
        .catch(() => {});
    };
    if (document.readyState === 'loading') {
      document.addEventListener('DOMContentLoaded', load);
    } else {
      load();
    }
    return this;
  }

  init() {
    this.connect();
  }

  connect() {
    try {
      this.ws = new WebSocket(this.wsUrl);

      this.ws.onopen = () => {
        console.log(`[TikBox] Connected to WebSocket at ${this.wsUrl}`);
      };

      this.ws.onmessage = (event) => {
        try {
          const payload = JSON.parse(event.data);
          this.handleMessage(payload);
        } catch (e) {
          console.error('[TikBox] JSON parse error:', e);
        }
      };

      this.ws.onclose = () => {
        console.warn(`[TikBox] WebSocket closed. Reconnecting in ${this.reconnectInterval}ms...`);
        setTimeout(() => this.connect(), this.reconnectInterval);
      };

      this.ws.onerror = (err) => {
        console.error('[TikBox] WebSocket error:', err);
        this.ws.close();
      };
    } catch (e) {
      console.error('[TikBox] Connection error:', e);
      setTimeout(() => this.connect(), this.reconnectInterval);
    }
  }

  /** Set playback level (0..1); the alerts_volume frame maps 0-100 onto this. */
  setVolume(level) {
    const n = Number(level);
    this.volume = Number.isFinite(n) ? Math.max(0, Math.min(1, n)) : 1;
    return this;
  }

  /** Hard-mute every synthesized cue; the alerts_mute frame drives this. */
  setMuted(muted) {
    this.muted = !!muted;
    return this;
  }

  on(eventType, callback) {
    if (!this.handlers[eventType]) {
      this.handlers[eventType] = [];
    }
    this.handlers[eventType].push(callback);
    return this;
  }

  handleMessage(msg) {
    // One stream per page: drop frames that belong to another stream before any
    // handler sees them, wildcard included.
    if (!acceptsStreamFrame(msg, this.stream)) return;
    const eventType = msg.event_type || msg.type;
    if (this.handlers['*']) {
      this.handlers['*'].forEach(cb => cb(msg));
    }
    if (eventType && this.handlers[eventType]) {
      this.handlers[eventType].forEach(cb => cb(msg));
    }
  }

  // Audio helper using Web Audio API synthesis for standalone reliability
  playSound(type = 'bell') {
    try {
      if (!this.audioContext) {
        const AudioCtx = window.AudioContext || window.webkitAudioContext;
        this.audioContext = new AudioCtx();
      }
      if (this.audioContext.state === 'suspended') {
        this.audioContext.resume();
      }
      const ctx = this.audioContext;
      if (this.muted || this.volume <= 0) return;
      const osc = ctx.createOscillator();
      const gain = ctx.createGain();
      const master = ctx.createGain();
      master.gain.value = Math.max(0, Math.min(1, this.volume));

      osc.connect(gain);
      gain.connect(master);
      master.connect(ctx.destination);

      const now = ctx.currentTime;
      if (type === 'bell' || type === 'gift') {
        osc.type = 'sine';
        osc.frequency.setValueAtTime(587.33, now); // D5
        osc.frequency.exponentialRampToValueAtTime(880.0, now + 0.1); // A5
        gain.gain.setValueAtTime(0.3, now);
        gain.gain.exponentialRampToValueAtTime(0.001, now + 0.6);
        osc.start(now);
        osc.stop(now + 0.6);
      } else if (type === 'fanfare' || type === 'big_gift') {
        osc.type = 'triangle';
        osc.frequency.setValueAtTime(523.25, now); // C5
        osc.frequency.setValueAtTime(659.25, now + 0.15); // E5
        osc.frequency.setValueAtTime(783.99, now + 0.3); // G5
        osc.frequency.setValueAtTime(1046.50, now + 0.45); // C6
        gain.gain.setValueAtTime(0.4, now);
        gain.gain.exponentialRampToValueAtTime(0.001, now + 1.2);
        osc.start(now);
        osc.stop(now + 1.2);
      } else if (type === 'pop') {
        osc.type = 'sine';
        osc.frequency.setValueAtTime(400, now);
        osc.frequency.exponentialRampToValueAtTime(80, now + 0.08);
        gain.gain.setValueAtTime(0.2, now);
        gain.gain.exponentialRampToValueAtTime(0.001, now + 0.08);
        osc.start(now);
        osc.stop(now + 0.08);
      }
    } catch (e) {
      console.warn('Audio playback error', e);
    }
  }
}

/* ------------------------------------------------------------------ *
 * Shared safe-rendering helpers (XSS + avatar-beacon defence)
 *
 * Every overlay widget loads this file, so escaping, text-node building and
 * avatar validation live here exactly once. Event data from a public TikTok
 * live chat is untrusted: it must never be interpolated into an HTML string,
 * and avatar URLs must never be fetched from a host the operator did not pick.
 * ------------------------------------------------------------------ */

const DEFAULT_AVATAR = '/overlays/avatar-fallback.svg';

const SAFE_AVATAR_SUFFIXES = ['.tiktokcdn.com', '.tiktokcdn-us.com', '.ibytedtos.com'];
const SAFE_AVATAR_EXACT = ['p16-sign.tiktokcdn-us.com'];

/** Escape a string for the rare case it must sit in an HTML string context. */
function escapeHtml(value) {
  return String(value == null ? '' : value).replace(/[&<>"']/g, (ch) => ({
    '&': '&amp;',
    '<': '&lt;',
    '>': '&gt;',
    '"': '&quot;',
    "'": '&#39;'
  }[ch]));
}

/** Assign text to an element without ever parsing it as HTML. */
function setText(el, value) {
  if (!el) return el;
  el.textContent = value == null ? '' : String(value);
  return el;
}

/** Create an element with an optional class and text content (text only). */
function makeEl(tag, className, text) {
  const el = document.createElement(tag);
  if (className) el.className = className;
  if (text != null) el.textContent = String(text);
  return el;
}

const SVG_NS = 'http://www.w3.org/2000/svg';

/**
 * Turn a static SVG markup string into a live SVG node.
 *
 * The namespace is the whole point. Parsed as XML, a string without an
 * `xmlns` declaration produces elements in NO namespace: the browser makes an
 * inert HTMLUnknownElement named "svg", gives it a box from the CSS (so
 * getBoundingClientRect() reports a width and nothing looks wrong in layout)
 * and paints none of it. That is how the rank medals and the count icons
 * silently vanished while their cells stayed the right size. Measured proof
 * before the fix: namespaceURI null, constructor "Element", zero paint.
 *
 * So the markup must declare `xmlns="http://www.w3.org/2000/svg"` and this
 * function refuses to hand back a node that is not in the SVG namespace. It
 * throws instead of returning something inert, because a silent no-op here
 * reaches air as a blank rank.
 *
 * Static markup only: the string is parsed as XML (no HTML-parser sink), so
 * live chat text must still go through setText()/buildTextFragment().
 */
function svgFromMarkup(markup) {
  const doc = new DOMParser().parseFromString(String(markup), 'image/svg+xml');
  const root = doc && doc.documentElement;
  if (!root || doc.querySelector('parsererror') || root.namespaceURI !== SVG_NS) {
    throw new Error(
      'svgFromMarkup: markup did not parse into an SVG node - declare xmlns="' + SVG_NS + '" on the <svg> element'
    );
  }
  return document.importNode(root, true);
}

/**
 * Build a DocumentFragment from a list of parts. A part is either a plain
 * string or { text, strong: true } to keep the bold emphasis the alert/gift
 * copy uses. All text is inserted as text nodes, never parsed as HTML.
 */
function buildTextFragment(parts) {
  const frag = document.createDocumentFragment();
  (parts || []).forEach((part) => {
    if (part && typeof part === 'object') {
      if (part.strong) frag.appendChild(makeEl('strong', null, part.text));
      else frag.appendChild(document.createTextNode(part.text == null ? '' : String(part.text)));
    } else {
      frag.appendChild(document.createTextNode(part == null ? '' : String(part)));
    }
  });
  return frag;
}

/** True only for an https URL on a TikTok CDN host. */
function isSafeAvatarUrl(url) {
  if (typeof url !== 'string' || url.length === 0 || url.length > 2048) return false;
  let parsed;
  try {
    parsed = new URL(url);
  } catch (e) {
    return false;
  }
  if (parsed.protocol !== 'https:') return false;
  const host = parsed.hostname.toLowerCase();
  if (SAFE_AVATAR_EXACT.indexOf(host) !== -1) return true;
  return SAFE_AVATAR_SUFFIXES.some((suffix) => host.endsWith(suffix));
}

/**
 * Return the URL only when it is a safe TikTok CDN avatar; otherwise return
 * the bundled local fallback so no request leaves the OBS machine.
 */
function safeAvatarUrl(url, fallback) {
  const fb = fallback || DEFAULT_AVATAR;
  return isSafeAvatarUrl(url) ? new URL(url).href : fb;
}

/** Validate a URL and assign it to an <img>, never trusting event data. */
function setAvatar(img, url, fallback) {
  if (!img) return img;
  img.src = safeAvatarUrl(url, fallback);
  return img;
}

const TikBoxSafe = {
  DEFAULT_AVATAR,
  SVG_NS,
  escapeHtml,
  setText,
  makeEl,
  buildTextFragment,
  svgFromMarkup,
  isSafeAvatarUrl,
  safeAvatarUrl,
  setAvatar
};

/**
 * Self-refresh on deploy.
 *
 * OBS's ``restart_when_active`` is dead code for obs-browser with
 * ``shutdown: false``: the CEF document survives a scene switch, so nothing
 * ever asks the page for new bytes and a deploy stays invisible until someone
 * refreshes the cache by hand. ``shutdown: true`` fixes that by blanking the
 * overlay for 1-2 s on every scene switch, which the operator would notice.
 *
 * So the document checks for itself. The server stamps this constant with the
 * id of the build it is serving (see ``/overlays/build.json``); every page
 * reloads once when that endpoint reports a different id, and does nothing at
 * all when it does not. A failed check is silently ignored: a deploy opportunity
 * missed is recoverable, a reload triggered by a broken endpoint is not.
 */
const TB_BUILD = "__TB_BUILD__";
const TB_BUILD_POLL_MS = 60000;
const TB_BUILD_FIRST_CHECK_MS = 5000;

/**
 * Start watching for a new build. Returns a handle with ``check`` and ``stop``,
 * or null outside a browser. All timers, fetch, document and location are
 * injectable so the behaviour is proven in Node without a browser.
 */
function startBuildWatch(options) {
  const opts = options || {};
  const win = opts.window || (typeof window !== 'undefined' ? window : null);
  const fetchImpl = opts.fetch || (typeof fetch === 'function' ? fetch : null);
  if (!win || !fetchImpl) return null;

  const doc = opts.document || win.document || null;
  const endpoint = opts.endpoint || '/overlays/build.json';
  const intervalMs = opts.intervalMs == null ? TB_BUILD_POLL_MS : opts.intervalMs;
  const firstCheckMs = opts.firstCheckMs == null ? TB_BUILD_FIRST_CHECK_MS : opts.firstCheckMs;
  const setTimer = opts.setTimeout || (win.setTimeout ? win.setTimeout.bind(win) : null);
  const setRepeating = opts.setInterval || (win.setInterval ? win.setInterval.bind(win) : null);
  const clearTimer = opts.clearTimeout || (win.clearTimeout ? win.clearTimeout.bind(win) : null);
  const clearRepeating = opts.clearInterval || (win.clearInterval ? win.clearInterval.bind(win) : null);

  // The id the document was served with. The placeholder survives only when
  // this file is read straight off disk (tests, file://), never when served.
  const injected = opts.build == null ? TB_BUILD : String(opts.build);
  let baseline = injected && injected.indexOf('__TB_BUILD__') === -1 ? injected : null;
  let timerFirst = null;
  let timerRepeat = null;

  const isVisible = () => !doc || doc.visibilityState === undefined || doc.visibilityState === 'visible';

  function handledBefore(build) {
    try {
      return !!(win.sessionStorage && win.sessionStorage.getItem('tikbox:build-reloaded') === build);
    } catch (e) {
      return false;
    }
  }

  function markHandled(build) {
    try {
      if (win.sessionStorage) win.sessionStorage.setItem('tikbox:build-reloaded', build);
    } catch (e) {
      // Storage can be blocked; the in-page baseline still prevents a loop.
    }
  }

  function stop() {
    if (timerFirst !== null && clearTimer) clearTimer(timerFirst);
    if (timerRepeat !== null && clearRepeating) clearRepeating(timerRepeat);
    timerFirst = null;
    timerRepeat = null;
  }

  function onBuild(build) {
    if (build === baseline) return;
    if (baseline === null) {
      // Served unstamped (plain file): adopt the first answer as the baseline,
      // so an unknown start can never cause a reload.
      baseline = build;
      return;
    }
    if (!isVisible()) return; // the next poll while visible picks it up
    if (handledBefore(build)) {
      // This page already reloaded for this build and came back with a stale
      // script from cache: never reload a second time for the same id.
      baseline = build;
      return;
    }
    markHandled(build);
    baseline = build;

    let cancelled = false;
    try {
      let event = null;
      if (typeof win.CustomEvent === 'function') {
        event = new win.CustomEvent('tikbox:build-changed', {
          detail: { build },
          cancelable: true,
        });
      } else if (typeof win.Event === 'function') {
        event = new win.Event('tikbox:build-changed', { cancelable: true });
      }
      if (event) cancelled = win.dispatchEvent(event) === false;
    } catch (e) {
      // A page that cannot dispatch still gets the reload below.
    }
    if (!cancelled && win.location && typeof win.location.reload === 'function') {
      win.location.reload();
    }
  }

  function check() {
    let pending;
    try {
      pending = fetchImpl(endpoint, { cache: 'no-store' });
    } catch (e) {
      return; // fail soft: a throwing fetch is just a missed check
    }
    if (!pending || typeof pending.then !== 'function') return;
    pending
      .then((response) => (response && response.ok ? response.json() : null))
      .then((data) => {
        if (!data || typeof data.build !== 'string' || !data.build) return;
        onBuild(data.build);
      })
      .catch(() => {
        // fail soft: 500s, offline, malformed JSON all mean "do nothing"
      });
  }

  if (setTimer) timerFirst = setTimer(check, firstCheckMs);
  if (setRepeating) timerRepeat = setRepeating(check, intervalMs);

  return {
    check,
    stop,
    get baseline() {
      return baseline;
    },
  };
}

if (typeof window !== 'undefined') {
  window.TikBoxOverlay = TikBoxOverlay;
  window.TikBoxSafe = TikBoxSafe;
  window.resolveWsUrl = resolveWsUrl;
  window.visibilityStyle = visibilityStyle;
  window.readStreamScope = readStreamScope;
  window.acceptsStreamFrame = acceptsStreamFrame;
  window.giftDiamonds = giftDiamonds;
  window.startBuildWatch = startBuildWatch;
  // Every widget page opts in here; no per-page markup and no visual change.
  if (typeof document !== 'undefined' && typeof fetch === 'function') startBuildWatch();
}
if (typeof module !== 'undefined' && module.exports) {
  module.exports = {
    TikBoxOverlay,
    TikBoxSafe,
    SVG_NS,
    svgFromMarkup,
    resolveWsUrl,
    visibilityStyle,
    applyOverlayVisibility,
    readStreamScope,
    acceptsStreamFrame,
    giftDiamonds,
    startBuildWatch,
    TB_BUILD_POLL_MS,
    TB_BUILD_FIRST_CHECK_MS,
  };
}
