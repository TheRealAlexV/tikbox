/**
 * Node harness for the overlay self-refresh ("deploy watch") logic.
 *
 * overlay-client.js is a browser script, so pytest cannot import it. This
 * harness requires the same file every widget loads, injects a fake clock,
 * fetch, document and location, and asserts the properties that matter:
 *
 *   1. a constant build id never reloads and never touches the DOM (5 minutes
 *      of polls at the real 60 s cadence);
 *   2. a changed build id reloads exactly once, and cannot reload twice for
 *      the same id even if the reloaded page came back with a cached script;
 *   3. a failing endpoint (500, bad JSON, network error) reloads not at all;
 *   4. a hidden document defers the reload until it is visible.
 *
 * Exits non-zero on the first failure, prints "all assertions passed" on
 * success. backend/tests/test_overlay_build_watch.py runs it via node.
 */

import assert from 'node:assert/strict';
import { createRequire } from 'node:module';

const require = createRequire(import.meta.url);
const {
  startBuildWatch,
  TB_BUILD_POLL_MS,
  TB_BUILD_FIRST_CHECK_MS,
} = require('../../frontend/overlays/overlay-client.js');

// --- fixtures --------------------------------------------------------------

function makeClock() {
  let now = 0;
  const timers = [];

  const schedule = (fn, ms, every) => {
    const timer = { at: now + ms, fn, every, cancelled: false };
    timers.push(timer);
    return timer;
  };

  return {
    setTimeout: (fn, ms) => schedule(fn, ms, null),
    setInterval: (fn, ms) => schedule(fn, ms, ms),
    clearTimeout: (t) => { if (t) t.cancelled = true; },
    clearInterval: (t) => { if (t) t.cancelled = true; },
    advance(ms) {
      const target = now + ms;
      for (;;) {
        const due = timers
          .filter((t) => !t.cancelled && t.at <= target)
          .sort((a, b) => a.at - b.at)[0];
        if (!due) break;
        now = due.at;
        if (due.every == null) due.cancelled = true;
        else due.at += due.every;
        due.fn();
      }
      now = target;
    },
    get now() {
      return now;
    },
  };
}

const flush = () => new Promise((resolve) => setImmediate(resolve));

function makeStorage() {
  const items = new Map();
  return {
    getItem: (key) => (items.has(key) ? items.get(key) : null),
    setItem: (key, value) => { items.set(key, String(value)); },
  };
}

/**
 * A document that records every property read and every write. The watch may
 * read visibilityState; any write or any other read is a layout touch and
 * fails the "no visual change" assertion.
 */
function makeDocument(visibilityState = 'visible') {
  const state = { reads: [], writes: 0, hidden: visibilityState === 'hidden' };
  const doc = new Proxy(
    {},
    {
      get(_target, prop) {
        state.reads.push(String(prop));
        if (prop === 'visibilityState') return state.hidden ? 'hidden' : 'visible';
        return undefined;
      },
      set(_target, prop) {
        state.writes += 1;
        throw new Error(`build watch wrote document.${String(prop)}`);
      },
    }
  );
  return { doc, state };
}

function makeWindow(doc) {
  const window = {
    document: doc,
    sessionStorage: makeStorage(),
    reloadCount: 0,
    events: [],
    location: { reload() { window.reloadCount += 1; } },
    dispatchEvent(event) {
      window.events.push(event.type);
      return !event.defaultPrevented;
    },
  };
  class FakeEvent {
    constructor(type, init = {}) {
      this.type = type;
      this.cancelable = !!init.cancelable;
      this.defaultPrevented = false;
    }
    preventDefault() {
      this.defaultPrevented = true;
    }
  }
  class FakeCustomEvent extends FakeEvent {
    constructor(type, init = {}) {
      super(type, init);
      this.detail = init.detail;
    }
  }
  window.Event = FakeEvent;
  window.CustomEvent = FakeCustomEvent;
  return window;
}

function makeFetch(builds) {
  const calls = [];
  const fn = (url, init) => {
    calls.push({ url, init });
    const next = builds.length > 1 ? builds.shift() : builds[0];
    if (next && next.reject) return Promise.reject(new Error('network down'));
    if (next && next.status) {
      return Promise.resolve({ ok: false, status: next.status, json: async () => ({}) });
    }
    if (next && next.badJson) {
      return Promise.resolve({ ok: true, status: 200, json: async () => { throw new Error('bad json'); } });
    }
    return Promise.resolve({ ok: true, status: 200, json: async () => ({ build: next.build }) });
  };
  fn.calls = calls;
  return fn;
}

function start({ build, builds, visibilityState = 'visible', buildOverride }) {
  const clock = makeClock();
  const { doc, state } = makeDocument(visibilityState);
  const window = makeWindow(doc);
  const fetchImpl = makeFetch(builds);
  const watch = startBuildWatch({
    window,
    document: doc,
    fetch: fetchImpl,
    setTimeout: clock.setTimeout,
    setInterval: clock.setInterval,
    clearTimeout: clock.clearTimeout,
    clearInterval: clock.clearInterval,
    build: buildOverride === undefined ? build : buildOverride,
  });
  return { clock, state, window, fetchImpl, watch, doc };
}

