"""Authentication and the trust boundary for the TikBox backend.

Two credentials exist, on purpose:

* ``TIKBOX_ADMIN_TOKEN``  -- operator/Stream Deck credential for the mutating
  HTTP API. Delivered as ``Authorization: Bearer <token>``.
* ``TIKBOX_INGEST_TOKEN`` -- the Node ingest daemon's handshake token. Delivered
  as ``Authorization: Bearer <token>`` on the ``/ingest`` WebSocket upgrade.
  The ``ws`` Node client can set handshake headers, so there is no need for a
  query-string carrier -- and such a carrier is exactly what put the token in
  uvicorn's access log on every reconnect. The query-string path is removed,
  not deprecated; a valid token in ``?token=`` is refused with WS_1008 before
  ``accept()``.

Both checks compare with :func:`hmac.compare_digest` and **fail closed**: if the
expected token is not configured, every protected route is refused. There is no
"unset means open" path anywhere in this module.

NETWORK BOUNDARY -- READ BEFORE "FIXING" A BROWSER-SOURCE ROUTE
---------------------------------------------------------------
OBS loads the ``/overlays/*`` pages and the TTS audio stream in a CEF browser
source, which has no way to attach an ``Authorization`` header. Those routes are
therefore left unauthenticated *by design* and the real boundary sits at the
network layer: uvicorn binds ``127.0.0.1`` only (see ``package.json``), and a
reverse proxy terminates auth in front of the backend. Do not "fix" a
browser-source route by requiring a header -- it will simply break the overlay.
"""

import hmac
import logging

from fastapi import Header, HTTPException

from . import config

logger = logging.getLogger("tikbox.auth")


def _constant_time_equals(provided: str, expected: str) -> bool:
    """Constant-time string comparison; no early exit, no length oracle leak
    beyond what ``compare_digest`` inherently exposes."""
    return hmac.compare_digest(provided or "", expected or "")


def bearer_token(authorization: str | None) -> str:
    """Extract the token from an ``Authorization: Bearer <token>`` value.

    Returns ``""`` when the header is absent or not a Bearer credential, so a
    caller that treats "empty" as "missing" fails closed.
    """
    raw = (authorization or "").strip()
    return raw[7:].strip() if raw[:7].lower() == "bearer " else ""


async def require_admin(authorization: str = Header("")) -> None:
    """HTTP dependency: require a valid ``Authorization: Bearer <admin token>``.

    Fails closed. Rejections are logged as "missing token" / "bad token" only --
    the token and the raw header value are never logged.
    """
    expected = config.TIKBOX_ADMIN_TOKEN
    if not expected:
        # Fail closed: no configured admin token means no authenticated access.
        logger.warning("Admin auth rejected: admin token not configured (fail closed)")
        raise HTTPException(status_code=401, detail="Authentication required")

    token = bearer_token(authorization)

    if not token:
        logger.warning("Admin auth rejected: missing token")
        raise HTTPException(status_code=401, detail="Authentication required")

    if not _constant_time_equals(token, expected):
        logger.warning("Admin auth rejected: bad token")
        raise HTTPException(status_code=401, detail="Authentication required")


def verify_ingest_token(provided: str) -> bool:
    """Return True iff ``provided`` matches the configured ingest token.

    Fails closed when the token is unset. Used directly in the ``/ingest``
    WebSocket handler so the rejection happens *before* ``websocket.accept()``.
    """
    expected = config.TIKBOX_INGEST_TOKEN
    if not expected:
        logger.warning("Ingest auth rejected: ingest token not configured (fail closed)")
        return False
    if not provided:
        logger.warning("Ingest auth rejected: missing token")
        return False
    if not _constant_time_equals(provided, expected):
        logger.warning("Ingest auth rejected: bad token")
        return False
    return True
