'use strict';

// -----------------------------------------------------------------------------
// Process-level resilience for throwing inside a dependency's message handler.
// -----------------------------------------------------------------------------
// tiktok-live-connector 2.5.0's legacy shim throws synchronously out of its own
// WebSocket message handler when a WebcastRoomUserSeqMessage has no `ranksList`
// (dist/legacy.js:140, `topViewers.map`). That throw reaches Node as an
// uncaughtException; Node's default is exit 1, systemd restarts the daemon, and
// every restart is a fresh signed TikTok connect. A few cycles trip Euler's
// 5/minute sign limit and the daemon is parked for 900s. The throw is the
// symptom; killing the process over it is the disease.
//
// So the process keeps running, but the connection that threw is not trusted:
// index.js forwards each absorbed error to the reconciler, and a connector that
// sees no events after the throw tears its connection down and reconnects
// through the normal attempt-budget path (connector.js).
//
// Accounting mirrors backend/app/ingest_guard.py's DroppedFrameGuard:
//   * signature = error name + first stack frame (a location), never a value;
//   * the first occurrence of a signature logs at warn, repeats at debug with
//     a count;
//   * the signature map is capped so a pathological loop cannot grow memory.
//
// A throw that does not originate in the library is a bug in this daemon, not
// in the dependency; it still exits so systemd reports it. The unit's
// StartLimit then stops a crash storm instead of hammering the signer.
// -----------------------------------------------------------------------------

const log = require('./redact');

//: 50 distinct signatures is far more than a schema drift produces and is tiny.
const MAX_SIGNATURES = 50;

const LIBRARY_PATH = /(^|[/\\])node_modules[/\\]tiktok-live-connector[/\\]/;

// The first stack line is usually "Error: <message>"; messages can embed a
// payload value, so the signature deliberately starts at the first `at` frame.
function firstStackFrame(error) {
  const stack = error && typeof error.stack === 'string' ? error.stack : '';
  for (const raw of stack.split('\n')) {
    const line = raw.trim();
    if (line.startsWith('at ')) return line.slice(3);
  }
  return '<no stack>';
}

function errorName(error) {
  if (error && typeof error === 'object' && typeof error.name === 'string' && error.name) {
    return error.name;
  }
  return 'Error';
}

function signatureOf(error) {
  return { name: errorName(error), frame: firstStackFrame(error) };
}

// "Originating inside the library" is decided by the throw site, not by any
// frame: if our own src/ listener threw while the library called it, the first
// frame is ours and the process should fail loudly.
function isLibraryOrigin(error) {
  return LIBRARY_PATH.test(firstStackFrame(error));
}

class CrashGuard {
  constructor(options = {}) {
    this.logger = options.logger || log;
    this.maxSignatures = options.maxSignatures || MAX_SIGNATURES;
    this.exit = options.exit || ((code) => process.exit(code));
    this.isAbsorbable = options.isAbsorbable || isLibraryOrigin;
    this.signatures = new Map(); // signature -> count, insertion order = age
    this.absorbed = 0;
    this.fatal = 0;
    this._listeners = new Set();
    this._installedOn = null;
    this._onUncaught = (error) => this.handleUncaught(error);
    this._onRejection = (reason) => this.handleRejection(reason);
  }

  // target is injectable so tests never install on the real process.
  install(target = process) {
    if (this._installedOn) return this;
    this._installedOn = target;
    target.on('uncaughtException', this._onUncaught);
    target.on('unhandledRejection', this._onRejection);
    return this;
  }

  uninstall() {
    const target = this._installedOn;
    if (!target) return;
    target.removeListener('uncaughtException', this._onUncaught);
    target.removeListener('unhandledRejection', this._onRejection);
    this._installedOn = null;
  }

  // The connector layer subscribes here to start its silence watch.
  onAbsorbed(listener) {
    this._listeners.add(listener);
    return () => this._listeners.delete(listener);
  }

  handleUncaught(error) {
    return this._handle(error, 'uncaughtException');
  }

  handleRejection(reason) {
    return this._handle(reason, 'unhandledRejection');
  }

  _handle(error, source) {
    const signature = signatureOf(error);
    const key = `${signature.name} @ ${signature.frame}`;

    if (!this.isAbsorbable(error)) {
      this.fatal += 1;
      this.logger.error(
        `[CrashGuard] Fatal ${source} outside tiktok-live-connector: ` +
          `name=${signature.name} at ${signature.frame}; exiting for systemd.`
      );
      this.exit(1);
      return 'fatal';
    }

    this.absorbed += 1;
    const count = this._record(key);
    const line =
      `[CrashGuard] Absorbed ${source} from tiktok-live-connector: ` +
      `name=${signature.name} at ${signature.frame} count=${count} total=${this.absorbed}`;
    if (count === 1) this.logger.warn(line);
    else this.logger.debug(line);

    for (const listener of [...this._listeners]) {
      try {
        listener(error, signature);
      } catch (listenerError) {
        // A connector's silence watch must not turn an absorbed throw into a
        // real crash; log only the listener's name for the same reason.
        this.logger.warn(
          `[CrashGuard] Absorbed-error listener failed: name=${errorName(listenerError)}`
        );
      }
    }
    return 'absorbed';
  }

  // Bumps the count and returns the new value. FIFO eviction keeps a loop of
  // unique frames bounded; `total`/`absorbed` still count every occurrence.
  _record(key) {
    const previous = this.signatures.get(key) || 0;
    const count = previous + 1;
    if (previous === 0 && this.signatures.size >= this.maxSignatures) {
      this.signatures.delete(this.signatures.keys().next().value);
    }
    this.signatures.set(key, count);
    return count;
  }

  stats() {
    return {
      absorbed: this.absorbed,
      fatal: this.fatal,
      signatures: [...this.signatures.entries()],
    };
  }
}

const crashGuard = new CrashGuard();

module.exports = {
  CrashGuard,
  crashGuard,
  signatureOf,
  firstStackFrame,
  isLibraryOrigin,
  MAX_SIGNATURES,
};
