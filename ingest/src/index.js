require('dotenv').config();
const log = require('./redact');
const { crashGuard } = require('./crash_guard');
const { StreamReconciler } = require('./reconciler');

// tiktok-live-connector 2.5.0 throws out of its own message handler on a
// WebcastRoomUserSeqMessage with no `ranksList` (dist/legacy.js:140). Left
// uncaught that exits node; systemd restarts it, and every restart is a signed
// connect against a 5/minute signer budget, so one schema defect becomes a
// connect storm and a parked signer. Install the absorber before any library
// code can run. Non-library throws still exit; the unit's StartLimit stops a
// crash storm. See src/crash_guard.js.
crashGuard.install(process);

// The daemon no longer owns a handle. The backend's stream table does, and the
// reconciler polls `/api/ingest/streams` for it: one process, one WebSocket,
// one TikTok connector per enabled stream. With the seeded single `default`
// row, this behaves exactly like the previous single-handle daemon --
// TIKBOX_STREAMER_HANDLE still overrides that row's handle.
log.info('[TikBox Ingest Daemon] Starting; stream list comes from the backend.');

// The /ingest handshake is authenticated by a shared token sent as
// `Authorization: Bearer <token>`. This daemon lets an attacker forge gifts,
// points and scene switches if it connects unauthenticated, so refuse to start
// without one rather than hoping. The token must never be put in the URL: a
// query-string secret is written to the backend's access log on every
// reconnect, which is the leak this header avoids.
const ingestToken = process.env.TIKBOX_INGEST_TOKEN;
if (!ingestToken) {
  log.error(
    '[TikBox Ingest Daemon] FATAL: TIKBOX_INGEST_TOKEN is not set. The backend ' +
      'rejects unauthenticated ingest connections (fail closed), so this daemon ' +
      'cannot connect. Generate a token and set it in .env:\n' +
      '  python -c "import secrets;print(secrets.token_urlsafe(32))"\n' +
      'Use the same value for TIKBOX_INGEST_TOKEN in the backend and this daemon.'
  );
  process.exit(1);
}

const backendWsUrl =
  process.env.TIKBOX_BACKEND_INGEST_WS || 'ws://127.0.0.1:8980/ingest';

// The library bug: tiktok-live-connector@2.5.0's legacy shim reads `ranksList`
// (proto v2) off a v3 WebcastRoomUserSeqMessage, maps `undefined`, and throws
// out of the middle of its per-batch message loop -- so likes and chats in the
// same fetch batch are silently dropped, every few seconds on a live room. The
// crash guard only keeps the process alive; it cannot recover those events.
// vendor/ holds a patched copy of dist/legacy.js (guard on getTopViewerAttributes
// plus the v3 `ranks` fallback) and its provenance. We inject its
// WebcastPushConnection here, at the composition root, through the seam
// TikTokConnector already exposes (options.WebcastPushConnection). This covers
// every connector the reconciler starts, including the legacy single-handle
// fallback, and survives `npm ci` because the copy lives in the repo, not
// node_modules.
const { TikTokConnector } = require('./connector');
const { parseKeyPool, maskKey } = require('./key_pool');
const {
  WebcastPushConnection: PatchedWebcastPushConnection,
} = require('../vendor/tiktok-live-connector-legacy.mjs');

// The staged Euler keys: `EULER_API_KEYS=<k1>,<k2>` plus the original
// `EULER_API_KEY`, deduplicated, first one first. One key is one allowance, so
// the pool exists to let a stream rotate onto a key that still has capacity.
// Only masked ids reach the journal -- the value never does.
const eulerApiKeys = parseKeyPool(process.env);
if (eulerApiKeys.length) {
  log.info(
    `[TikBox Ingest Daemon] Euler key pool: ${eulerApiKeys.length} key(s) ` +
      `[${eulerApiKeys.map((key) => maskKey(key)).join(', ')}] in rotation order.`
  );
} else {
  log.warn(
    '[TikBox Ingest Daemon] No EULER_API_KEY or EULER_API_KEYS set; connecting ' +
      'keyless on the anonymous sign budget.'
  );
}

const reconciler = new StreamReconciler({
  backendWsUrl,
  // TIKBOX_CONFIG_URL wins when set (the backend may not be on the same origin
  // as the socket); otherwise it is derived from the socket URL.
  configUrl: process.env.TIKBOX_CONFIG_URL || undefined,
  ingestToken,
  eulerApiKeys,
  pollIntervalMs: Number(process.env.TIKBOX_CONFIG_POLL_MS) || 15000,
  createConnector: (options) =>
    new TikTokConnector({
      ...options,
      WebcastPushConnection: PatchedWebcastPushConnection,
    }),
});

// An absorbed throw says the library's message processing died, not that the
// socket did. Each connector starts a bounded silence watch and reconnects
// through its attempt budget only if events stop. Attribution is impossible
// from a process-level error, so every connected connector watches; the ones
// still receiving events clear the watch immediately.
crashGuard.onAbsorbed(() => reconciler.noteLibraryCrash());

reconciler.start();
log.info(
  `[TikBox Ingest Daemon] Reconciling every ${Math.round(reconciler.pollIntervalMs / 1000)}s ` +
    `from ${log.redactUrl(reconciler.configUrl)}`
);

module.exports = { reconciler };
