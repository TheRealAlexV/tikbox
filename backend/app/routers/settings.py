"""Owner session bootstrap at ``GET /settings``.

The edge proxy authenticates a browser against a single Google account and
forwards the result as ``X-Auth-Request-Email``. This route is the application
side of that handoff: if the header names the configured owner, it mints the
``tikbox_session`` cookie plus a readable ``tikbox_csrf`` token for the later
settings UI. If anything is missing or wrong it refuses with a flat 403 and
mints nothing.

The page is deliberately minimal: it proves the session works, who you are and
when it expires. A later phase replaces it with the real settings UI.
"""

from __future__ import annotations

import html
import logging
import secrets
from datetime import datetime, timezone

from fastapi import APIRouter, Header, HTTPException
from fastapi.responses import HTMLResponse

from .. import auth, config

logger = logging.getLogger("tikbox.settings")

router = APIRouter(tags=["settings"])


def _owner_email() -> str:
    return (config.TIKBOX_OWNER_EMAIL or "").strip()


def _page(email: str, expiry: int) -> str:
    """Plain, honest status page -- no styling, no secrets, no tokens."""
    expires_utc = datetime.fromtimestamp(expiry, tz=timezone.utc).strftime(
        "%Y-%m-%d %H:%M:%S UTC"
    )
    return (
        "<!doctype html>\n"
        "<html lang=\"en\">\n"
        "<head><meta charset=\"utf-8\"><title>TikBox settings</title></head>\n"
        "<body>\n"
        "<h1>TikBox settings</h1>\n"
        f"<p>Signed in as <strong>{html.escape(email)}</strong>.</p>\n"
        f"<p>Session expires: <strong>{expires_utc}</strong>.</p>\n"
        "<p>Owner email configured: <strong>yes</strong>.</p>\n"
        "<p>Session secret configured: <strong>yes</strong>.</p>\n"
        "<p>This page only proves the session cookie works. The settings UI is "
        "added in a later phase.</p>\n"
        "</body>\n"
        "</html>\n"
    )


@router.get("/settings", response_class=HTMLResponse)
async def settings(
    x_auth_request_email: str = Header("", alias="X-Auth-Request-Email"),
):
    """Mint the owner session, or refuse with 403 and mint nothing."""
    email = (x_auth_request_email or "").strip()
    owner = _owner_email()
    secret = config.TIKBOX_SESSION_SECRET

    if not owner or not secret:
        # Fail closed: either value unset disables the cookie feature entirely.
        logger.warning(
            "Settings session rejected: owner email or session secret not configured"
        )
        raise HTTPException(status_code=403, detail="Forbidden")

    if not email or email.lower() != owner.lower():
        logger.warning("Settings session rejected: authenticated email is not the owner")
        raise HTTPException(status_code=403, detail="Forbidden")

    value, expiry = auth.mint_session(secret, owner)
    csrf = secrets.token_urlsafe(32)

    response = HTMLResponse(_page(owner, expiry))
    response.headers["Cache-Control"] = "no-store"
    response.set_cookie(
        auth.SESSION_COOKIE,
        value,
        max_age=auth.SESSION_LIFETIME_SECONDS,
        httponly=True,
        secure=True,
        samesite="lax",
        path="/",
    )
    # Readable by the same-origin settings UI so it can echo it in
    # X-CSRF-Token. It grants nothing on its own; the session cookie is the
    # credential and this token is only the double-submit half.
    response.set_cookie(
        auth.CSRF_COOKIE,
        csrf,
        max_age=auth.SESSION_LIFETIME_SECONDS,
        httponly=False,
        secure=True,
        samesite="lax",
        path="/",
    )
    return response
