#!/usr/bin/env python3
"""One-shot Euler live-analytics authorization (authorization code + QR scan).

Run on the host that will hold the grant:

    .venv/bin/python -m scripts.euler_authorize --port 8983

What it does, in order:

1. mints a single-use ``state`` and prints the authorize URL (plus an ASCII QR
   code when a ``qrcode`` library happens to be installed -- it is optional);
2. starts a tiny loopback HTTP server on the chosen port to receive the one
   redirect;
3. checks ``state``, exchanges the code, persists the grant to
   ``<STREAM_KEYS_DIR>/oauth/euler-live-analytics.json`` (0600), and prints one
   line: ``saved; expires in <n>s; account: <display name>``.

The access token lives one hour, the refresh token 30 days and cannot be
renewed: when it dies the operator runs this again. Nothing here prints a token.

The redirect URI must be registered on the Euler client. Euler's authorize
endpoint is https://www.eulerstream.com and it only redirects to registered
values, so if the port differs from the registration, open with
``--redirect-uri`` pointing at the registered URL and let the server listen on
the matching port.
"""

from __future__ import annotations

import argparse
import asyncio
import http.server
import os
import sys
import threading
import time
from urllib.parse import parse_qs, urlparse

# Make ``app`` importable when this file is run directly from ``backend/``.
_BACKEND_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _BACKEND_DIR not in sys.path:
    sys.path.insert(0, _BACKEND_DIR)

from app import euler_oauth  # noqa: E402

CALLBACK_PATH = "/callback"
RESULT_HTML = (
    b"<!doctype html><meta charset=utf-8><title>Euler authorization</title>"
    b"<p>The grant was received. You can close this window and return to the terminal."
)


class _CallbackHandler(http.server.BaseHTTPRequestHandler):
    """Accept exactly one redirect, then let the main thread finish."""

    server_version = "TikBoxEulerAuthorize/1"

    def do_GET(self) -> None:  # noqa: N802 - BaseHTTPRequestHandler API
        parsed = urlparse(self.path)
        if parsed.path != CALLBACK_PATH:
            self.send_response(404)
            self.end_headers()
            return
        params = parse_qs(parsed.query)
        self.server.callback_params = {k: v[0] for k, v in params.items()}  # type: ignore[attr-defined]
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(RESULT_HTML)))
        self.end_headers()
        self.wfile.write(RESULT_HTML)
        self.server.received.set()  # type: ignore[attr-defined]

    def log_message(self, *args) -> None:  # silence the default stderr spam
        return


def _print_qr_if_available(url: str) -> None:
    """ASCII QR only when a library is already installed; never a dependency."""
    try:
        import qrcode  # type: ignore
    except Exception:
        return
    try:
        qr = qrcode.QRCode(border=1)
        qr.add_data(url)
        qr.make(fit=True)
        qr.print_ascii(invert=True)
    except Exception:
        return


def _serve_once(port: int, timeout_seconds: float) -> dict:
    server = http.server.ThreadingHTTPServer(("127.0.0.1", port), _CallbackHandler)
    server.received = threading.Event()  # type: ignore[attr-defined]
    server.callback_params = {}  # type: ignore[attr-defined]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        if not server.received.wait(timeout_seconds):  # type: ignore[attr-defined]
            raise TimeoutError(
                f"no redirect arrived on http://127.0.0.1:{port}{CALLBACK_PATH} "
                f"within {int(timeout_seconds)}s"
            )
        return dict(server.callback_params)  # type: ignore[attr-defined]
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--port", type=int, default=8983, help="loopback port for the redirect")
    parser.add_argument(
        "--redirect-uri",
        default=None,
        help="exact redirect_uri registered on the Euler client "
        "(default: http://127.0.0.1:<port>/callback)",
    )
    parser.add_argument(
        "--timeout", type=float, default=300.0, help="seconds to wait for the QR scan"
    )
    args = parser.parse_args(argv)

    if not euler_oauth.CLIENT_ID:
        print("EULER_OAUTH_CLIENT_ID is not set; cannot authorize", file=sys.stderr)
        return 2

    redirect_uri = args.redirect_uri or f"http://127.0.0.1:{args.port}{CALLBACK_PATH}"
    state = euler_oauth.issue_state()
    url = euler_oauth.authorize_url(state, redirect_uri)

    print(f"Open this URL (or scan the QR code) with the TikTok app:\n{url}\n")
    _print_qr_if_available(url)
    print(f"Waiting for the redirect on {redirect_uri} ...", flush=True)

    try:
        params = _serve_once(args.port, args.timeout)
    except TimeoutError as exc:
        print(str(exc), file=sys.stderr)
        return 1

    if params.get("error"):
        detail = params.get("error_description") or params.get("error")
        print(f"Euler refused the authorization: {detail}", file=sys.stderr)
        return 1
    if not euler_oauth.consume_state(params.get("state", "")):
        print("state mismatch: the redirect did not come from the URL this run printed", file=sys.stderr)
        return 1
    code = params.get("code")
    if not code:
        print("redirect carried no code", file=sys.stderr)
        return 1

    try:
        grant = asyncio.run(euler_oauth.exchange(code, redirect_uri))
    except euler_oauth.EulerOAuthError as exc:
        print(f"exchange failed: {exc}", file=sys.stderr)
        return 1

    remaining = max(0, int(round(float(grant.get("expires_at") or 0) - time.time())))
    account = grant.get("account") or "unknown"
    print(f"saved; expires in {remaining}s; account: {account}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
