/**
 * Node harness for the Phase 7 client-side stream scoping predicate.
 *
 * overlay-client.js is a browser script, so pytest cannot import it. This file
 * loads it the same way the other frontend harnesses do (CommonJS require) and
 * asserts the predicate plus handleMessage's filtering behaviour. Exits non-zero
 * on the first failure; backend/tests/test_stream_scope.py runs it via node.
 */

import assert from 'node:assert';
import { createRequire } from 'node:module';

const require = createRequire(import.meta.url);
const {
  acceptsStreamFrame,
  readStreamScope,
  TikBoxOverlay,
} = require('../../frontend/overlays/overlay-client.js');

const chat = (streamId) => {
  const msg = { event_type: 'chat', username: 'viewer', message: 'hi' };
  if (streamId !== undefined) msg.stream_id = streamId;
  return msg;
};

// --- predicate -------------------------------------------------------------

// Scoped to 'default'
assert.equal(acceptsStreamFrame(chat('default'), 'default'), true, 'matching id passes');
assert.equal(acceptsStreamFrame(chat('alpha'), 'default'), false, 'non-matching id is dropped');
assert.equal(acceptsStreamFrame(chat(undefined), 'default'), true, 'absent stream_id passes');
assert.equal(acceptsStreamFrame(chat(''), 'default'), true, 'empty stream_id passes');

// Unscoped: no parameter and explicit 'all'
assert.equal(acceptsStreamFrame(chat('alpha'), null), true, 'no scope accepts every stream');
assert.equal(acceptsStreamFrame(chat('alpha'), ''), true, 'empty scope accepts every stream');
assert.equal(acceptsStreamFrame(chat('alpha'), 'all'), true, 'all accepts every stream');

// Control frames never dropped, even if they ever grow a stream_id
for (const type of ['overlay_visibility', 'alerts_mute', 'alerts_volume', 'clear_overlays', 'state']) {
  assert.equal(
    acceptsStreamFrame({ type, event_type: type, stream_id: 'alpha' }, 'default'),
    true,
    `${type} control frame passes`
  );
}

// Garbage never throws
assert.equal(acceptsStreamFrame(null, 'default'), true);
assert.equal(acceptsStreamFrame('nope', 'default'), true);
assert.equal(acceptsStreamFrame({}, 'default'), true);

// --- query parameter -------------------------------------------------------

assert.equal(readStreamScope(''), null);
assert.equal(readStreamScope('?foo=1'), null);
assert.equal(readStreamScope('?stream=all'), null);
assert.equal(readStreamScope('?stream='), null);
assert.equal(readStreamScope('?stream=%20'), null);
assert.equal(readStreamScope('?stream=default'), 'default');
assert.equal(readStreamScope('?a=1&stream=alpha'), 'alpha');
assert.equal(readStreamScope('?stream=%5Bweird%5D'), '[weird]', 'decoded verbatim');

// --- page scoping through handleMessage ------------------------------------

// A page scoped to 'default' (fake browser globals; no real socket is opened)
globalThis.window = {
  location: { protocol: 'http:', hostname: 'localhost', port: '8981', search: '?stream=default' },
};
globalThis.WebSocket = class {
  close() {}
};

const scoped = new TikBoxOverlay({ reconnectInterval: 10 });
const seen = [];
scoped.on('*', (m) => seen.push(m));
scoped.handleMessage(chat('default'));
scoped.handleMessage(chat('alpha'));
scoped.handleMessage(chat(undefined));
scoped.handleMessage({ type: 'overlay_visibility', event_type: 'overlay_visibility', visible: false });
assert.deepEqual(
  seen.map((m) => m.stream_id),
  ['default', undefined, undefined],
  'scoped page: own stream + id-less frames only'
);

// Unscoped page: every frame still arrives, exactly as before this phase
globalThis.window.location.search = '';
const unscoped = new TikBoxOverlay({ reconnectInterval: 10 });
const all = [];
unscoped.on('*', (m) => all.push(m));
unscoped.handleMessage(chat('default'));
unscoped.handleMessage(chat('alpha'));
assert.equal(all.length, 2, 'unscoped page accepts every stream');

console.log('stream scope harness: all assertions passed');
