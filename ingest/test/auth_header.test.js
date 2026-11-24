// Regression test: the daemon authenticates the /ingest handshake with an
// `Authorization: Bearer <token>` header and never with a URL query string.
//
// The query-string carrier is what put the token into uvicorn's access log on
// every reconnect, so this asserts both halves: the header is present on the
// upgrade, and req.url carries no token (and no query at all).
//
//   node ingest/test/auth_header.test.js

'use strict';

const assert = require('node:assert');
const WebSocket = require('ws');
const path = require('node:path');

const { TikTokConnector } = require(path.join(__dirname, '..', 'src', 'connector.js'));

// Token shaped like the real one (openssl rand -hex 32).
const TOKEN = 'f0e1d2c3b4a5968778695a4b3c2d1e0ff0e1d2c3b4a5968778695a4b3c2d1e0f';

async function main() {
  const captured = { url: null, authorization: null };
  const server = new WebSocket.Server({ port: 0, host: '127.0.0.1' });
  await new Promise((resolve) => server.once('listening', resolve));
  const { port } = server.address();

  server.on('connection', (socket, req) => {
    captured.url = req.url;
    captured.authorization = req.headers.authorization || null;
    socket.close();
  });

  const connector = new TikTokConnector({
    streamerHandle: 'someone',
    backendWsUrl: `ws://127.0.0.1:${port}/ingest`,
    ingestToken: TOKEN,
    reconnectIntervalMs: 60000,
  });
  // Do not start the TikTok side; only the backend handshake is under test.
  connector.initWebSocket();

  const deadline = Date.now() + 3000;
  while (captured.authorization === null && Date.now() < deadline) {
    await new Promise((resolve) => setTimeout(resolve, 25));
  }

  const results = [];
  const check = (name, fn) => {
    try {
      fn();
      results.push(true);
      console.log(`ok   ${name}`);
    } catch (err) {
      results.push(false);
      process.stdout.write(`FAIL ${name}\n     ${err.message}\n`);
    }
  };

  check('the handshake carried an Authorization: Bearer header', () => {
    assert.strictEqual(captured.authorization, `Bearer ${TOKEN}`);
  });

  check('the handshake URL carried no token and no query string', () => {
    assert.strictEqual(captured.url, '/ingest');
    assert.ok(!/token/i.test(captured.url), `token in URL: ${captured.url}`);
  });

  if (connector.wsClient) connector.wsClient.terminate();
  await new Promise((resolve) => server.close(resolve));

  const failed = results.filter((r) => !r).length;
  console.log(`\n${results.length - failed} passed, ${failed} failed`);
  process.exit(failed === 0 ? 0 : 1);
}

main().catch((err) => {
  console.error('test harness crashed:', err);
  process.exit(1);
});
