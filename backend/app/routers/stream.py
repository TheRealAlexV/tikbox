"""The streamer surface: a read-only page and its JSON, plus the login dance.

Two audiences, two routers:

* ``page_router`` serves ``/stream`` -- the person's own page, or a redirect to
  the AuthBotLive login. It reads the streamer cookie itself (instead of using
  ``require_streamer``) because the two failures a person can hit need different
  answers: no cookie is "go and log in", while a valid cookie with no grant is a
  page that says *who* they are so the operator can grant them.
* ``api_router`` serves ``/api/my/*`` -- the same data the page polls, scoped to
  ``principal.stream_id``.

Isolation is the load-bearing property of this module: every ``/api/my`` query
takes its ``stream_id`` from the authenticated principal and from nowhere else.
``stream``, ``stream_id``, ``X-Stream-Id`` and a JSON body are deliberately never
read on those routes -- a query parameter is chosen by the caller, and the
caller is the one being isolated.

The reads themselves are not re-implemented here. ``routers/events.py`` owns the
one filtered query and the one stats roll-up (``build_where`` +
``list_events``/``events_stats``), so the streamer's numbers are the operator's
numbers over a narrower stream; passing ``stream=principal.stream_id`` as the
only filter is the whole of this module's scoping.
"""

from __future__ import annotations

import html
import logging
import time
from contextlib import closing
from pathlib import Path

from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response
from fastapi.responses import FileResponse, HTMLResponse, RedirectResponse

from .. import authbotlive_oauth, config, streamer_auth
from ..db import get_connection
from ..streamer_auth import (
    StreamPrincipal,
    clear_streamer_cookie,
    mint_streamer_session,
    require_streamer,
    set_streamer_cookie,
    verify_streamer_session,
)
from . import events as event_routes

logger = logging.getLogger("tikbox.stream")

#: The streamer page. Lives beside ``frontend/events.html`` and ``index.html``,
#: not under ``overlays/``, because it is a full page and not an OBS widget.
STREAM_PAGE = Path(__file__).resolve().parents[3] / "frontend" / "stream.html"

#: The same 20 s freshness rule the operator page uses: past it the last stored
#: count describes a feed that already stopped, so the page must not call it
#: live. Kept as a constant here so the server verdict and the page agree.
LIVE_CEILING_SECONDS = 20.0

#: Rows one page of ``/api/my/events`` may return -- the same ceiling
#: ``/api/events`` documents, because it is the same reader.
MAX_EVENTS_LIMIT = event_routes._MAX_LIMIT
DEFAULT_EVENTS_LIMIT = event_routes._DEFAULT_LIMIT

page_router = APIRouter(tags=["stream"])

api_router = APIRouter(prefix="/api/my", tags=["my-stream"])


# ---------------------------------------------------------------------------
# Page and login
# ---------------------------------------------------------------------------


def _ungranted_page(open_id: str, status_code: int = 403) -> HTMLResponse:
    """Who you are, but no grant yet -- the page a 403 turns into.

    A truncated id is enough for the person to confirm the login went to the
    right account; the operator reads the full value from the server log
    (``Streamer login complete``), because a handle is not part of the basic
    TikTok scope. Nothing here is interactive: it is a text page, not a form.
    """
    shown = open_id if len(open_id) <= 12 else f"{open_id[:6]}...{open_id[-4:]}"
    body = f"""<!DOCTYPE html>
<html lang="en"><head><meta charset="utf-8"><title>TikBox - not linked yet</title>
<meta name="viewport" content="width=device-width, initial-scale=1">
<style>
  body {{ margin: 0; padding: 3rem 1.5rem; background: #fbfaf7; color: #17161b;
         font-family: ui-sans-serif, -apple-system, "Segoe UI", Roboto, sans-serif; }}
  main {{ max-width: 34rem; margin: 0 auto; }}
  h1 {{ font-size: 1.35rem; margin: 0 0 .75rem; }}
  p {{ line-height: 1.55; margin: 0 0 1rem; }}
  code {{ font-family: ui-monospace, SFMono-Regular, Menlo, monospace;
          background: #f2f0ea; padding: .15rem .4rem; border-radius: .25rem; }}
</style></head>
<body><main>
  <h1>You are signed in, but no stream is linked yet</h1>
  <p>Your account id is <code>{html.escape(shown)}</code>. Give it to the
     stream operator so they can grant this account its stream.</p>
  <p>Once they do, reload <a href="/stream">this page</a>.</p>
</main></body></html>"""
    return HTMLResponse(body, status_code=status_code, headers={"Cache-Control": "no-store"})


