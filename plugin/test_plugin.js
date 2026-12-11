/**
 * TikBox Stream Deck plugin test suite.
 *
 * Covers, in order:
 *   1. manifest shape and action list
 *   2. every action UUID resolves to a handler in app.js
 *   3. every States[i].Image is a real 144x144 PNG on disk
 *   4. every action is bound to a route that exists in backend/app/routers/
 *   5. auth: bearer header on every call, 401 shows an alert, token never logged
 *   6. deploy: sandbox write into /tmp/opencode, then assertions read back from disk
 *      (folder entry on Scenes 1, child page UUID resolves, occupied cell refused)
 *
 * Run: timeout 180 node test_plugin.js
 */
'use strict';

const fs = require('fs');
const path = require('path');
const os = require('os');
const assert = require('assert');
const { spawnSync } = require('child_process');

const PLUGIN_DIR = path.resolve(__dirname, 'com.alex.tikbox.sdPlugin');
const MANIFEST_PATH = path.join(PLUGIN_DIR, 'manifest.json');
const APP_PATH = path.join(PLUGIN_DIR, 'app.js');
const IMAGES_DIR = path.join(PLUGIN_DIR, 'Images');
const ROUTERS_DIR = path.resolve(__dirname, '..', 'backend', 'app', 'routers');
const DEPLOY_PATH = path.resolve(__dirname, 'deploy.js');

let checks = 0;
const failures = [];
function check(cond, msg) {
  checks++;
  try {
    assert(cond, msg);
  } catch (e) {
    failures.push(msg);
    throw e;
  }
}

function pngSize(file) {
  const buf = fs.readFileSync(file);
  if (buf.length < 24) return null;
  if (buf.readUInt32BE(0) !== 0x89504e47) return null;
  return { width: buf.readUInt32BE(16), height: buf.readUInt32BE(20), bytes: buf.length };
}

// ---------------------------------------------------------------- 1. manifest
console.log('1. manifest');
check(fs.existsSync(MANIFEST_PATH), 'manifest.json must exist');
const manifest = JSON.parse(fs.readFileSync(MANIFEST_PATH, 'utf8'));
check(manifest.SDKVersion === 2, 'SDKVersion must be 2');
check(Array.isArray(manifest.Actions), 'Actions must be an array');
check(manifest.Actions.length === 43, `expected 43 actions, got ${manifest.Actions.length}`);

const uuids = manifest.Actions.map((a) => a.UUID);
check(new Set(uuids).size === uuids.length, 'action UUIDs must be unique');
for (const action of manifest.Actions) {
  check(/^com\.alex\.tikbox\.[a-z0-9]+$/.test(action.UUID), `UUID malformed: ${action.UUID}`);
  check(!!action.Name && action.Name.length > 1, `${action.UUID}: Name must be set`);
  check(!!action.Tooltip, `${action.UUID}: Tooltip must be set`);
  check(Array.isArray(action.States) && action.States.length >= 1, `${action.UUID}: States required`);
  for (const [i, state] of action.States.entries()) {
    check(!!state.Name, `${action.UUID} state ${i}: Name must be set (change Name as well as Title)`);
    check(
      /^Images\/[a-z0-9_-]+\.png$/.test(state.Image || ''),
      `${action.UUID} state ${i}: Image must be Images/<slug>.png, got ${JSON.stringify(state.Image)}`
    );
  }
}
console.log(`   ✔ ${manifest.Actions.length} actions, unique UUIDs, named states`);

// ---------------------------------------------------------------- 2. handlers
console.log('2. app.js handlers');
check(fs.existsSync(APP_PATH), 'app.js must exist');
const TikBox = require(APP_PATH);
check(typeof TikBox.handleAction === 'function', 'app.js must export handleAction');

const handlerKeys = Object.keys(TikBox.HANDLERS);
for (const action of manifest.Actions) {
  check(typeof TikBox.HANDLERS[action.UUID] === 'function', `no handler in app.js for ${action.UUID}`);
}
for (const uuid of handlerKeys) {
  check(uuids.includes(uuid), `app.js has a handler for ${uuid}, which is not in the manifest`);
}
check(handlerKeys.length === uuids.length, `handler count ${handlerKeys.length} != manifest ${uuids.length}`);
console.log(`   ✔ every manifest action resolves to a handler`);

