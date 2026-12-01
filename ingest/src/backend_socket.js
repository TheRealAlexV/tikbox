'use strict';

// The one backend socket the whole daemon shares.
//
// Phase 1's connector owned a socket per process, which was fine when there was
// one stream. With N streams it would open N sockets to /ingest, so each event
// frame's provenance would depend on which socket it arrived on and a reconnect
// storm in one room would multiply into N. This class is the single transport:
// the reconciler creates it, every connector sends through it.

const WebSocket = require('ws');
const log = require('./redact');

class BackendSocket {
  constructor(options = {}) {
    this.url = options.url || process.env.TIKBOX_BACKEND_INGEST_WS || 'ws://127.0.0.1:8980/ingest';
    this.token = options.token || process.env.TIKBOX_INGEST_TOKEN || '';
    this.retryMs = options.retryMs || 3000;
    this.ws = null;
    this.isOpen = false;
    this._retryTimer = null;
    this._stopped = false;
  }

  start() {
    this._connect();
  }

  _connect() {
    if (this._stopped) return;
    log.info(`[Ingest] Connecting to TikBox backend at ${log.redactUrl(this.url)}...`);
    // The token is a handshake header, never a query parameter: a URL secret is
    // written to the backend's access log on every reconnect.
    const options = this.token ? { headers: { Authorization: `Bearer ${this.token}` } } : {};
    this.ws = new WebSocket(this.url, options);

    this.ws.on('open', () => {
      this.isOpen = true;
      log.info('[Ingest] Connected to TikBox backend ingest WebSocket.');
    });

    this.ws.on('close', () => {
      this.isOpen = false;
      if (this._stopped) return;
      log.info(`[Ingest] Disconnected from TikBox backend. Retrying in ${Math.round(this.retryMs / 1000)}s...`);
      this._retryTimer = setTimeout(() => this._connect(), this.retryMs);
    });

    this.ws.on('error', (err) => {
      // The 'close' handler owns the retry; an error alone must not start a
      // second reconnect chain.
      log.error('[Ingest] WebSocket error:', err.message);
    });
  }

  /**
   * Send one JSON frame. Returns false when the socket is down: events are
   * dropped rather than queued, which is the behaviour the single-stream daemon
   * already had (the backend is the same host, and a queue would replay stale
   * gifts after a restart).
   */
  send(frame) {
    if (!this.ws || !this.isOpen || this.ws.readyState !== WebSocket.OPEN) return false;
    try {
      this.ws.send(JSON.stringify(frame));
      return true;
    } catch (err) {
      log.error('[Ingest] Error sending frame to backend:', err.message);
      return false;
    }
  }

  stop() {
    this._stopped = true;
    if (this._retryTimer) clearTimeout(this._retryTimer);
    this._retryTimer = null;
    if (this.ws) {
      try {
        this.ws.close();
      } catch (err) {
        // Already closed.
      }
    }
    this.ws = null;
    this.isOpen = false;
  }
}

module.exports = { BackendSocket };