def _plain_failure(message: str, status_code: int) -> HTMLResponse:
    """A failure page with no control on it: no cookie, no form, no retry loop."""
    body = f"""<!DOCTYPE html>
<html lang="en"><head><meta charset="utf-8"><title>TikBox - sign-in failed</title>
<meta name="viewport" content="width=device-width, initial-scale=1">
<style>
  body {{ margin: 0; padding: 3rem 1.5rem; background: #fbfaf7; color: #17161b;
         font-family: ui-sans-serif, -apple-system, "Segoe UI", Roboto, sans-serif; }}
  main {{ max-width: 34rem; margin: 0 auto; }}
  h1 {{ font-size: 1.35rem; margin: 0 0 .75rem; }}
  p {{ line-height: 1.55; margin: 0 0 1rem; }}
</style></head>
<body><main>
  <h1>Could not sign you in</h1>
  <p>{html.escape(message)}</p>
  <p><a href="/stream/login">Try again</a></p>
</main></body></html>"""
    return HTMLResponse(body, status_code=status_code, headers={"Cache-Control": "no-store"})


@page_router.get("/stream", include_in_schema=False)
async def streamer_page(request: Request):
    """The person's page, the login redirect, or the "no grant" page.

    The cookie is verified here rather than through ``require_streamer`` so a
    signed-in-but-ungranted person gets an explanation instead of bare JSON 403.
    """
    if not config.TIKBOX_STREAMER_SESSION_SECRET:
        # Same verdict require_streamer gives: the surface is off until the
        # secret exists, and a login redirect would only bounce back with 503.
        raise HTTPException(status_code=503, detail="Streamer auth is not configured")
    open_id = verify_streamer_session(request.cookies.get(streamer_auth.COOKIE_NAME))
    if open_id is None:
        return RedirectResponse("/stream/login", status_code=302)
    with closing(get_connection()) as conn:
        granted = conn.execute(
            "SELECT stream_id FROM stream_owners WHERE open_id = ?", (open_id,)
        ).fetchone()
    if granted is None:
        return _ungranted_page(open_id)
    if not STREAM_PAGE.is_file():
        raise HTTPException(status_code=404, detail="streamer page is missing")
    return FileResponse(STREAM_PAGE, headers={"Cache-Control": "no-store"})


@page_router.get("/stream/login", include_in_schema=False)
async def streamer_login():
    """Start the brokered login; 503 rather than a redirect if unconfigured."""
    authbotlive_oauth.require_configured()
    state = authbotlive_oauth.issue_state()
    return RedirectResponse(authbotlive_oauth.build_authorize_url(state), status_code=302)


@page_router.get("/stream/callback", include_in_schema=False)
async def streamer_callback(code: str = "", state: str = ""):
    """Finish the login: single-use state, then a cookie only on success."""
    if not authbotlive_oauth.consume_state(state):
        logger.warning("Streamer callback rejected: missing, expired or replayed state")
        return _plain_failure(
            "That sign-in link has expired or was already used. Start again from /stream/login.",
            status_code=400,
        )
    identity = await authbotlive_oauth.complete_login(code)
    if identity is None:
        logger.warning("Streamer callback: the broker exchange failed")
        return _plain_failure(
            "The sign-in could not be completed. Nothing was changed. Start again.",
            status_code=400,
        )
    open_id = identity["open_id"]
    # The full id is logged on purpose: TikTok's basic scope returns no handle,
    # so this line is where the operator copies the open_id from (the truncation
    # on the page is only enough for the person to recognise the account).
    logger.info("Streamer login complete: open_id=%s", open_id)
    response = RedirectResponse("/stream", status_code=302)
    set_streamer_cookie(response, mint_streamer_session(open_id))
    return response


@page_router.get("/stream/logout", include_in_schema=False)
async def streamer_logout():
    """Drop the cookie and go back to the login start."""
    response = RedirectResponse("/stream/login", status_code=302)
    clear_streamer_cookie(response)
    return response