// --- 1. constant build: five minutes of polls, no reload, no DOM touch ------

{
  const h = start({ build: '0074a57-1796976515', builds: [{ build: '0074a57-1796976515' }] });
  assert.equal(clockRegistrationOk(h), true);
  h.clock.advance(TB_BUILD_FIRST_CHECK_MS);
  await flush();
  assert.equal(h.window.reloadCount, 0, 'first check with the same build must not reload');

  for (let minute = 0; minute < 5; minute += 1) {
    h.clock.advance(60000);
    await flush();
    assert.equal(h.window.reloadCount, 0, `minute ${minute + 1}: constant build must not reload`);
  }
  assert.equal(h.clock.now, TB_BUILD_FIRST_CHECK_MS + 5 * 60000, 'ran five minutes of polls');

  assert.equal(h.window.reloadCount, 0, 'zero reloads over five minutes of a constant build');
  assert.deepEqual(h.window.events, [], 'no build-changed events when the build is unchanged');
  assert.equal(h.state.writes, 0, 'no DOM writes: a build check is invisible');
  assert.equal(
    h.state.reads.every((prop) => prop === 'visibilityState'),
    true,
    'the watch reads nothing from the document except visibilityState'
  );
  assert.equal(h.fetchImpl.calls.length, 6, 'one check 5 s after load plus five at 60 s');
  assert.equal(
    h.fetchImpl.calls.every((c) => c.init && c.init.cache === 'no-store'),
    true,
    'every check bypasses caches'
  );
  assert.equal(h.fetchImpl.calls[0].url, '/overlays/build.json', 'default endpoint');
}

function clockRegistrationOk(h) {
  assert.equal(TB_BUILD_POLL_MS, 60000, 'poll cadence is 60 s');
  assert.equal(TB_BUILD_FIRST_CHECK_MS, 5000, 'first check is 5 s after load');
  return true;
}

// --- 2. changed build: exactly one reload, never a loop ---------------------

{
  const h = start({ build: 'old', builds: [{ build: 'new' }] });
  h.clock.advance(TB_BUILD_FIRST_CHECK_MS);
  await flush();
  assert.equal(h.window.reloadCount, 1, 'a new build reloads the document once');
  assert.deepEqual(h.window.events, ['tikbox:build-changed'], 'a cancellation seam is offered');

  for (let minute = 0; minute < 5; minute += 1) {
    h.clock.advance(60000);
    await flush();
  }
  assert.equal(h.window.reloadCount, 1, 'the same new build never reloads a second time');
}

// --- 2b. reloaded page came back with a cached (old) script ------------------

{
  const h = start({ build: 'old', builds: [{ build: 'new' }] });
  h.window.sessionStorage.setItem('tikbox:build-reloaded', 'new');
  h.clock.advance(TB_BUILD_FIRST_CHECK_MS);
  await flush();
  assert.equal(h.window.reloadCount, 0, 'one reload per build id even when the script is stale');
  assert.equal(h.watch.baseline, 'new', 'the stale page adopts the id it already tried');
}

// --- 3. failing endpoint: never reload, never throw ------------------------

for (const failure of [
  { name: 'HTTP 500', builds: [{ status: 500 }] },
  { name: 'malformed JSON', builds: [{ badJson: true }] },
  { name: 'network error', builds: [{ reject: true }] },
]) {
  const h = start({ build: 'old', builds: failure.builds });
  h.clock.advance(TB_BUILD_FIRST_CHECK_MS);
  await flush();
  h.clock.advance(300000);
  await flush();
  assert.equal(h.window.reloadCount, 0, `${failure.name}: fail soft, zero reloads`);
  assert.deepEqual(h.window.events, [], `${failure.name}: no events`);
  assert.equal(h.state.writes, 0, `${failure.name}: no DOM writes`);
}

// --- 4. hidden document defers the reload until visible ---------------------

{
  const h = start({ build: 'old', builds: [{ build: 'new' }], visibilityState: 'hidden' });
  h.clock.advance(TB_BUILD_FIRST_CHECK_MS);
  await flush();
  assert.equal(h.window.reloadCount, 0, 'hidden document does not reload');

  h.state.hidden = false;
  h.clock.advance(60000);
  await flush();
  assert.equal(h.window.reloadCount, 1, 'visible document reloads on the next poll');

  h.clock.advance(300000);
  await flush();
  assert.equal(h.window.reloadCount, 1, 'still only once for that build id');
}

// --- 5. unstamped script (plain file): first answer is the baseline --------

{
  const h = start({ buildOverride: null, builds: [{ build: 'served-later' }] });
  h.clock.advance(TB_BUILD_FIRST_CHECK_MS);
  await flush();
  assert.equal(h.window.reloadCount, 0, 'an unknown starting build never reloads');
  assert.equal(h.watch.baseline, 'served-later', 'it adopts the served build instead');
}

console.log('all assertions passed');
