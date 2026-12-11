"""Euler live-analytics routes: status, authorize-start, analytics.

All three are operator-only. The grant belongs to the operator's TikTok account,
and even ``/status`` names that account and says whether a re-scan is due, which
is not a fact to publish on an unauthenticated port.

What no route ever returns: the access token, the refresh token, or any part of
either. ``/status`` carries ``expires_at`` (epoch seconds), ``account`` (the
display name Euler reported at authorization) and ``needs_reauth`` -- enough for
the settings page to render a countdown and a "scan again" button.

This router is registered in ``main.py``; see the two-line note in the task
report. Nothing here imports ``main``.
"""

from __future__ import annotations

import logging
from contextlib import closing

from fastapi import APIRouter, Depends, HTTPException
from fastapi.responses import JSONResponse

from .. import config, euler_analytics, euler_oauth
from ..db import get_connection
from .streams import require_operator_401

logger = logging.getLogger("tikbox.euler.routes")

router = APIRouter(
    prefix="/api/euler",
    tags=["euler"],
    dependencies=[Depends(require_operator_401)],
)


def _room_id(row) -> str | None:
    """The numeric TikTok live room id for this stream row, or None.

    Euler's details endpoint is ``/webcast/anchors/me/rooms/{room_id}/details``
    and ``room_id`` is numeric, so ``streamer_handle`` (``@name``) is not an
    acceptable substitute: it is a different identifier and Euler answers 404
    for it. There is no fallback that guesses -- a stream with no recorded id
    gets an explicit 409, which tells the operator exactly what to do.

    Order: the id the connector reported (``streams.last_room_id``) wins; then
    any numeric room column a later migration might add; otherwise None.
    """
    keys = row.keys()
    if "last_room_id" in keys and row["last_room_id"]:
        return str(row["last_room_id"])
    for candidate in ("room_id", "tiktok_room_id"):
        if candidate in keys and row[candidate]:
            return str(row[candidate])
    return None


@router.get("/status")
async def euler_status() -> dict:
    """Grant state, without a token."""
    return euler_oauth.status()


@router.post("/authorize-start")
async def authorize_start() -> dict:
    """Mint a state and hand the operator the URL to open.

    The state is single-use, remembered server-side for 10 minutes, and CSRF is
    enforced by :func:`require_operator` on this non-safe method. The callback
    that consumes it is not part of this router yet; the CLI covers the
    single-operator case end to end.
    """
    if not euler_oauth.CLIENT_ID:
        raise HTTPException(status_code=409, detail={"error": "not_configured"})
    state = euler_oauth.issue_state()
    url = euler_oauth.authorize_url(state, config.EULER_OAUTH_REDIRECT_URI)
    return {"authorize_url": url, "state": state}


@router.get("/analytics")
async def analytics(stream: str = "default") -> JSONResponse:
    """Normalised analytics for one stream's room."""
    if not euler_oauth.CLIENT_ID:
        raise HTTPException(status_code=409, detail={"error": "not_configured"})

    with closing(get_connection()) as conn:
        row = conn.execute(
            "SELECT * FROM streams WHERE id = ?", (stream,)
        ).fetchone()
    if row is None:
        raise HTTPException(status_code=404, detail={"error": "unknown_stream"})

    room_id = _room_id(row)
    if room_id is None:
        # Not a 502 and not a guess: the analytics call cannot be made correctly
        # without the numeric room id, and @handle is not one. The fix is on
        # the operator's side and is stated here.
        raise HTTPException(
            status_code=409,
            detail=(
                "no room id has been recorded for this stream yet — connect the "
                "stream once, then retry"
            ),
        )
    try:
        payload = await euler_analytics.get_analytics(room_id)
    except euler_oauth.NeedsReauthError:
        logger.warning("Euler analytics needs re-authorization for stream %s", stream)
        return JSONResponse(status_code=409, content={"error": "needs_reauth"})
    except euler_analytics.ShapeChangedError as exc:
        logger.warning("Euler analytics payload changed: %s", exc)
        return JSONResponse(
            status_code=502,
            content={"error": "shape_changed", "where": exc.where, "present": exc.present},
        )
    except euler_analytics.EulerAnalyticsError as exc:
        logger.warning("Euler analytics upstream failure: %s", exc)
        return JSONResponse(
            status_code=502,
            content={"error": "upstream", "detail": str(exc)},
        )
    return JSONResponse(content=payload)
