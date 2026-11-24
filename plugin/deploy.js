#!/usr/bin/env node
/**
 * TikBox Stream Deck deployer.
 *
 * What it does, in order, and nothing else:
 *   1. plan   — read the live profile, find `Scenes 1`, check the folder cell is free
 *   2. gate   — ask Windows whether Stream Deck is running (refuse on != 0 or unknown)
 *   3. backup — timestamped copy of the whole .sdProfile folder (the only undo)
 *   4. write  — plugin folder, the child page profile, the single folder entry key
 *   5. verify — read the files back from disk and assert every cell
 *
 * Default is a dry run. `--write` acts.
 *
 * Sandbox: when BOTH STREAMDECK_PROFILES_PATH and STREAMDECK_PLUGINS_PATH are set
 * the app gate is bypassed by design — those variables exist so a test harness can
 * exercise the write path against /tmp and never touch the live profile.
 */
'use strict';

const fs = require('fs');
const path = require('path');
const os = require('os');
const { execSync } = require('child_process');

const PLUGIN_NAME = 'com.alex.tikbox.sdPlugin';
const SOURCE_DIR = path.resolve(__dirname, PLUGIN_NAME);
const PARENT_PROFILE_NAME = 'Streaming';
const SCENES_PAGE_NAME = 'Scenes 1';
const DEFAULT_CELL = '6,0';
const BACK_CELL = '8,3';
const NAV_CELL = '8,2';
// The deck is a Stream Deck + XL (model 20GBX9901, read from the live Streaming
// profile manifest): 9 columns x 4 rows = 36 keypad cells, plus encoder cells that
// this folder does not use. Elgato's own StreamDeckPlusXL default profile fills
// cells up to 8,3, which is where the 9 columns are proven.
const GRID_COLS = 9;
const GRID_ROWS = 4;
// Ordered prefix so a second folder page sorts after this one; child pages are not
// in Pages.Pages, so this only keeps the Profiles/ folder deterministic.
const CHILD_PAGE_UUID = 'f7a00001-7b0c-4c1e-9b1a-6b0f1c2d3e01';
const CHILD_PAGE2_UUID = 'f7a00002-7b0c-4c1e-9b1a-6b0f1c2d3e02';
const ENTRY_IMAGE = 'folder-tikbox.png';
const ENTRY_TITLE = 'TIKBOX';
const NAV_IMAGE = 'nav-next.png';
const NAV_BACK_IMAGE = 'nav-prev.png';

// Page 2 layout, cell -> action. Page 1 was exactly full (35 keys + back key), so
// one existing action (simclear) moves here instead of being deleted, leaving the
// single free cell page 1 needed for its page-2 navigation key.
// season reset sits alone in the bottom-left corner, away from every neighbour,
// because a stray press there wipes balances.
const PAGE2_LAYOUT = [
  ['0,0', 'com.alex.tikbox.simclear'],
  ['1,0', 'com.alex.tikbox.alertsmute'],
  ['2,0', 'com.alex.tikbox.alertsvolume'],
  ['3,0', 'com.alex.tikbox.eventfeedclear'],
  ['4,0', 'com.alex.tikbox.eventfeedpause'],
  ['5,0', 'com.alex.tikbox.auctionclose'],
  ['6,0', 'com.alex.tikbox.wheelreset'],
  ['7,0', 'com.alex.tikbox.rotatorpause'],
  ['0,3', 'com.alex.tikbox.seasonreset']
];
const PAGE1_NAME = 'TikBox';
const PAGE2_NAME = 'TikBox Tools';

const argv = process.argv.slice(2);
const WRITE = argv.includes('--write');
const JSON_OUT = argv.includes('--json');
const CELL = (argv.find((a) => a.startsWith('--cell=')) || `--cell=${DEFAULT_CELL}`).split('=')[1];
const PROFILE_ARG = (argv.find((a) => a.startsWith('--profile=')) || '').split('=')[1] || '';

function log(msg) {
  if (!JSON_OUT) console.log(msg);
}

function die(msg, code) {
  if (JSON_OUT) console.log(JSON.stringify({ ok: false, error: msg }));
  else console.error(`✗ ${msg}`);
  process.exit(code || 1);
}

