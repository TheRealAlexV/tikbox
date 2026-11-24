/**
 * TikBox overlay WebSocket URL test.
 *
 * Plain Node, no DOM, no browser. Run:
 *   node frontend/tests/test_ws_url.mjs
 *
 * Locks the same-origin contract: the overlay socket must follow the page's
 * scheme and port, never a hardcoded backend port. It also locks the failure
 * mode: no location means a throw, never a made-up localhost socket.
 */
import assert from 'node:assert/strict';
import { createRequire } from 'node:module';

const require = createRequire(import.meta.url);
const { resolveWsUrl } = require('../overlays/overlay-client.js');

let passed = 0;

const eqCases = [
  [
    'https page, default port -> wss on 443, no port appended',
    { protocol: 'https:', hostname: 'example.com', port: '' },
    undefined,
    'wss://example.com/ws',
  ],
  [
    'https page, no port -> wss with no port appended',
    { protocol: 'https:', hostname: 'tikbox.therealalexv.com', port: '' },
    undefined,
    'wss://tikbox.therealalexv.com/ws',
  ],
  [
    'http page, no port -> ws',
    { protocol: 'http:', hostname: 'example.com', port: '' },
    undefined,
    'ws://example.com/ws',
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
  [
    'explicit override wins on a non-standard page port',
    { protocol: 'https:', hostname: 'example.com', port: '8443' },
    'wss://custom-host/ws',
    'wss://custom-host/ws',
  ],
  [
    'localhost is kept only when it is literally the page host',
    { protocol: 'http:', hostname: 'localhost', port: '8080' },
    undefined,
    'ws://localhost:8080/ws',
  ],
];

const throwCases = [
  ['no arguments -> throws', () => resolveWsUrl(), /requires a location object/],
  ['(undefined, null) -> throws', () => resolveWsUrl(undefined, null), /requires a location object/],
  ['(undefined, undefined) -> throws', () => resolveWsUrl(undefined, undefined), /requires a location object/],
  ['location without hostname -> throws', () => resolveWsUrl(undefined, { protocol: 'https:', port: '' }), /requires loc\.hostname/],
  ['file: page -> throws instead of guessing a scheme', () => resolveWsUrl(undefined, { protocol: 'file:', hostname: '', port: '' }), /requires loc\.hostname/],
];

for (const [name, loc, override, expected] of eqCases) {
  const actual = resolveWsUrl(override, loc);
  assert.equal(actual, expected, `${name}: expected ${expected}, got ${actual}`);
  console.log(`ok - ${name}`);
  passed += 1;
}

for (const [name, fn, pattern] of throwCases) {
  let error;
  try {
    error = null;
    fn();
  } catch (err) {
    error = err;
  }
  assert.ok(error instanceof Error, `${name}: expected a thrown Error, got ${error}`);
  assert.match(error.message, pattern, `${name}: message was "${error.message}"`);
  assert.match(error.message, /window\.location/, `${name}: message must name the fix`);
  console.log(`ok - ${name} (${error.message})`);
  passed += 1;
}

// Regression guard: the old helper invented a localhost host. No argument
// combination may ever produce "localhost" unless localhost is the page host.
const guardLocations = [
  { protocol: 'https:', hostname: 'tikbox.therealalexv.com', port: '' },
  { protocol: 'https:', hostname: 'example.com', port: '8443' },
  { protocol: 'http:', hostname: '127.0.0.1', port: '8080' },
  { protocol: 'http:', hostname: 'overlays.test', port: '' },
];
const guardOverrides = [undefined, null, '', 'wss://elsewhere.test/ws'];

for (const loc of guardLocations) {
  for (const override of guardOverrides) {
    const url = resolveWsUrl(override, loc);
    assert.ok(
      !url.includes('localhost'),
      `localhost leaked for ${JSON.stringify(loc)} override=${override}: ${url}`
    );
  }
}
console.log(`ok - no localhost invented across ${guardLocations.length * guardOverrides.length} argument combinations`);
passed += 1;

console.log(`\nAll ${passed} resolveWsUrl cases passed.`);
