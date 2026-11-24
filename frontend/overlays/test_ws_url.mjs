/**
 * TikBox overlay WebSocket URL test.
 *
 * Plain Node, no DOM, no browser. Run:
 *   node frontend/overlays/test_ws_url.mjs
 *
 * Locks the same-origin contract: the overlay socket must follow the page's
 * scheme and port, never a hardcoded backend port.
 */
import assert from 'node:assert/strict';
import { createRequire } from 'node:module';

const require = createRequire(import.meta.url);
const { resolveWsUrl } = require('./overlay-client.js');

const cases = [
  [
    'https page, default port -> wss on 443',
    { protocol: 'https:', hostname: 'example.com', port: '' },
    undefined,
    'wss://example.com/ws',
  ],
  [
    'http page on 8080 -> ws keeps the page port',
    { protocol: 'http:', hostname: 'example.com', port: '8080' },
    undefined,
    'ws://example.com:8080/ws',
  ],
  [
    'https page on 8443 -> wss keeps the page port',
    { protocol: 'https:', hostname: 'example.com', port: '8443' },
    undefined,
    'wss://example.com:8443/ws',
  ],
  [
    'explicit override wins unchanged',
    { protocol: 'https:', hostname: 'example.com', port: '' },
    'ws://custom-host:1234/ws',
    'ws://custom-host:1234/ws',
  ],
];

for (const [name, loc, override, expected] of cases) {
  const actual = resolveWsUrl(override, loc);
  assert.equal(actual, expected, `${name}: expected ${expected}, got ${actual}`);
  console.log(`ok - ${name}`);
}

console.log(`\nAll ${cases.length} resolveWsUrl cases passed.`);
