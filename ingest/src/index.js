require('dotenv').config();
const log = require('./redact');
const { TikTokConnector } = require('./connector');

const streamerHandle = process.env.TIKBOX_STREAMER_HANDLE || 'therealalexv';
log.info(`[TikBox Ingest Daemon] Starting for streamer: ${streamerHandle}`);

// The /ingest handshake is authenticated by a shared token passed as ?token=.
// This daemon lets an attacker forge gifts, points and scene switches if it
// connects unauthenticated, so refuse to start without one rather than hoping.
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

const backendBase =
  process.env.TIKBOX_BACKEND_INGEST_WS || 'ws://127.0.0.1:8980/ingest';
// Append the token as a query parameter; encode in case the token contains
// URL-significant characters.
const sep = backendBase.includes('?') ? '&' : '?';
const backendWsUrl = `${backendBase}${sep}token=${encodeURIComponent(ingestToken)}`;

const connector = new TikTokConnector({
  streamerHandle: streamerHandle,
  backendWsUrl: backendWsUrl,
  eulerApiKey: process.env.EULER_API_KEY || ''
});

connector.start();