// ---------------------------------------------------------------- paths
// The deck lives on the Windows host; from WSL the profile is under /mnt/c.
function wslAppData(sub) {
  if (fs.existsSync('/mnt/c/Users')) {
    for (const user of fs.readdirSync('/mnt/c/Users')) {
      const p = path.join('/mnt/c/Users', user, 'AppData', 'Roaming', 'Elgato', 'StreamDeck', sub);
      if (fs.existsSync(p)) return p;
    }
  }
  return null;
}

function getPluginsDir() {
  if (process.env.STREAMDECK_PLUGINS_PATH) return process.env.STREAMDECK_PLUGINS_PATH;
  if (process.platform === 'win32') {
    return path.join(process.env.APPDATA || '', 'Elgato', 'StreamDeck', 'Plugins');
  }
  return wslAppData('Plugins') || path.join(os.homedir(), '.local', 'share', 'Elgato', 'StreamDeck', 'Plugins');
}

function getProfilesDir() {
  if (process.env.STREAMDECK_PROFILES_PATH) return process.env.STREAMDECK_PROFILES_PATH;
  if (process.platform === 'win32') {
    return path.join(process.env.APPDATA || '', 'Elgato', 'StreamDeck', 'ProfilesV3');
  }
  return wslAppData('ProfilesV3') || path.join(os.homedir(), '.local', 'share', 'Elgato', 'StreamDeck', 'ProfilesV3');
}

function sandbox() {
  return !!(process.env.STREAMDECK_PROFILES_PATH && process.env.STREAMDECK_PLUGINS_PATH);
}

// ---------------------------------------------------------------- app gate
function probeStreamDeck() {
  const cmds = [
    `winps "(Get-Process StreamDeck -ErrorAction SilentlyContinue | Measure-Object).Count"`,
    `powershell.exe -NoProfile -NonInteractive -Command "(Get-Process StreamDeck -ErrorAction SilentlyContinue | Measure-Object).Count"`
  ];
  for (const cmd of cmds) {
    try {
      const out = execSync(cmd, { encoding: 'utf8', timeout: 20000, stdio: ['ignore', 'pipe', 'ignore'] });
      const line = out.trim().split(/\r?\n/).filter(Boolean).pop();
      if (/^\d+$/.test(line)) return { known: true, count: Number(line) };
    } catch (e) {
      /* try the next probe */
    }
  }
  return { known: false };
}

// ---------------------------------------------------------------- profile read
function findProfileDir() {
  if (PROFILE_ARG) {
    const p = path.resolve(PROFILE_ARG);
    if (!fs.existsSync(p)) die(`profile path does not exist: ${p}`);
    return p.endsWith('.sdProfile') ? p : path.join(p, `${PARENT_PROFILE_NAME}`);
  }
  const dir = getProfilesDir();
  if (!fs.existsSync(dir)) die(`profiles directory not found: ${dir}`);
  const entries = fs.readdirSync(dir).filter((e) => e.endsWith('.sdProfile'));
  const matches = [];
  for (const entry of entries) {
    const mf = path.join(dir, entry, 'manifest.json');
    if (!fs.existsSync(mf)) continue;
    let data;
    try {
      data = JSON.parse(fs.readFileSync(mf, 'utf8'));
    } catch (e) {
      continue;
    }
    if (data.Name === PARENT_PROFILE_NAME) matches.push(path.join(dir, entry));
  }
  if (matches.length === 0) die(`no profile named "${PARENT_PROFILE_NAME}" under ${dir}`);
  if (matches.length > 1) die(`more than one "${PARENT_PROFILE_NAME}" profile: ${matches.join(', ')}`);
  return matches[0];
}

function readJson(file) {
  try {
    return JSON.parse(fs.readFileSync(file, 'utf8'));
  } catch (e) {
    return null;
  }
}

function findPageUuid(profileDir, name) {
  const profDir = path.join(profileDir, 'Profiles');
  if (!fs.existsSync(profDir)) return null;
  for (const entry of fs.readdirSync(profDir)) {
    const mf = path.join(profDir, entry, 'manifest.json');
    if (!fs.existsSync(mf)) continue;
    const data = readJson(mf);
    if (data && data.Name === name) return entry.toLowerCase();
  }
  return null;
}

