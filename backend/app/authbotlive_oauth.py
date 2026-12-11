"""AuthBotLive broker client for the streamer surface.

TikBox does not talk to TikTok. AuthBotLive is the only app with TikTok
authorization (TikTok requests may not come from any other domain), so the
login is brokered:

1. ``GET {TIKBOX_AUTHBOTLIVE_URL}/oauth/authorize?client_id=tikbox&redirect_uri=...&state=...``
   AuthBotLive owns the TikTok redirect; the user never sees a TikTok consent
   screen issued for TikBox.
2. AuthBotLive returns to ``TIKBOX_STREAMER_REDIRECT_URI`` with a one-time
   ``code`` and the same ``state``.
3. TikBox exchanges the code server-side:
   ``POST {TIKBOX_AUTHBOTLIVE_URL}/api/oauth/exchange`` with the service key.
   The response carries the identity and nothing TikBox could act as the user
   with, so there is no access/refresh token to persist.

Every failure -- wrong key (401), unknown client (403), replayed code (400),
5xx, network error, malformed body -- returns ``None``. The caller mints
nothing and renders "could not sign you in". There is no unauthenticated
fallback here, because a fallback is a login for anyone who can reach it.

``state`` is kept server-side, single use, TTL 10 minutes and HARD-CAPPED: the
authorize route is unauthenticated, so an attacker looping it must not be able
to grow the dictionary without bound.
"""

from __future__ import annotations

import logging
import secrets
import time
from urllib.parse import urlencode

import httpx

from . import config

logger = logging.getLogger("tikbox.streamer.authbotlive")

CLIENT_ID = "tikbox"
SCOPE_FIELDS = ("open_id", "union_id", "display_name", "avatar_url")

# --- state store --------------------------------------------------------------
STATE_TTL_SECONDS = 10 * 60
STATE_MAX_ENTRIES = 1000

#: Where a login lands when the caller asked for nothing.
DEFAULT_NEXT = "/stream"

#: state -> (expiry, landing path). The landing path rides inside the state
#: rather than in the URL because the broker echoes ``state`` back verbatim and
#: nothing else, and it must not be attacker-editable on the way back.
_states: dict[str, tuple[float, str]] = {}


def _purge_states(now: float) -> None:
    expired = [key for key, (exp, _) in _states.items() if exp < now]
    for key in expired:
        _states.pop(key, None)


def issue_state(now: float | None = None, next_path: str = DEFAULT_NEXT) -> str:
    """Mint a single-use state value and remember it server-side."""
    now = now if now is not None else time.time()
    _purge_states(now)
    while len(_states) >= STATE_MAX_ENTRIES:
        _states.pop(next(iter(_states)))
    value = secrets.token_urlsafe(32)
    _states[value] = (now + STATE_TTL_SECONDS, next_path)
    return value


def consume_state_target(value: str | None, now: float | None = None) -> str | None:
    """Validate, burn and return the state's landing path; ``None`` if unusable."""
    if not value:
        return None
    now = now if now is not None else time.time()
    entry = _states.pop(value, None)
    if entry is None:
        return None
    exp, next_path = entry
    if exp < now:
        return None
    return next_path


def consume_state(value: str | None, now: float | None = None) -> bool:
    """Validate and burn a state value. Replay answers False."""
    return consume_state_target(value, now=now) is not None


def state_store_size() -> int:
    return len(_states)


def reset_state_store() -> None:
    """Test hook: drop every pending state."""
    _states.clear()


# --- configuration gate --------------------------------------------------------


def is_configured() -> bool:
    return bool(config.TIKBOX_AUTHBOTLIVE_SERVICE_KEY)


def require_configured() -> None:
    """Call before starting a login; unconfigured means 503, never a redirect."""
    if not is_configured():
        logger.warning(
            "AuthBotLive login refused: TIKBOX_AUTHBOTLIVE_SERVICE_KEY unset"
        )
        # Imported lazily so this module stays importable without FastAPI.
        from fastapi import HTTPException

        raise HTTPException(status_code=503, detail="Streamer login is not configured")


# --- protocol ------------------------------------------------------------------


def build_authorize_url(state: str) -> str:
    """Absolute URL the browser is sent to; AuthBotLive handles TikTok."""
    params = {
        "client_id": CLIENT_ID,
        "redirect_uri": config.TIKBOX_STREAMER_REDIRECT_URI,
        "state": state,
    }
    return f"{config.TIKBOX_AUTHBOTLIVE_URL}/oauth/authorize?{urlencode(params)}"


async def exchange_code(code: str) -> dict | None:
    """Redeem a one-time code for the identity, or ``None`` on any failure."""
    key = config.TIKBOX_AUTHBOTLIVE_SERVICE_KEY
    if not key or not code:
        return None
    url = config.TIKBOX_AUTHBOTLIVE_URL + "/api/oauth/exchange"
    try:
        async with httpx.AsyncClient(timeout=10) as client:
            resp = await client.post(
                url,
                json={"code": code, "client_id": CLIENT_ID},
                headers={"Authorization": f"Bearer {key}"},
            )
    except httpx.HTTPError as exc:
        logger.warning("authbotlive exchange network error: %s", exc)
        return None
    if resp.status_code != 200:
        # 400 replay / 401 bad key / 403 unknown client / 5xx: all failed logins.
        logger.warning("authbotlive exchange refused: HTTP %s", resp.status_code)
        return None
    try:
        body = resp.json()
    except ValueError:
        logger.warning("authbotlive exchange returned non-JSON")
        return None
    if not isinstance(body, dict) or not body.get("open_id"):
        logger.warning("authbotlive exchange returned no open_id")
        return None
    return body


async def complete_login(code: str) -> dict | None:
    """Exchange ``code``; return ``{"open_id", "display_name", "avatar_url"}``.

    ``None`` means the login failed and no cookie may be minted. Only fields the
    broker actually sends are copied, and ``open_id`` is guaranteed by
    :func:`exchange_code`.
    """
    identity = await exchange_code(code)
    if identity is None:
        return None
    return {
        "open_id": identity["open_id"],
        "display_name": identity.get("display_name") or "",
        "avatar_url": identity.get("avatar_url") or "",
    }