// ---------------------------------------------------------------- 3. art
console.log('3. key art');
const referenced = new Set();
for (const action of manifest.Actions) {
  for (const [i, state] of action.States.entries()) {
    const file = path.join(PLUGIN_DIR, state.Image);
    referenced.add(path.basename(state.Image));
    check(fs.existsSync(file), `${action.UUID} state ${i}: ${state.Image} missing on disk`);
    const size = pngSize(file);
    check(size !== null, `${action.UUID} state ${i}: ${state.Image} is not a PNG`);
    check(size.width === 144 && size.height === 144, `${action.UUID} state ${i}: expected 144x144, got ${size.width}x${size.height}`);
    check(size.bytes > 1024, `${action.UUID} state ${i}: ${state.Image} is only ${size.bytes} bytes (blank render)`);
  }
}
// folder entry art, used by deploy.js rather than the manifest
const entryArt = path.join(IMAGES_DIR, 'folder-tikbox.png');
check(fs.existsSync(entryArt), 'Images/folder-tikbox.png (folder entry art) missing');
const entrySize = pngSize(entryArt);
check(entrySize && entrySize.width === 144, 'folder entry art must be a 144x144 PNG');
check(fs.existsSync(path.join(IMAGES_DIR, 'plugin_icon.png')), 'Images/plugin_icon.png missing');
// no extensionless refs anywhere in the manifest
const rawManifest = fs.readFileSync(MANIFEST_PATH, 'utf8');
check(!/"Image":\s*"icons\//.test(rawManifest), 'manifest still references extensionless icons/ paths');
check(!/"Image":\s*"Images\/[^"]*"(?!)/.test(rawManifest.replace(/Images\/[a-z0-9_-]+\.png/g, 'OK')), 'manifest has a non-.png image ref');
console.log(`   ✔ ${referenced.size} referenced images, all 144x144 PNG`);

// ---------------------------------------------------------------- 4. routes
console.log('4. routes');
function parseRoutes(dir) {
  const routes = new Map();
  for (const file of fs.readdirSync(dir).filter((f) => f.endsWith('.py'))) {
    const lines = fs.readFileSync(path.join(dir, file), 'utf8').split('\n');
    const prefixes = {};
    for (const line of lines) {
      const m = /^(\w+)\s*=\s*APIRouter\(/.exec(line);
      if (m) {
        const p = /prefix="([^"]*)"/.exec(line);
        prefixes[m[1]] = p ? p[1] : '';
      }
    }
    lines.forEach((line, i) => {
      const m = /^\s*@(\w+)\.(get|post|put|delete|patch)\(\s*["']([^"']*)["']/.exec(line);
      if (!m) return;
      const prefix = prefixes[m[1]];
      if (prefix === undefined) return;
      // The decorator is only a real route if a def follows it. Skip further
      // decorators and blank lines; the first def is the handler.
      let handler = null;
      for (let j = i + 1; j < lines.length; j++) {
        const t = lines[j].trim();
        if (t === '' || t.startsWith('@')) continue;
        const d = /^(?:async\s+)?def\s+(\w+)/.exec(t);
        if (d) handler = d[1];
        break;
      }
      if (!handler) return;
      routes.set(`${m[2].toUpperCase()} ${prefix}${m[3]}`, { file, handler });
    });
  }
  return routes;
}
const routerRoutes = parseRoutes(ROUTERS_DIR);
check(routerRoutes.size > 20, `expected the router source to expose routes, parsed ${routerRoutes.size}`);

const declared = Object.entries(TikBox.ROUTES);
check(declared.length === manifest.Actions.length, `ROUTES has ${declared.length} entries for ${manifest.Actions.length} actions`);
for (const action of manifest.Actions) {
  check(!!TikBox.ROUTES[action.UUID], `${action.UUID} has no declared route`);
}
// Match by content, not by line. parseRoutes keys each decorator on its exact
// method and path, so a deleted route, a changed method or a changed path all
// drop the key and fail here. Inserting lines above a route cannot.
for (const [uuid, [method, routePath]] of declared) {
  const key = `${method} ${routePath}`;
  check(routerRoutes.has(key), `${uuid} targets ${key}, which no router declares`);
  const { file, handler } = routerRoutes.get(key);
  check(fs.existsSync(path.join(ROUTERS_DIR, file)),
    `${uuid}: ${key} is declared in ${file}, which is missing from backend/app/routers/`);
  check(!!handler, `${uuid}: ${key} in ${file} has no handler function below its decorator`);
}
console.log(`   ✔ ${declared.length} actions bound to ${new Set(declared.map((d) => d[1][1])).size} real routes`);

// The tooltip advertises a call; the handler must make that call. A wrong
// method in the tooltip sent operators looking for a route that is not the one
// that runs (ttsmute said POST, the key does GET).
const advertised = /\b(GET|POST|PUT|PATCH|DELETE)\s+(\/[A-Za-z0-9_\-/{}]+)/;
for (const action of manifest.Actions) {
  const match = advertised.exec(action.Tooltip || '');
  if (!match) continue;
  const route = TikBox.ROUTES[action.UUID];
  check(!!route, `${action.UUID}: tooltip advertises ${match[1]} ${match[2]} but the key has no route mapping`);
  check(
    route[0] === match[1] && route[1] === match[2],
    `${action.UUID}: tooltip advertises ${match[1]} ${match[2]} but the handler calls ${route[0]} ${route[1]}`
  );
}

// ---------------------------------------------------------------- 5. auth
console.log('5. auth');
const realConsole = { log: console.log, warn: console.warn, error: console.error };
const logLines = [];
function captureLogs() {
  for (const k of ['log', 'warn', 'error']) {
    console[k] = (...args) => logLines.push(args.map((a) => (typeof a === 'string' ? a : JSON.stringify(a))).join(' '));
  }
}
function restoreLogs() {
  console.log = realConsole.log;
  console.warn = realConsole.warn;
  console.error = realConsole.error;
}

function mockDeck() {
  const calls = { titles: [], states: [], alerts: 0, settings: [] };
  return {
    calls,
    setTitle: (ctx, t) => calls.titles.push(t),
    setState: (ctx, s) => calls.states.push(s),
    setSettings: (ctx, v) => calls.settings.push(v),
    showAlert: () => { calls.alerts += 1; }
  };
}

async function run() {
  // 5a. no token configured: still startable, no Authorization header sent
  TikBox.applyConfig({ baseUrl: 'http://backend.test' }, {});
  check(TikBox.hasToken() === false, 'no token must report hasToken() === false');
  check(TikBox.buildHeaders().Authorization === undefined, 'no token must not add an Authorization header');

  let seen = [];
  TikBox.setFetch(async (url, opts) => {
    seen.push({ url, opts });
    return { status: 200, ok: true, json: async () => ({ status: 'success' }) };
  });
  let res = await TikBox.callTikBox('/api/v1/tts/mute', 'POST', { muted: true });
  check(res.ok === true, 'a 200 must be reported as ok');
  check(seen[0].opts.headers.Authorization === undefined, 'request without a token must carry no bearer header');

  // 5b. token from config file is attached to every call, reads included
  const token = 'tok-abc-1234567890';
  TikBox.applyConfig({ baseUrl: 'http://backend.test', adminToken: token }, {});
  check(TikBox.hasToken() === true, 'a configured token must report hasToken() === true');
  seen = [];
  await TikBox.callTikBox('/api/healthz', 'GET');
  await TikBox.callTikBox('/api/overlay/clear', 'POST', {});
  check(seen.every((c) => c.opts.headers.Authorization === `Bearer ${token}`), 'every call (GET and POST) must carry the bearer token');

  // 5c. env override wins over the file
  TikBox.applyConfig({ baseUrl: 'http://backend.test', adminToken: 'file-token-aaaaaaaa' }, { TIKBOX_ADMIN_TOKEN: 'env-token-bbbbbbbb' });
  seen = [];
  await TikBox.callTikBox('/api/healthz', 'GET');
  check(seen[0].opts.headers.Authorization === 'Bearer env-token-bbbbbbbb', 'TIKBOX_ADMIN_TOKEN must override the file token');

  // 5c2. the token file outranks the deprecated inline adminToken
  TikBox.applyConfig(
    { baseUrl: 'http://backend.test', adminToken: 'inline-token-cccccccc' },
    {},
    'file-token-dddddddd\n'
  );
  seen = [];
  await TikBox.callTikBox('/api/healthz', 'GET');
  check(seen[0].opts.headers.Authorization === 'Bearer file-token-dddddddd', 'the admin-token.txt file must override the inline adminToken');

  // 5c3. env still outranks the token file
  TikBox.applyConfig({ baseUrl: 'http://backend.test' }, { TIKBOX_ADMIN_TOKEN: 'env-token-eeeeeeee' }, 'file-token-dddddddd');
  seen = [];
  await TikBox.callTikBox('/api/healthz', 'GET');
  check(seen[0].opts.headers.Authorization === 'Bearer env-token-eeeeeeee', 'TIKBOX_ADMIN_TOKEN must override the token file');

  // 5c4. an unreadable token file with no other source fails closed
  TikBox.applyConfig({ baseUrl: 'http://backend.test' }, {}, null);
  check(TikBox.hasToken() === false, 'an unreadable token file with no env/inline token must fail closed');
  check(TikBox.buildHeaders().Authorization === undefined, 'failing closed must send no Authorization header');
  const missing = await new Promise((resolve) => {
    TikBox.readTokenFile(path.join(os.tmpdir(), 'tikbox-no-such-token-file.txt'), (text, why) => resolve({ text, why }));
  });
  check(missing.text === null && missing.why === 'missing', 'readTokenFile must report a missing file instead of throwing');
  const savedAppData = process.env.APPDATA;
  process.env.APPDATA = 'C:\\Users\\Test\\AppData\\Roaming';
  check(/com\.alex\.tikbox\.sdPlugin[\\/]admin-token\.txt$/.test(TikBox.tokenFilePath({ tokenFile: '' })),
    'default token path must end in com.alex.tikbox.sdPlugin/admin-token.txt');
  if (savedAppData === undefined) delete process.env.APPDATA; else process.env.APPDATA = savedAppData;

  // 5d. a 401 surfaces as an alert, not an unhandled rejection
  TikBox.applyConfig({ baseUrl: 'http://backend.test', adminToken: token }, {});
  TikBox.setFetch(async () => ({ status: 401, ok: false, json: async () => ({ detail: 'Unauthorized' }) }));
  captureLogs();
  const deck = mockDeck();
  let rejected = false;
  let ok = null;
  try {
    ok = await TikBox.handleAction(deck, 'ctx-1', 'com.alex.tikbox.clearoverlays', {}, 0);
  } catch (e) {
    rejected = true;
  }
  restoreLogs();
  check(!rejected, 'a 401 must not produce an unhandled rejection');
  check(ok === false, 'a 401 must report failure to the caller');
  check(deck.calls.alerts === 1, `a 401 must show one alert, saw ${deck.calls.alerts}`);
  check(deck.calls.titles.includes('Bad token'), 'a 401 with a token must title the key "Bad token"');

  // 5e. a 401 with no token says so, and the connect key explains the missing token
  TikBox.applyConfig({ baseUrl: 'http://backend.test' }, {});
  const deck2 = mockDeck();
  await TikBox.handleAction(deck2, 'ctx-2', 'com.alex.tikbox.ttsmute', {}, 0);
  check(deck2.calls.alerts >= 1, 'a 401 with no token must still alert');
  check(deck2.calls.titles.includes('No token'), 'a 401 with no token must title the key "No token"');
  const connectDeck = mockDeck();
  TikBox.setFetch(async () => ({ status: 200, ok: true, json: async () => ({ status: 'ok' }) }));
  await TikBox.handleAction(connectDeck, 'ctx-3', 'com.alex.tikbox.connect', {}, 0);
  check(connectDeck.calls.titles.includes('No token'), 'connect must report the missing token on its title');
  check(connectDeck.calls.alerts >= 1, 'connect must alert when no token is configured');

  // 5f. the token never reaches a log line, even inside an error message
  TikBox.applyConfig({ baseUrl: 'http://backend.test', adminToken: token }, {});
  TikBox.setFetch(async () => {
    throw new Error(`socket hang up (Bearer ${token}) at ${token}`);
  });
  captureLogs();
  const deck3 = mockDeck();
  const failed = await TikBox.handleAction(deck3, 'ctx-4', 'com.alex.tikbox.songnext', {}, 0);
  restoreLogs();
  check(failed === false, 'a transport error must report failure, not throw');
  check(logLines.length > 0, 'a transport error must be logged');
  const leaked = logLines.filter((l) => l.includes(token));
  check(leaked.length === 0, `the admin token leaked into ${leaked.length} log line(s)`);
  check(TikBox.redact(`Authorization: Bearer ${token}`).includes('[redacted]'), 'redact() must mask a bearer token');
  check(!TikBox.redact(`value=${token}`).includes(token), 'redact() must mask the raw token');

  // 5g. every action survives a healthy backend (no handler throws on a good response)
  TikBox.applyConfig(
    { baseUrl: 'http://backend.test', adminToken: token, webhookUrl: 'https://hooks.test/tikbox' },
    {}
  );
  TikBox.setFetch(async () => ({
    status: 200,
    ok: true,
    json: async () => ({
      status: 'success',
      show_chat: true,
      show_gifts: true,
      show_likes: true,
      show_alerts: true,
      // toggle keys read their truth back from the backend first
      muted: false,
      enabled: true,
      visible: true
    })
  }));
  for (const action of manifest.Actions) {
    const d = mockDeck();
    const result = await TikBox.handleAction(d, 'ctx', action.UUID, {}, 0);
    check(result === true, `${action.UUID} must succeed against a healthy backend`);
    check(d.calls.alerts === 0, `${action.UUID} must not alert on success`);
  }

  // 5h. the destructive season reset cannot fire on one press
  const fetched = [];
  TikBox.setFetch(async (url, opts) => {
    fetched.push({ url, method: opts && opts.method, body: opts && opts.body });
    return { status: 200, ok: true, json: async () => ({ status: 'success', sent: 1 }) };
  });
  TikBox.applyConfig({ baseUrl: 'http://backend.test', adminToken: token }, {});
  const armDeck = mockDeck();
  const armed = await TikBox.handleAction(armDeck, 'ctx-season', 'com.alex.tikbox.seasonreset', {}, 0);
  check(armed === true, 'arming press must be handled, not thrown');
  check(armDeck.calls.titles.includes('Press again'), 'arming press must say Press again');
  check(fetched.length === 0, 'a single stray press must send nothing to /api/points/season/reset');
  check(armDeck.calls.alerts === 0, 'arming is not an error, so it must not alert');
  const fireDeck = mockDeck();
  const fired = await TikBox.handleAction(fireDeck, 'ctx-season', 'com.alex.tikbox.seasonreset', {}, 0);
  check(fired === true, 'second press inside 2s must fire');
  check(fetched.length === 1, `second press must send exactly one request, sent ${fetched.length}`);
  check(/\/api\/points\/season\/reset$/.test(fetched[0].url), `season reset must hit /api/points/season/reset, got ${fetched[0].url}`);
  check(JSON.parse(fetched[0].body).confirm === true, 'season reset must send {"confirm": true}');
  // and a new arm cycle cannot be satisfied by an old press
  const thirdDeck = mockDeck();
  await TikBox.handleAction(thirdDeck, 'ctx-season', 'com.alex.tikbox.seasonreset', {}, 0);
  check(fetched.length === 1, 'after firing, the key is disarmed: the next press arms again without sending');
  check(thirdDeck.calls.titles.includes('Press again'), 're-armed press must ask for confirmation again');
  // the volume key falls back to a sane value when Settings carry none
  fetched.length = 0;
  const volDeck = mockDeck();
  await TikBox.handleAction(volDeck, 'ctx-vol', 'com.alex.tikbox.alertsvolume', {}, 0);
  check(fetched.length === 1, 'volume key must send one request');
  check(JSON.parse(fetched[0].body).volume === 100, 'unconfigured volume key must send the 100 default');
  fetched.length = 0;
  await TikBox.handleAction(volDeck, 'ctx-vol', 'com.alex.tikbox.alertsvolume', { volume: 250 }, 0);
  check(JSON.parse(fetched[0].body).volume === 100, 'volume must clamp to 100');
  fetched.length = 0;
  await TikBox.handleAction(volDeck, 'ctx-vol', 'com.alex.tikbox.alertsvolume', { volume: 0 }, 0);
  check(JSON.parse(fetched[0].body).volume === 0, 'volume 0 must be sent as 0');

  // 5i. toggle keys press twice: the second press must flip, not repeat
  console.log('5i. toggle keys (double press)');
  const toggleState = { alertsMuted: false, ttsMuted: false, blacklistEnabled: true };
  const toggleCalls = [];
  TikBox.applyConfig({ baseUrl: 'http://backend.test', adminToken: token }, {});
  TikBox.setFetch(async (url, opts) => {
    const method = (opts && opts.method) || 'GET';
    const body = opts && opts.body ? JSON.parse(opts.body) : {};
    const reply = (data) => ({ status: 200, ok: true, json: async () => data });
    const path = url.replace(/^https?:\/\/[^/]+/, '');
    if (path === '/api/alerts/state') return reply({ muted: toggleState.alertsMuted });
    if (path === '/api/alerts/mute') {
      toggleState.alertsMuted = body.muted;
      toggleCalls.push({ path, body });
      return reply({ status: 'success', muted: toggleState.alertsMuted });
    }
    if (path === '/api/v1/tts/mute' && method === 'GET') return reply({ muted: toggleState.ttsMuted });
    if (path === '/api/v1/tts/mute' && method === 'POST') {
      toggleState.ttsMuted = body.muted;
      toggleCalls.push({ path, body });
      return reply({ status: 'success', muted: toggleState.ttsMuted });
    }
    if (path === '/api/v1/tts/blacklist/enabled' && method === 'GET') {
      return reply({ enabled: toggleState.blacklistEnabled });
    }
    if (path === '/api/v1/tts/blacklist/enabled' && method === 'POST') {
      toggleState.blacklistEnabled = body.enabled;
      toggleCalls.push({ path, body });
      return reply({ status: 'success', enabled: toggleState.blacklistEnabled });
    }
    toggleCalls.push({ path, body });
    return reply({ status: 'success' });
  });

  // alerts mute: backend owns the state, so the second press must unmute
  const muteDeck = mockDeck();
  await TikBox.handleAction(muteDeck, 'ctx-mute', 'com.alex.tikbox.alertsmute', {}, undefined);
  await TikBox.handleAction(muteDeck, 'ctx-mute', 'com.alex.tikbox.alertsmute', {}, undefined);
  const mutePosts = toggleCalls.filter((c) => c.path === '/api/alerts/mute');
  check(mutePosts.length === 2, 'two alert-mute presses must send two requests');
  check(mutePosts[0].body.muted === true, 'first alert-mute press must send muted=true');
  check(mutePosts[1].body.muted === false, 'second alert-mute press must send muted=false, not mute again');
  check(muteDeck.calls.states.join(',') === '1,0', `alert-mute icon must go 1 then 0, got ${muteDeck.calls.states.join(',')}`);

  // tts mute: same contract
  const ttsDeck = mockDeck();
  await TikBox.handleAction(ttsDeck, 'ctx-tts', 'com.alex.tikbox.ttsmute', {}, undefined);
  await TikBox.handleAction(ttsDeck, 'ctx-tts', 'com.alex.tikbox.ttsmute', {}, undefined);
  const ttsPosts = toggleCalls.filter((c) => c.path === '/api/v1/tts/mute');
  check(ttsPosts.length === 2, 'two tts-mute presses must send two requests');
  check(ttsPosts[0].body.muted === true, 'first tts-mute press must send muted=true');
  check(ttsPosts[1].body.muted === false, 'second tts-mute press must send muted=false, not mute again');
  check(ttsDeck.calls.states.join(',') === '1,0', `tts-mute icon must go 1 then 0, got ${ttsDeck.calls.states.join(',')}`);

  // timer pause: the key is a real pause/resume, never a second extend.
  // frontend/overlays/timer.html stops its 1s tick on timer_control{action:pause},
  // so the body is the whole pause path -- a relabelled "add" would not pause.
  toggleCalls.length = 0;
  const timerDeck = mockDeck();
  await TikBox.handleAction(timerDeck, 'ctx-timer', 'com.alex.tikbox.timercontrol', {}, 0);
  await TikBox.handleAction(timerDeck, 'ctx-timer', 'com.alex.tikbox.timercontrol', {}, 1);
  const timerCalls = toggleCalls.filter((c) => c.path === '/api/overlay/timer/extend');
  check(timerCalls.length === 2, `two timer presses must send two requests, saw ${timerCalls.length}`);
  check(timerCalls[0].body.action === 'pause', `first timer press must pause, sent ${JSON.stringify(timerCalls[0].body)}`);
  check(timerCalls[1].body.action === 'resume', `second timer press must resume, sent ${JSON.stringify(timerCalls[1].body)}`);
  check(timerDeck.calls.states.join(',') === '1,0', `timer icon must go 1(Paused) then 0(Running), got ${timerDeck.calls.states.join(',')}`);
  check(timerDeck.calls.titles.includes('Paused') && timerDeck.calls.titles.includes('Running'), 'timer key must title Paused then Running');

  // blacklist filter: persisted flag is the truth; icon 0 means "On"
  const blDeck = mockDeck();
  await TikBox.handleAction(blDeck, 'ctx-bl', 'com.alex.tikbox.ttsblacklist', {}, undefined);
  await TikBox.handleAction(blDeck, 'ctx-bl', 'com.alex.tikbox.ttsblacklist', {}, undefined);
  const blPosts = toggleCalls.filter((c) => c.path === '/api/v1/tts/blacklist/enabled');
  check(blPosts.length === 2, 'two blacklist presses must send two requests');
  check(blPosts[0].body.enabled === false, 'first blacklist press must disable the filter');
  check(blPosts[1].body.enabled === true, 'second blacklist press must re-enable the filter');
  check(blDeck.calls.states.join(',') === '1,0', `blacklist icon must go 1(Off) then 0(On), got ${blDeck.calls.states.join(',')}`);

  // auction visibility: no server read-back, so the desired value is explicit
  const aucDeck = mockDeck();
  await TikBox.handleAction(aucDeck, 'ctx-auc', 'com.alex.tikbox.auctiontoggle', {}, undefined);
  await TikBox.handleAction(aucDeck, 'ctx-auc', 'com.alex.tikbox.auctiontoggle', {}, undefined);
  const aucPosts = toggleCalls.filter((c) => c.path === '/api/overlay/auction/toggle');
  check(aucPosts.length === 2, 'two auction-toggle presses must send two requests');
  check(aucPosts[0].body.action === 'show', 'first auction press must ask for show');
  check(aucPosts[1].body.action === 'hide', 'second auction press must ask for hide, not toggle blindly');
  check(aucDeck.calls.states.join(',') === '1,0', `auction icon must go 1 then 0, got ${aucDeck.calls.states.join(',')}`);
  check(aucDeck.calls.settings.length === 2 && aucDeck.calls.settings[1].tikboxState === 0,
    'auction state must be persisted in Settings for a restart');

  // smart plug: explicit service for the desired state, never a blind "toggle"
  const plugDeck = mockDeck();
  await TikBox.handleAction(plugDeck, 'ctx-plug', 'com.alex.tikbox.smartplug', {}, undefined);
  await TikBox.handleAction(plugDeck, 'ctx-plug', 'com.alex.tikbox.smartplug', {}, undefined);
  const plugPosts = toggleCalls.filter((c) => c.path === '/api/homeassistant/call_service');
  check(plugPosts.length === 2, 'two smart-plug presses must send two requests');
  check(plugPosts[0].body.service === 'turn_on', 'first smart-plug press must send turn_on');
  check(plugPosts[1].body.service === 'turn_off', 'second smart-plug press must send turn_off');
  check(plugDeck.calls.states.join(',') === '1,0', `smart-plug icon must go 1 then 0, got ${plugDeck.calls.states.join(',')}`);

  console.log('   ✔ bearer on every call, 401 alerts, token never logged, all 43 handlers green, season reset needs 2 presses');

  // ---------------------------------------------------------------- 6. deploy
  console.log('6. deploy (sandbox)');
  const sandboxRoot = path.join('/tmp/opencode', `tikbox-sd-${process.pid}`);
  const profilesDir = path.join(sandboxRoot, 'ProfilesV3');
  const pluginsDir = path.join(sandboxRoot, 'Plugins');
  const profileDir = path.join(profilesDir, 'F2DC7AEC-E436-46F2-ACC3-A7663C300FEB.sdProfile');
  const scenesUuid = '26cabfd9-2135-409d-a16f-852c0a16b9b5';
  const scenesDir = path.join(profileDir, 'Profiles', scenesUuid.toUpperCase());
  fs.rmSync(sandboxRoot, { recursive: true, force: true });
  fs.mkdirSync(path.join(scenesDir, 'Images'), { recursive: true });
  fs.mkdirSync(pluginsDir, { recursive: true });
  fs.writeFileSync(
    path.join(profileDir, 'manifest.json'),
    JSON.stringify({
      Device: { Model: '20GBX9901', UUID: '@(1)[test]' },
      Name: 'Streaming',
      Pages: { Current: scenesUuid, Default: 'd12c269d-04ed-41e2-8ec2-fa43489a78ab', Pages: [scenesUuid] },
      Version: '3.0'
    })
  );
  // a neighbour key plus a foreign key that must not be overwritten
  fs.writeFileSync(
    path.join(scenesDir, 'manifest.json'),
    JSON.stringify({
      Controllers: [
        {
          Type: 'Keypad',
          Actions: {
            '0,0': {
              ActionID: '11111111-1111-4111-8111-111111111111',
              LinkedTitle: true,
              Name: 'Neighbour',
              Plugin: { Name: 'OBS BG Control', UUID: 'com.alex.obsbg.hosthide', Version: '1.0' },
              Resources: null,
              Settings: {},
              State: 0,
              States: [{ Image: 'Images/neighbour.png', Title: 'HOST' }],
              UUID: 'com.alex.obsbg.hosthide'
            },
            '7,0': {
              ActionID: '22222222-2222-4222-8222-222222222222',
              LinkedTitle: true,
              Name: 'Hand-placed',
              Plugin: { Name: 'Soundboard', UUID: 'com.elgato.streamdeck.soundboard.stopaudioplay', Version: '1.0' },
              Resources: null,
              Settings: {},
              State: 0,
              States: [{ Image: 'Images/neighbour.png', Title: 'STOP' }],
              UUID: 'com.elgato.streamdeck.soundboard.stopaudioplay'
            }
          }
        }
      ],
      Icon: '',
      Name: 'Scenes 1'
    })
  );
  fs.writeFileSync(path.join(scenesDir, 'Images', 'neighbour.png'), fs.readFileSync(path.join(IMAGES_DIR, 'connect_on.png')));

  const env = Object.assign({}, process.env, { STREAMDECK_PROFILES_PATH: profilesDir, STREAMDECK_PLUGINS_PATH: pluginsDir });
  const run1 = spawnSync(process.execPath, [DEPLOY_PATH, '--write', '--json'], { env, encoding: 'utf8', timeout: 120000 });
  check(run1.status === 0, `sandbox deploy must exit 0, got ${run1.status}: ${run1.stderr || run1.stdout}`);
  const out = JSON.parse(run1.stdout.trim().split('\n').pop());
  const childUuid = out.childPageUuid;
  check(!!childUuid, 'deploy must report the child page UUID');
  check(out.cell === '6,0', `deploy must use cell 6,0 by default, got ${out.cell}`);

  // the entry key, read back from the deck's own file
  const scenesAfter = JSON.parse(fs.readFileSync(path.join(scenesDir, 'manifest.json'), 'utf8'));
  const entry = scenesAfter.Controllers[0].Actions['6,0'];
  check(!!entry, 'folder entry key must exist on Scenes 1 at 6,0');
  check(entry.UUID === 'com.elgato.streamdeck.profile.openchild', 'entry key must be profile.openchild');
  check(entry.Settings.ProfileUUID === childUuid, 'entry key must point at the child page UUID');
  check(fs.existsSync(path.join(scenesDir, entry.States[0].Image)), `entry key art missing: ${entry.States[0].Image}`);
  check(entry.States[0].Image === 'Images/folder-tikbox.png', 'entry key art must be the dedicated folder art');
  // the neighbour and the hand-placed key are untouched
  check(!!scenesAfter.Controllers[0].Actions['0,0'], 'neighbour key at 0,0 must survive');
  check(scenesAfter.Controllers[0].Actions['7,0'].Name === 'Hand-placed', 'hand-placed key at 7,0 must survive');
  check(scenesAfter.Controllers[0].Actions['7,0'].ActionID === '22222222-2222-4222-8222-222222222222', 'hand-placed key ActionID must not change');
  check(scenesAfter.Pages === undefined && scenesAfter.Name === 'Scenes 1', 'page manifest must keep its shape');

  // both child pages resolve by UUID, and every action sits on exactly one of them
  const page2Uuid = out.page2Uuid;
  check(!!page2Uuid, 'deploy must report the page-2 UUID');
  check(page2Uuid !== childUuid, 'the two folder pages must have distinct UUIDs');

  const childDir = path.join(profileDir, 'Profiles', childUuid.toUpperCase());
  const page2Dir = path.join(profileDir, 'Profiles', page2Uuid.toUpperCase());
  check(fs.existsSync(path.join(childDir, 'manifest.json')), `child page ${childUuid} must exist on disk`);
  check(fs.existsSync(path.join(page2Dir, 'manifest.json')), `page 2 ${page2Uuid} must exist on disk`);

  const readPage = (dir) => JSON.parse(fs.readFileSync(path.join(dir, 'manifest.json'), 'utf8'));
  const page1 = readPage(childDir);
  const page2 = readPage(page2Dir);
  check(page1.Name === 'TikBox', `page 1 must be named TikBox, got ${JSON.stringify(page1.Name)}`);
  check(page2.Name === 'TikBox Tools', `page 2 must be named TikBox Tools, got ${JSON.stringify(page2.Name)}`);

  const COLS = 9;
  const ROWS = 4;
  const placements = new Map(); // action uuid -> "page:N cell"
  for (const [pageName, page] of [['page1', page1], ['page2', page2]]) {
    check(Array.isArray(page.Controllers) && page.Controllers[0].Type === 'Keypad', `${pageName} must have a Keypad controller`);
    const cells = Object.keys(page.Controllers[0].Actions);
    // no cell double-occupied, and nothing outside the real 9x4 face
    check(new Set(cells).size === cells.length, `${pageName} must not double-occupy a cell`);
    for (const cell of cells) {
      const [c, r] = cell.split(',').map(Number);
      check(
        Number.isInteger(c) && Number.isInteger(r) && c >= 0 && c < COLS && r >= 0 && r < ROWS,
        `${pageName} cell ${cell} is outside the ${COLS}x${ROWS} keypad`
      );
    }
    for (const [cell, action] of Object.entries(page.Controllers[0].Actions)) {
      if (action.UUID.startsWith('com.elgato.')) continue;
      check(!placements.has(action.UUID), `${action.UUID} must sit on exactly one page, found ${placements.get(action.UUID)} and ${pageName} ${cell}`);
      placements.set(action.UUID, `${pageName} ${cell}`);
      for (const st of action.States) {
        check(/^Images\/[A-Za-z0-9_-]+\.png$/.test(st.Image || ''), `${pageName} ${cell}: image must be Images/<slug>.png`);
        const art = path.join(pageName === 'page1' ? childDir : page2Dir, st.Image);
        check(fs.existsSync(art), `${pageName} ${cell} ${action.UUID}: ${st.Image} must exist page-locally`);
        const info = pngSize(art);
        check(info && info.width === 144 && info.height === 144, `${pageName} ${cell} ${action.UUID}: art must be 144x144`);
        check(info && info.bytes > 1024, `${pageName} ${cell} ${action.UUID}: art is only ${info && info.bytes} bytes`);
      }
    }
  }
  // every one of the 43 actions is on a page, and no page invents an action
  for (const action of manifest.Actions) {
    check(placements.has(action.UUID), `${action.UUID} must be placed on one of the two child pages`);
  }
  check(placements.size === manifest.Actions.length, `pages hold ${placements.size} actions, manifest declares ${manifest.Actions.length}`);

  // both navigation keys and the back key, on both pages
  const p1 = page1.Controllers[0].Actions;
  const p2 = page2.Controllers[0].Actions;
  check(p1['8,3'] && p1['8,3'].UUID === 'com.elgato.streamdeck.profile.backtoparent', 'page 1 must carry backtoparent at 8,3');
  check(p2['8,3'] && p2['8,3'].UUID === 'com.elgato.streamdeck.profile.backtoparent', 'page 2 must carry backtoparent at 8,3');
  check(p1['8,2'] && p1['8,2'].UUID === 'com.elgato.streamdeck.profile.openchild', 'page 1 must carry a page-2 navigation key at 8,2');
  check(p1['8,2'].Settings.ProfileUUID === page2Uuid, 'page 1 nav key must point at page 2');
  check(p1['8,2'].States[0].Image === 'Images/nav-next.png', 'page 1 nav key must use nav-next.png');
  check(p2['8,2'] && p2['8,2'].UUID === 'com.elgato.streamdeck.profile.openchild', 'page 2 must carry a page-1 navigation key at 8,2');
  check(p2['8,2'].Settings.ProfileUUID === childUuid, 'page 2 nav key must point back at page 1');
  check(p2['8,2'].States[0].Image === 'Images/nav-prev.png', 'page 2 nav key must use nav-prev.png');

  // no existing key was deleted: the page-1 original set minus the one moved action
  const page1ActionUuids = Object.values(p1).map((a) => a.UUID).filter((u) => !u.startsWith('com.elgato.'));
  check(page1ActionUuids.length === 34, `page 1 must hold 34 actions, got ${page1ActionUuids.length}`);
  check(!page1ActionUuids.includes('com.alex.tikbox.simclear'), 'simclear must have moved to page 2, not vanished');
  check(placements.get('com.alex.tikbox.simclear') === 'page2 0,0', 'simclear must sit at page 2 cell 0,0');
  const ids = [...Object.values(p1), ...Object.values(p2)].map((a) => a.ActionID);
  check(new Set(ids).size === ids.length, 'every placement must have a fresh ActionID');
  check(ids.every((id) => /^[0-9a-f-]{36}$/.test(id)), 'ActionIDs must be uuid4 strings');
  // the child page is NOT in Pages.Pages (reached by ProfileUUID, per the skill)
  const profileManifest = JSON.parse(fs.readFileSync(path.join(profileDir, 'manifest.json'), 'utf8'));
  check(!profileManifest.Pages.Pages.includes(childUuid), 'child page must not be added to Pages.Pages');
  check(profileManifest.Pages.Default === 'd12c269d-04ed-41e2-8ec2-fa43489a78ab', 'Pages.Default must be untouched');

  // backup exists and sorts
  const backups = fs.readdirSync(profilesDir).filter((e) => e.includes('.bak-tikbox-'));
  check(backups.length === 1, `expected exactly one backup, found ${backups.length}`);
  check(fs.existsSync(path.join(profilesDir, backups[0], 'Profiles', scenesUuid.toUpperCase(), 'manifest.json')), 'backup must be a full copy of the profile');

  // plugin copied into the plugins dir
  check(fs.existsSync(path.join(pluginsDir, 'com.alex.tikbox.sdPlugin', 'manifest.json')), 'plugin must be deployed to the plugins dir');
  check(fs.existsSync(path.join(pluginsDir, 'com.alex.tikbox.sdPlugin', 'Images', 'plugin_icon.png')), 'plugin art must be deployed with it');

  // idempotent: a second --write must succeed and produce one entry key, one backup more
  const run2 = spawnSync(process.execPath, [DEPLOY_PATH, '--write', '--json'], { env, encoding: 'utf8', timeout: 120000 });
  check(run2.status === 0, `second deploy must be idempotent, got ${run2.status}: ${run2.stderr || run2.stdout}`);
  const backups2 = fs.readdirSync(profilesDir).filter((e) => e.includes('.bak-tikbox-'));
  check(backups2.length === 2, 'a second write must add a second backup');

  // refuse an occupied cell, and name the holder
  const run3 = spawnSync(process.execPath, [DEPLOY_PATH, '--write', '--cell=7,0', '--json'], { env, encoding: 'utf8', timeout: 120000 });
  check(run3.status !== 0, 'deploy must refuse an occupied cell');
  check(/occupied by com\.elgato\.streamdeck\.soundboard\.stopaudioplay/.test(run3.stdout + run3.stderr), `refusal must name the holder, got: ${(run3.stdout + run3.stderr).trim()}`);
  const scenesFinal = JSON.parse(fs.readFileSync(path.join(scenesDir, 'manifest.json'), 'utf8'));
  check(scenesFinal.Controllers[0].Actions['7,0'].ActionID === '22222222-2222-4222-8222-222222222222', 'a refused write must not touch the occupied key');

  // dry run writes nothing
  const backupsBefore = fs.readdirSync(profilesDir).filter((e) => e.includes('.bak-tikbox-')).length;
  const run4 = spawnSync(process.execPath, [DEPLOY_PATH, '--json', '--cell=6,0'], { env, encoding: 'utf8', timeout: 120000 });
  check(run4.status === 0, 'dry run must exit 0');
  const backupsAfter = fs.readdirSync(profilesDir).filter((e) => e.includes('.bak-tikbox-')).length;
  check(backupsBefore === backupsAfter, 'dry run must not create a backup or write anything');
  const dryOut = JSON.parse(run4.stdout.trim().split('\n').pop());
  check(dryOut.mode === 'dry-run', 'default mode must be dry-run');
  console.log(
    `   ✔ sandbox write at ${sandboxRoot}: entry 6,0 -> ${childUuid}; ` +
      `page1 ${Object.keys(p1).length} keys, page2 ${Object.keys(p2).length} keys, 43 actions placed`
  );

  fs.rmSync(sandboxRoot, { recursive: true, force: true });
}

run()
  .then(() => {
    console.log(`\n✔ ${checks} assertions passed`);
    process.exit(0);
  })
  .catch((err) => {
    restoreLogs();
    const msg = err && err.message ? err.message : String(err);
    console.error(`\n✗ FAILED after ${checks} assertions: ${msg}`);
    if (failures.length) console.error(`   (first failure recorded: ${failures[0]})`);
    process.exit(1);
  });