function keypad(manifest) {
  if (!manifest || !Array.isArray(manifest.Controllers)) return null;
  return manifest.Controllers.find((c) => c.Type === 'Keypad') || null;
}

// ---------------------------------------------------------------- plan
function buildPlan() {
  const profileDir = findProfileDir();
  const pluginManifest = readJson(path.join(SOURCE_DIR, 'manifest.json'));
  if (!pluginManifest) die('plugin manifest.json missing or unreadable');

  const scenesUuid = findPageUuid(profileDir, SCENES_PAGE_NAME);
  if (!scenesUuid) die(`page "${SCENES_PAGE_NAME}" not found in ${profileDir}`);

  const scenesPageDir = path.join(profileDir, 'Profiles', scenesUuid.toUpperCase());
  const scenesManifest = readJson(path.join(scenesPageDir, 'manifest.json'));
  if (!scenesManifest) die(`cannot read ${scenesPageDir}/manifest.json`);
  const scenesKeys = keypad(scenesManifest);
  if (!scenesKeys) die(`page "${SCENES_PAGE_NAME}" has no Keypad controller`);

  const occupancy = scenesKeys.Actions || {};
  const holder = occupancy[CELL];
  // Our own entry key is not an obstacle: a re-run must be idempotent.
  const ourEntry =
    holder &&
    holder.UUID === 'com.elgato.streamdeck.profile.openchild' &&
    holder.Settings &&
    String(holder.Settings.ProfileUUID || '').toLowerCase() === CHILD_PAGE_UUID;
  const cellFree = !holder || ourEntry;

  const actions = pluginManifest.Actions.map((a) => a.UUID);

  // Page 2 is an explicit layout; page 1 takes everything else, row-major from 0,0,
  // leaving NAV_CELL (page-2 key) and BACK_CELL (parent) free. Splitting by cell in
  // a set keeps the two pages collision-free by construction.
  const page2Cells = new Map();
  for (const [cell, uuid] of PAGE2_LAYOUT) {
    if (!actions.includes(uuid)) die(`PAGE2_LAYOUT names ${uuid}, which the manifest does not declare`);
    if (page2Cells.has(cell)) die(`PAGE2_LAYOUT puts two actions on cell ${cell}`);
    page2Cells.set(cell, uuid);
  }
  const page2Uuids = new Set(BASE_PAGE2_UUIDS());
  const reserved = new Set([NAV_CELL, BACK_CELL]);

  const layout = [];
  let col = 0;
  let row = 0;
  for (const uuid of actions) {
    if (page2Uuids.has(uuid)) continue;
    while (reserved.has(`${col},${row}`)) {
      col++;
      if (col >= GRID_COLS) { col = 0; row++; }
    }
    if (row >= GRID_ROWS) die(`too many actions for page 1: ${actions.length - page2Uuids.size} needs more than ${GRID_ROWS} rows`);
    layout.push({ cell: `${col},${row}`, uuid });
    col++;
    if (col >= GRID_COLS) { col = 0; row++; }
  }

  // every declared action must land exactly once, on exactly one page
  const placed = [...layout.map((l) => l.uuid), ...page2Uuids];
  if (placed.length !== actions.length) {
    die(`page split lost actions: manifest has ${actions.length}, placed ${placed.length}`);
  }
  for (const cell of page2Cells.keys()) {
    if (reserved.has(cell)) die(`PAGE2_LAYOUT uses reserved nav/back cell ${cell}`);
  }

  return {
    profileDir,
    scenesUuid,
    scenesPageDir,
    pluginManifest,
    occupancy,
    holder,
    cellFree,
    layout,
    page2Layout: PAGE2_LAYOUT.map(([cell, uuid]) => ({ cell, uuid })),
    childPageUuid: CHILD_PAGE_UUID,
    page2Uuid: CHILD_PAGE2_UUID
  };
}

function BASE_PAGE2_UUIDS() {
  return PAGE2_LAYOUT.map(([, uuid]) => uuid);
}

