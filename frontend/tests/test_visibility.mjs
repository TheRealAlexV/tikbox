/**
 * Overlay visibility contract.
 *
 * The overlayvis Stream Deck key must reach every widget, not just a DB row.
 * Every widget loads overlay-client.js, so the shared library owns the flag:
 * it applies the persisted value on load and follows live
 * `overlay_visibility` frames.
 *
 * Plain Node, no browser. Run:
 *   node frontend/tests/test_visibility.mjs
 */
import assert from 'node:assert/strict';
import { createRequire } from 'node:module';

const require = createRequire(import.meta.url);
const {
  TikBoxOverlay,
  visibilityStyle,
  applyOverlayVisibility,
} = require('../overlays/overlay-client.js');

let passed = 0;
function ok(name, fn) {
  fn();
  passed++;
  console.log(`  ok ${name}`);
}

console.log('visibility style');
ok('visible leaves the widget untouched', () => {
  assert.equal(visibilityStyle(true), '');
});
ok('hidden is a real CSS value', () => {
  assert.equal(visibilityStyle(false), 'hidden');
});

console.log('applyOverlayVisibility');
ok('hidden flag hides the body', () => {
  const doc = { body: { style: {} } };
  applyOverlayVisibility(doc, false);
  assert.equal(doc.body.style.visibility, 'hidden');
});
ok('showing clears the style', () => {
  const doc = { body: { style: {} } };
  applyOverlayVisibility(doc, false);
  applyOverlayVisibility(doc, true);
  assert.equal(doc.body.style.visibility, '');
});
ok('a missing document never throws', () => {
  applyOverlayVisibility(null, false);
});

console.log('TikBoxOverlay wiring');
const bodyStyle = {};
global.document = {
  readyState: 'complete',
  body: { style: bodyStyle },
  documentElement: { style: {} },
  addEventListener() {},
};
global.fetch = async () => ({ ok: true, json: async () => ({ visible: false }) });
global.WebSocket = class {
  constructor() {
    this.readyState = 0;
  }
  close() {}
};
const quietConsole = console.error;
console.error = () => {};

try {
  const overlay = new TikBoxOverlay({ wsUrl: 'ws://example.test/ws' });

  ok('registers a live overlay_visibility handler', () => {
    assert.ok(Array.isArray(overlay.handlers.overlay_visibility));
    assert.equal(overlay.handlers.overlay_visibility.length, 1);
  });

  // The persisted read is a microtask chain; flush it.
  await new Promise((resolve) => setImmediate(resolve));
  ok('applies the persisted flag on load', () => {
    assert.equal(bodyStyle.visibility, 'hidden');
  });

  ok('a broadcast shows the widget again', () => {
    overlay.handleMessage({ type: 'overlay_visibility', visible: true });
    assert.equal(bodyStyle.visibility, '');
  });

  ok('a broadcast hides the widget', () => {
    overlay.handleMessage({ type: 'overlay_visibility', visible: false });
    assert.equal(bodyStyle.visibility, 'hidden');
  });
} finally {
  console.error = quietConsole;
  delete global.document;
  delete global.fetch;
  delete global.WebSocket;
}

console.log(`\n${passed} checks passed`);
