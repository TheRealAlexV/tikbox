"""Streamer session: a narrow third authority, separate from the owner cookie.

A TikTok account that has proven it owns a stream (via Login Kit) receives a
``tikbox_streamer`` cookie. That cookie proves *who* the person is; it never
encodes *which* stream they own. ``require_streamer`` resolves the stream from
the ``stream_owners`` table on every request, so revoking a grant is a DELETE
and takes effect on the next request with no cache to invalidate.

Design notes that are easy to erase by accident:

* The secret is ``TIKBOX_STREAMER_SESSION_SECRET`` only. If it is unset the
  surface answers 503; it never falls back to ``TIKBOX_SESSION_SECRET``.
* The MAC input is domain-separated (``b"streamer\\x00v1\\x00"``). Without it a
  value signed for one cookie family could be replayed as another, and the
  prefix is recomputed on verify exactly as it was on mint.
* No CSRF cookie exists: the streamer surface exposes no mutating route, so
  there is nothing for a CSRF token to protect. A mutating streamer route added
  later needs its own double-submit check -- add it there, not a half-finished
  one here.
"""

from __future__ import annotations

import hashlib
import hmac
import logging
import time
from contextlib import closing
from dataclasses import dataclass

from fastapi import HTTPException, Request, Response

from . import config
from .db import get_connection

logger = logging.getLogger("tikbox.streamer.auth")

COOKIE_NAME = "tikbox_streamer"
SESSION_TTL_SECONDS = 12 * 60 * 60

#: Bumped when the payload shape or prefix changes. The NUL separator makes an
#: accidental match with a differently-built message impossible.
_DOMAIN = b"streamer\x00v1\x00"


@dataclass(frozen=True)
class StreamPrincipal:
    """The identity behind a valid streamer cookie plus its current grant."""

    open_id: str
    stream_id: str


def warn_if_streamer_secret_missing() -> None:
    """Startup warning: the streamer surface will refuse until this is set."""
    if not config.TIKBOX_STREAMER_SESSION_SECRET:
        logger.warning(
            "STREAMER AUTH NOT CONFIGURED: TIKBOX_STREAMER_SESSION_SECRET unset. "
            "/stream routes will answer 503 until it is set. Generate one with: "
            "openssl rand -hex 32 (do NOT reuse TIKBOX_SESSION_SECRET)"
        )


# Called at import so the warning appears at startup whenever anything imports
# this module, without requiring unrelated startup wiring to remember it.
warn_if_streamer_secret_missing()


def _secret() -> bytes | None:
    value = config.TIKBOX_STREAMER_SESSION_SECRET
    return value.encode("utf-8") if value else None


def _mac(secret: bytes, open_id: str, exp: int) -> str:
    message = _DOMAIN + open_id.encode("utf-8") + b"|" + str(exp).encode("ascii")
    return hmac.new(secret, message, hashlib.sha256).hexdigest()


def mint_streamer_session(open_id: str, *, now: float | None = None) -> str:
    """Return a signed cookie value: ``<open_id>|<exp>|<mac>``."""
    secret = _secret()
    if secret is None:
        # Configuration, not a bug in the caller: the route turns this into 503.
        raise HTTPException(status_code=503, detail="Streamer auth is not configured")
    exp = int((now if now is not None else time.time()) + SESSION_TTL_SECONDS)
    return f"{open_id}|{exp}|{_mac(secret, open_id, exp)}"


def verify_streamer_session(value: str | None, *, now: float | None = None) -> str | None:
    """Return the open_id for a valid, unexpired cookie, else ``None``."""
    secret = _secret()
    if secret is None or not value:
        return None
    parts = value.rsplit("|", 2)
    if len(parts) != 3:
        return None
    open_id, exp_text, provided_mac = parts
    if not open_id:
        return None
    try:
        exp = int(exp_text)
    except ValueError:
        return None
    expected = _mac(secret, open_id, exp)
    if not hmac.compare_digest(provided_mac, expected):
        return None
    if exp <= (now if now is not None else time.time()):
        return None
    return open_id


def set_streamer_cookie(response: Response, value: str) -> None:
    """Attach the session cookie. Secure+HttpOnly+SameSite=Lax, path-wide."""
    response.set_cookie(
        COOKIE_NAME,
        value,
        max_age=SESSION_TTL_SECONDS,
        httponly=True,
        secure=True,
        samesite="lax",
        path="/",
    )


def clear_streamer_cookie(response: Response) -> None:
    response.delete_cookie(
        COOKIE_NAME, path="/", httponly=True, secure=True, samesite="lax"
    )


def _granted_stream_id(open_id: str) -> str | None:
    with closing(get_connection()) as conn:
        row = conn.execute(
            "SELECT stream_id FROM stream_owners WHERE open_id = ?", (open_id,)
        ).fetchone()
    return row["stream_id"] if row is not None else None


async def require_streamer(request: Request) -> StreamPrincipal:
    """FastAPI dependency for streamer routes.

    The cookie is authenticated first, then the *current* grant is read from the
    database. A cookie minted moments before the grant was revoked is refused,
    which is the entire point of keeping ownership out of the cookie.
    """
    if not config.TIKBOX_STREAMER_SESSION_SECRET:
        logger.warning("Streamer auth refused: TIKBOX_STREAMER_SESSION_SECRET unset")
        raise HTTPException(status_code=503, detail="Streamer auth is not configured")
    open_id = verify_streamer_session(request.cookies.get(COOKIE_NAME))
    if open_id is None:
        logger.warning("Streamer auth rejected: missing or invalid session cookie")
        raise HTTPException(status_code=403, detail="Forbidden")
    stream_id = _granted_stream_id(open_id)
    if stream_id is None:
        logger.warning("Streamer auth rejected: no stream grant for %s", open_id)
        raise HTTPException(status_code=403, detail="Forbidden")
    return StreamPrincipal(open_id=open_id, stream_id=stream_id)