// ---------------------------------------------------------------- writes
function stamp() {
  const d = new Date();
  const p = (n) => String(n).padStart(2, '0');
  return `${d.getFullYear()}${p(d.getMonth() + 1)}${p(d.getDate())}-${p(d.getHours())}${p(d.getMinutes())}${p(d.getSeconds())}`;
}

function backupProfile(profileDir) {
  // two writes inside the same second must not merge into one backup
  let dest = `${profileDir}.bak-tikbox-${stamp()}`;
  let n = 2;
  while (fs.existsSync(dest)) dest = `${profileDir}.bak-tikbox-${stamp()}-${n++}`;
  fs.cpSync(profileDir, dest, { recursive: true });
  return dest;
}

function copyDir(src, dest) {
  fs.rmSync(dest, { recursive: true, force: true });
  fs.cpSync(src, dest, { recursive: true });
}

function actionEntry(uuidDefinition, title, image, settings) {
  return {
    ActionID: require('crypto').randomUUID(),
    LinkedTitle: true,
    Name: title,
    Plugin: { Name: 'TikBox Live Controller', UUID: uuidDefinition, Version: '1.1.0' },
    Resources: null,
    Settings: settings || {},
    State: 0,
    States: [{ Image: `Images/${image}`, Title: title }],
    UUID: uuidDefinition
  };
}

/**
 * Write one child page of the folder.
 *
 * spec = { uuid, name, layout, nav: { cell, uuid, image, title } | null }
 * Page 1's nav key opens page 2; page 2's nav key opens page 1. Both pages carry
 * the back-to-parent key so the folder always exits to Scenes 1.
 */
