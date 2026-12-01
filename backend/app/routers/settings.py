"""Owner session bootstrap and the operator settings page at ``GET /settings``.

The edge proxy authenticates a browser against a single Google account and
forwards the result as ``X-Auth-Request-Email``. This route is the application
side of that handoff: if the header names the configured owner it mints the
``tikbox_session`` cookie plus a readable ``tikbox_csrf`` token, and renders the
settings page. A request that already holds a valid session cookie renders the
page too, so a reload works where the proxy is not in front of the browser. If
neither credential is present or valid it refuses with a flat 403 and mints
nothing.

Every mutation the page offers goes through ``/api/streams``, which requires
``require_operator`` and therefore the session cookie plus a matching
``X-CSRF-Token``. This module renders and reads; it does not write stream state.

``GET /settings/data`` is the polling companion to the page: the same status
payload as JSON, for the cookie-authenticated browser. The browser cannot call
``/api/ingest/status`` itself because that route is bearer-only.
"""

from __future__ import annotations

import logging
import re
import secrets
import time
from datetime import datetime, timezone

from fastapi import APIRouter, Depends, Header, HTTPException, Request
from fastapi.responses import HTMLResponse

from .. import auth, config
from ..auth import require_operator
from .settings_page import render_page, status_payload, stream_rows

logger = logging.getLogger("tikbox.settings")

router = APIRouter(tags=["settings"])


def _owner_email() -> str:
    return (config.TIKBOX_OWNER_EMAIL or "").strip()


def _stamp(epoch: int) -> tuple[str, str]:
    moment = datetime.fromtimestamp(epoch, tz=timezone.utc)
    return moment.strftime("%Y-%m-%dT%H:%M:%SZ"), moment.strftime("%Y-%m-%d %H:%M:%S UTC")

# ``secrets.token_urlsafe(32)`` is always 43 urlsafe characters. The CSRF token
# is unsigned, so shape is the only validity test available; it also rejects a
# token planted by a sibling origin, which is the one way double-submit can be
# defeated. A page load must NOT mint a new one when a live token is present:
# two tabs then disagree and the first tab's save 403s for no visible reason.
_CSRF_TOKEN = re.compile(r"[A-Za-z0-9_-]{43}")

def _reusable_csrf(request: Request) -> str:
    token = request.cookies.get(auth.CSRF_COOKIE, "")
    if _CSRF_TOKEN.fullmatch(token):
        return token
    return secrets.token_urlsafe(32)


def _set_cookies(response: HTMLResponse, value: str, csrf: str) -> None:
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


@router.get("/settings", response_class=HTMLResponse)
async def settings(
    request: Request,
    x_auth_request_email: str = Header("", alias="X-Auth-Request-Email"),
):
    """Mint the owner session from the edge header, then render the page."""
    owner = _owner_email()
    secret = config.TIKBOX_SESSION_SECRET

    if not owner or not secret:
        # Fail closed: either value unset disables the cookie feature entirely.
        logger.warning(
            "Settings session rejected: owner email or session secret not configured"
        )
        raise HTTPException(status_code=403, detail="Forbidden")

    presented = (x_auth_request_email or "").strip()
    if presented:
        if presented.lower() != owner.lower():
            logger.warning("Settings session rejected: authenticated email is not the owner")
            raise HTTPException(status_code=403, detail="Forbidden")
    elif not auth.verify_session(
        request.cookies.get(auth.SESSION_COOKIE), secret, owner
    ):
        logger.warning("Settings page rejected: no edge header and no valid session")
        raise HTTPException(status_code=403, detail="Forbidden")

    value, expiry = auth.mint_session(secret, owner)
    csrf = _reusable_csrf(request)
    expiry_iso, expiry_human = _stamp(expiry)
    page = render_page(
        request,
        {"email": owner, "expiry": expiry, "expiry_iso": expiry_iso, "expiry_human": expiry_human},
    )

    response = HTMLResponse(page)
    response.headers["Cache-Control"] = "no-store"
    response.headers["X-Frame-Options"] = "DENY"
    _set_cookies(response, value, csrf)
    return response


@router.get("/settings/data", dependencies=[Depends(require_operator)])
async def settings_data():
    """Live stream status for the page's poll, in the shape it renders.

    Cookie-authenticated like the page. No CSRF token: this is a safe method and
    changes nothing.
    """
    rows, error = stream_rows()
    if error:
        raise HTTPException(
            status_code=503, detail=f"Stream data could not be read: {error}"
        )
    return status_payload(rows, time.time())