# ---------------------------------------------------------------------------
# Reads, scoped to the authenticated principal
# ---------------------------------------------------------------------------


def _stream_row(conn, stream_id: str):
    return conn.execute(
        "SELECT id, display_name, streamer_handle FROM streams WHERE id = ?",
        (stream_id,),
    ).fetchone()


def _viewers_row(conn, stream_id: str):
    return conn.execute(
        "SELECT viewers, peak, updated_at FROM stream_viewers WHERE stream_id = ?",
        (stream_id,),
    ).fetchone()


async def _stats_for(stream_id: str) -> dict:
    """The operator's stats roll-up, filtered to the principal's stream.

    ``stream_id`` comes from the verified session and is the *only* filter
    passed; every other argument stays at the endpoint's default. The extra
    ``unique_viewers`` count is the one number the operator roll-up does not
    carry, and it is scoped to the same window the roll-up reports.
    """
    stats = await event_routes.events_stats(
        stream=stream_id,
        event_type=None,
        user_id=None,
        user=None,
        q=None,
        gift=None,
        min_diamonds=None,
        max_diamonds=None,
        min_repeat=None,
        max_repeat=None,
        min_like=None,
        max_like=None,
        since=None,
        until=None,
        last=None,
        is_command=None,
    )
    window = stats.get("range") or {}
    since = window.get("since")
    until = window.get("until")
    with closing(get_connection()) as conn:
        unique = conn.execute(
            "SELECT COUNT(DISTINCT user_id) AS viewers FROM events "
            "WHERE stream_id = ? AND timestamp >= ? AND timestamp <= ? "
            "AND user_id IS NOT NULL AND user_id <> ''",
            (stream_id, float(since), float(until)),
        ).fetchone()["viewers"]
    # ``since``/``until`` at the top level because the page reads them there;
    # ``range`` stays so this object keeps the operator endpoint's shape.
    stats["since"] = since
    stats["until"] = until
    stats["unique_viewers"] = int(unique)
    return stats


@api_router.get("/summary")
async def my_summary(principal: StreamPrincipal = Depends(require_streamer)):
    """The stream, its live state and its stats -- the principal's stream only."""
    with closing(get_connection()) as conn:
        stream = _stream_row(conn, principal.stream_id)
        if stream is None:
            # A grant can outlive its stream if the row was removed outside the
            # operator API; the person still must not see another stream instead.
            raise HTTPException(status_code=404, detail="stream does not exist")
        viewer = _viewers_row(conn, principal.stream_id)
        live = (
            viewer is not None
            and (time.time() - float(viewer["updated_at"])) <= LIVE_CEILING_SECONDS
        )
    return {
        "stream": {
            "id": stream["id"],
            "display_name": stream["display_name"],
            "streamer_handle": stream["streamer_handle"],
        },
        "live": bool(live),
        "viewers": (
            {
                "count": viewer["viewers"],
                "peak": viewer["peak"],
                "updated_at": viewer["updated_at"],
            }
            if viewer is not None
            else None
        ),
        "stats": await _stats_for(principal.stream_id),
    }


@api_router.get("/events")
async def my_events(
    response: Response,
    principal: StreamPrincipal = Depends(require_streamer),
    limit: int = Query(DEFAULT_EVENTS_LIMIT, ge=1, le=MAX_EVENTS_LIMIT),
    cursor: str | None = Query(None),
):
    """Newest first, keyset-paged, one stream only.

    Delegates to the operator feed so cursors, row shape and the
    ``X-Next-Cursor`` contract are the same code, with the principal's stream
    injected as the sole filter.
    """
    return await event_routes.list_events(
        response=response,
        stream=principal.stream_id,
        event_type=None,
        user_id=None,
        user=None,
        q=None,
        gift=None,
        min_diamonds=None,
        max_diamonds=None,
        min_repeat=None,
        max_repeat=None,
        min_like=None,
        max_like=None,
        since=None,
        until=None,
        last=None,
        is_command=None,
        order=None,
        limit=str(limit),
        cursor=cursor,
    )


@api_router.get("/stats")
async def my_stats(principal: StreamPrincipal = Depends(require_streamer)):
    """The stats object alone, same numbers the summary embeds."""
    return await _stats_for(principal.stream_id)