function writeChildPage(plan, spec) {
  const pageDir = path.join(plan.profileDir, 'Profiles', spec.uuid.toUpperCase());
  const imagesDir = path.join(pageDir, 'Images');
  fs.mkdirSync(imagesDir, { recursive: true });

  const actions = {};
  for (const item of spec.layout) {
    const def = plan.pluginManifest.Actions.find((a) => a.UUID === item.uuid);
    if (!def) die(`${spec.name} names ${item.uuid}, which the manifest does not declare`);
    const state = def.States[0];
    const image = state.Image.replace(/^Images\//, '');
    // page-local copy of the same art the manifest names
    fs.copyFileSync(path.join(SOURCE_DIR, 'Images', image), path.join(imagesDir, image));
    // second state's art (toggles) must also exist page-locally
    if (def.States[1] && def.States[1].Image) {
      const image2 = def.States[1].Image.replace(/^Images\//, '');
      fs.copyFileSync(path.join(SOURCE_DIR, 'Images', image2), path.join(imagesDir, image2));
    }
    actions[item.cell] = actionEntry(def.UUID, state.Name || def.Name, image, defaultSettingsFor(def.UUID));
  }

  if (spec.nav) {
    fs.copyFileSync(path.join(SOURCE_DIR, 'Images', spec.nav.image), path.join(imagesDir, spec.nav.image));
    actions[spec.nav.cell] = {
      ActionID: require('crypto').randomUUID(),
      LinkedTitle: true,
      Name: spec.nav.title,
      Plugin: { Name: 'Open Child Page', UUID: 'com.elgato.streamdeck.profile.openchild', Version: '1.0' },
      Resources: null,
      Settings: { ProfileUUID: spec.nav.uuid },
      State: 0,
      States: [{ Image: `Images/${spec.nav.image}`, Title: spec.nav.title }],
      UUID: 'com.elgato.streamdeck.profile.openchild'
    };
  }

  // way back out of the folder
  actions[BACK_CELL] = {
    ActionID: require('crypto').randomUUID(),
    AutoExit: { Delay: 2, Enabled: true },
    LinkedTitle: true,
    Name: 'Parent Folder',
    Plugin: { Name: 'Open Parent Folder', UUID: 'com.elgato.streamdeck.profile.backtoparent', Version: '1.0' },
    Resources: null,
    Settings: {},
    State: 0,
    States: [{}],
    UUID: 'com.elgato.streamdeck.profile.backtoparent'
  };

  const manifest = {
    Controllers: [{ Actions: actions, Type: 'Keypad' }],
    Icon: '',
    Name: spec.name
  };
  fs.writeFileSync(path.join(pageDir, 'manifest.json'), JSON.stringify(manifest, null, 1));
  return pageDir;
}

function defaultSettingsFor(uuid) {
  switch (uuid) {
    case 'com.alex.tikbox.smartplug':
      return { entityId: 'switch.stream_plug' };
    case 'com.alex.tikbox.haentity':
      return { domain: 'light', service: 'turn_on', entityId: 'light.stream' };
    case 'com.alex.tikbox.goalprogress':
      return { goalKey: 'gifts', increment: 1 };
    case 'com.alex.tikbox.pointstopup':
      return { userId: 'operator', pointsDelta: 100 };
    case 'com.alex.tikbox.sceneswitch':
      return { sceneName: 'Scenes 1' };
    case 'com.alex.tikbox.throneclaim':
      return { userId: 'operator', username: 'Alex', diamonds: 100 };
    case 'com.alex.tikbox.auctionstart':
      return { itemName: 'TikBox Auction', durationSeconds: 120, minBid: 10, minIncrement: 10 };
    case 'com.alex.tikbox.timeradd':
      return { seconds: 60 };
    case 'com.alex.tikbox.alertstest':
      return { alertType: 'follow' };
    case 'com.alex.tikbox.goalreset':
      return { goalResetKind: 'all' };
    case 'com.alex.tikbox.auctionextend':
      return { auctionExtendSeconds: 30 };
    case 'com.alex.tikbox.ttsvoice':
      return { ttsVoice: 'piper_en' };
    case 'com.alex.tikbox.alertsvolume':
      // A visible default the operator can edit; the handler clamps 0-100.
      return { volume: 100 };
    default:
      return {};
  }
}

function writeEntryKey(plan) {
  const pageManifestPath = path.join(plan.scenesPageDir, 'manifest.json');
  const page = readJson(pageManifestPath);
  const kp = keypad(page);
  kp.Actions[CELL] = {
    ActionID: require('crypto').randomUUID(),
    LinkedTitle: true,
    Name: 'TikBox',
    Plugin: { Name: 'TikBox Live Controller', UUID: 'com.elgato.streamdeck.profile.openchild', Version: '1.0' },
    Resources: null,
    Settings: { ProfileUUID: plan.childPageUuid },
    State: 0,
    States: [{ Image: `Images/${ENTRY_IMAGE}`, Title: ENTRY_TITLE }],
    UUID: 'com.elgato.streamdeck.profile.openchild'
  };
  const imagesDir = path.join(plan.scenesPageDir, 'Images');
  fs.mkdirSync(imagesDir, { recursive: true });
  fs.copyFileSync(path.join(SOURCE_DIR, 'Images', ENTRY_IMAGE), path.join(imagesDir, ENTRY_IMAGE));
  fs.writeFileSync(pageManifestPath, JSON.stringify(page));
}

// ---------------------------------------------------------------- verify (from disk)
/**
 * Read one written child page back from disk and assert every cell.
 * `placedAnywhere` is shared across pages so an action cannot appear on both.
 */
function verifyPage(plan, page, placedAnywhere) {
  const problems = [];
  const pageDir = path.join(plan.profileDir, 'Profiles', page.uuid.toUpperCase());
  if (!fs.existsSync(path.join(pageDir, 'manifest.json'))) {
    return [`${page.name} manifest missing at ${pageDir}`];
  }
  const kp = keypad(readJson(path.join(pageDir, 'manifest.json')));
  if (!kp) return [`${page.name} has no Keypad controller`];

  const seen = new Map();
  const ids = new Set();
  for (const [cell, action] of Object.entries(kp.Actions)) {
    const [c, r] = cell.split(',').map(Number);
    if (!Number.isInteger(c) || !Number.isInteger(r) || c < 0 || r < 0 || c >= GRID_COLS || r >= GRID_ROWS) {
      problems.push(`${page.name} cell ${cell} is outside the ${GRID_COLS}x${GRID_ROWS} keypad`);
      continue;
    }
    if (ids.has(action.ActionID)) problems.push(`${page.name}: duplicate ActionID ${action.ActionID} at ${cell}`);
    ids.add(action.ActionID);
    if (action.UUID === 'com.elgato.streamdeck.profile.backtoparent') continue;
    if (action.UUID === 'com.elgato.streamdeck.profile.openchild') {
      const to = action.Settings && action.Settings.ProfileUUID;
      if (cell !== NAV_CELL) problems.push(`${page.name}: navigation key must sit at ${NAV_CELL}, found at ${cell}`);
      if (!to) problems.push(`${page.name}: navigation key at ${cell} has no ProfileUUID`);
      else if (to.toLowerCase() !== page.nav.to.toLowerCase()) {
        problems.push(`${page.name}: navigation key points at ${to}, expected ${page.nav.to}`);
      }
      const navImg = action.States && action.States[0] && action.States[0].Image;
      if (navImg !== `Images/${page.nav.image}`) problems.push(`${page.name}: navigation key art is ${navImg}`);
      else if (!fs.existsSync(path.join(pageDir, navImg))) problems.push(`${page.name}: navigation art missing: ${navImg}`);
      continue;
    }
    if (seen.has(action.UUID)) problems.push(`${page.name}: ${action.UUID} placed twice (${seen.get(action.UUID)}, ${cell})`);
    seen.set(action.UUID, cell);
    if (placedAnywhere.has(action.UUID)) problems.push(`action ${action.UUID} is on both pages (${placedAnywhere.get(action.UUID)}, ${page.name} ${cell})`);
    placedAnywhere.set(action.UUID, `${page.name} ${cell}`);

    const states = action.States || [];
    if (!states.length) problems.push(`${page.name} ${cell} ${action.UUID} has no States`);
    states.forEach((st, i) => {
      const file = st.Image ? path.join(pageDir, st.Image) : null;
      if (!st.Image || !/^Images\/[A-Za-z0-9_-]+\.png$/.test(st.Image)) {
        problems.push(`${page.name} ${cell} ${action.UUID} state ${i} image is not Images/<slug>.png (${st.Image})`);
        return;
      }
      if (!fs.existsSync(file)) {
        problems.push(`${page.name} ${cell} ${action.UUID} state ${i} image missing on disk: ${st.Image}`);
        return;
      }
      const size = pngInfo(file);
      if (!size) problems.push(`${page.name} ${cell} ${action.UUID} state ${i} ${st.Image} is not a PNG`);
      else if (size.width !== 144 || size.height !== 144) {
        problems.push(`${page.name} ${cell} ${action.UUID} state ${i} ${st.Image} is ${size.width}x${size.height}, expected 144x144`);
      } else if (size.bytes <= 1024) {
        problems.push(`${page.name} ${cell} ${action.UUID} state ${i} ${st.Image} is ${size.bytes} bytes (blank render)`);
      }
    });
  }

  // the back key and the navigation key must both exist, wherever the page's keys are
  const back = kp.Actions[BACK_CELL];
  if (!back) problems.push(`${page.name}: back key missing at ${BACK_CELL}`);
  else if (back.UUID !== 'com.elgato.streamdeck.profile.backtoparent') {
    problems.push(`${page.name}: cell ${BACK_CELL} is ${back.UUID}, expected backtoparent`);
  }
  const nav = kp.Actions[NAV_CELL];
  if (!nav) problems.push(`${page.name}: navigation key missing at ${NAV_CELL}`);
  else if (nav.UUID !== 'com.elgato.streamdeck.profile.openchild') {
    problems.push(`${page.name}: cell ${NAV_CELL} is ${nav.UUID}, expected profile.openchild`);
  }

  const expected = page.layout.map((l) => l.uuid);
  for (const uuid of expected) {
    if (!seen.has(uuid)) problems.push(`${page.name}: manifest action ${uuid} is not placed on this page`);
  }
  for (const uuid of seen.keys()) {
    if (!expected.includes(uuid)) problems.push(`${page.name} holds ${uuid}, which this page does not declare`);
  }
  return problems;
}

function pngInfo(file) {
  const buf = fs.readFileSync(file);
  if (buf.length < 24 || buf.readUInt32BE(0) !== 0x89504e47) return null;
  return { width: buf.readUInt32BE(16), height: buf.readUInt32BE(20), bytes: buf.length };
}

function verify(plan) {
  const problems = [];

  // 1. the entry key on Scenes 1
  const scenesManifest = readJson(path.join(plan.scenesPageDir, 'manifest.json'));
  const entry = keypad(scenesManifest).Actions[CELL];
  if (!entry) problems.push(`entry key missing at ${SCENES_PAGE_NAME} cell ${CELL}`);
  else {
    if (entry.UUID !== 'com.elgato.streamdeck.profile.openchild') {
      problems.push(`entry key UUID is ${entry.UUID}, expected profile.openchild`);
    }
    const target = entry.Settings && entry.Settings.ProfileUUID;
    if (!target) problems.push('entry key has no Settings.ProfileUUID');
    else if (target.toLowerCase() !== plan.childPageUuid.toLowerCase()) {
      problems.push(`entry key points at ${target}, expected ${plan.childPageUuid}`);
    }
    const img = entry.States && entry.States[0] && entry.States[0].Image;
    if (!img || !/^Images\/.+\.png$/.test(img)) problems.push(`entry key image is not Images/<slug>.png (${img})`);
    else if (!fs.existsSync(path.join(plan.scenesPageDir, img))) problems.push(`entry key image missing on disk: ${img}`);
  }

  // 2. both child pages resolve, hold their own actions exactly once, and carry the
  //    navigation key and the back key
  const pages = [
    {
      uuid: plan.childPageUuid,
      name: PAGE1_NAME,
      layout: plan.layout,
      nav: { to: plan.page2Uuid, image: NAV_IMAGE }
    },
    {
      uuid: plan.page2Uuid,
      name: PAGE2_NAME,
      layout: plan.page2Layout,
      nav: { to: plan.childPageUuid, image: NAV_BACK_IMAGE }
    }
  ];
  const placedAnywhere = new Map();
  for (const page of pages) problems.push(...verifyPage(plan, page, placedAnywhere));

  const expectedAll = new Set([
    ...plan.layout.map((l) => l.uuid),
    ...plan.page2Layout.map((l) => l.uuid)
  ]);
  for (const uuid of plan.pluginManifest.Actions.map((a) => a.UUID)) {
    if (!placedAnywhere.has(uuid)) problems.push(`manifest action ${uuid} sits on neither child page`);
  }
  for (const uuid of placedAnywhere.keys()) {
    if (!expectedAll.has(uuid)) problems.push(`a child page holds ${uuid}, which is not in the manifest`);
  }


  // 3. the parent page's own image refs still resolve (a write must not break neighbours)
  for (const [cell, action] of Object.entries(keypad(scenesManifest).Actions || {})) {
    for (const st of action.States || []) {
      if (!st.Image) continue;
      if (!/\.png$|\.svg$/i.test(st.Image)) problems.push(`neighbour ${cell} ${action.UUID} has an extensionless image ref (${st.Image})`);
      else if (!fs.existsSync(path.join(plan.scenesPageDir, st.Image))) problems.push(`neighbour ${cell} image missing on disk: ${st.Image}`);
    }
  }

  return problems;
}

// ---------------------------------------------------------------- main
function main() {
  const plan = buildPlan();

  const summary = {
    ok: true,
    mode: WRITE ? 'write' : 'dry-run',
    sandbox: sandbox(),
    profile: plan.profileDir,
    scenesPage: `${SCENES_PAGE_NAME} (${plan.scenesUuid})`,
    cell: CELL,
    cellFree: plan.cellFree,
    childPageUuid: plan.childPageUuid,
    page2Uuid: plan.page2Uuid,
    page1Keys: plan.layout.length + 2,
    page2Keys: plan.page2Layout.length + 2,
    pluginsDir: getPluginsDir()
  };

  log(`TikBox deploy — ${summary.mode}${summary.sandbox ? ' (SANDBOX)' : ''}`);
  log(`  profile      ${plan.profileDir}`);
  log(`  Scenes 1     ${plan.scenesUuid}`);
  log(`  entry cell   ${CELL}${plan.cellFree ? ' (free)' : ' (OCCUPIED)'}`);
  log(`  page 1       ${plan.childPageUuid}  ${plan.layout.length} actions + nav ${NAV_CELL} + back ${BACK_CELL}`);
  log(`  page 2       ${plan.page2Uuid}  ${plan.page2Layout.length} actions + nav ${NAV_CELL} + back ${BACK_CELL}`);
  log(`  grid         ${GRID_COLS}x${GRID_ROWS} keypad (Stream Deck + XL, 20GBX9901)`);
  log(`  plugin dir   ${getPluginsDir()}`);

  if (!plan.cellFree) {
    const h = plan.holder;
    die(
      `cell ${CELL} on ${SCENES_PAGE_NAME} is occupied by ${h.UUID} (ActionID ${h.ActionID}). ` +
        `Refusing to overwrite a hand-placed key. Pick another cell with --cell=C,R.`
    );
  }

  // art must exist before anything is planned into place
  for (const a of plan.pluginManifest.Actions) {
    for (const st of a.States) {
      const file = path.join(SOURCE_DIR, st.Image);
      if (!fs.existsSync(file)) die(`missing art: ${st.Image} for ${a.UUID} (run tools/gen-icons.js)`);
    }
  }

  if (!WRITE) {
    log('\nDry run. Nothing written. Re-run with --write to apply.');
    if (JSON_OUT) console.log(JSON.stringify(summary));
    return;
  }

  // gate
  if (sandbox()) {
    log('\n! Sandbox mode: STREAMDECK_PROFILES_PATH/PLUGINS_PATH set, app gate bypassed by design.');
  } else {
    const probe = probeStreamDeck();
    if (!probe.known) {
      die('cannot determine whether Stream Deck is running (probe gave no answer). Refusing to write.');
    }
    if (probe.count !== 0) {
      die(`Stream Deck is running (${probe.count} process). Quit it first — the app rewrites profiles on exit.`);
    }
  }

  // backup, then write
  const backup = backupProfile(plan.profileDir);
  log(`\n  backup       ${backup}`);

  copyDir(SOURCE_DIR, path.join(getPluginsDir(), PLUGIN_NAME));
  const page1Dir = writeChildPage(plan, {
    uuid: plan.childPageUuid,
    name: PAGE1_NAME,
    layout: plan.layout,
    nav: { cell: NAV_CELL, uuid: plan.page2Uuid, image: NAV_IMAGE, title: 'PAGE 2' }
  });
  const page2Dir = writeChildPage(plan, {
    uuid: plan.page2Uuid,
    name: PAGE2_NAME,
    layout: plan.page2Layout,
    nav: { cell: NAV_CELL, uuid: plan.childPageUuid, image: NAV_BACK_IMAGE, title: 'PAGE 1' }
  });
  writeEntryKey(plan);

  const problems = verify(plan);

  summary.backup = backup;
  summary.page1Dir = page1Dir;
  summary.page2Dir = page2Dir;
  summary.problems = problems;

  if (problems.length) {
    summary.ok = false;
    if (JSON_OUT) console.log(JSON.stringify(summary));
    else {
      console.error(`\n✗ read-back failed with ${problems.length} problem(s):`);
      for (const p of problems) console.error(`   - ${p}`);
      console.error(`\nThe backup is at ${backup}`);
    }
    process.exit(1);
  }

  log(
    `\n✓ read-back verified from disk: entry key at ${CELL}; ` +
      `${plan.layout.length} actions + nav + back on ${plan.childPageUuid}; ` +
      `${plan.page2Layout.length} actions + nav + back on ${plan.page2Uuid}`
  );
  log('  (nothing was pressed; verification is file-based only)');
  if (JSON_OUT) console.log(JSON.stringify(summary));
}

if (require.main === module) main();
module.exports = {
  buildPlan,
  verify,
  probeStreamDeck,
  CHILD_PAGE_UUID,
  CHILD_PAGE2_UUID,
  DEFAULT_CELL,
  BACK_CELL,
  NAV_CELL,
  GRID_COLS,
  GRID_ROWS
};
