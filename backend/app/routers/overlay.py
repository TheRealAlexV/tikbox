import html
import os
import subprocess
from pathlib import Path
from urllib.parse import quote

from fastapi import APIRouter, HTTPException, Request, Depends, Query
from fastapi.responses import JSONResponse, Response, HTMLResponse, FileResponse, PlainTextResponse
from pydantic import BaseModel
from ..auth import require_admin
from ..models import OverlaySettings
from ..db import get_connection
from ..heart_me import fetch_states, state_for
from ..event_bus import event_bus
from ..config import HTTP_PORT
from .. import config, scoping
import json
import time

# Correct base dir: /home/alex/TikBox
BASE_DIR = Path(__file__).resolve().parents[3]
FRONTEND_DIR = BASE_DIR / "frontend"
OVERLAYS_DIR = FRONTEND_DIR / "overlays"

#: File types an overlay widget loads for itself. Anything else under
#: frontend/overlays/ (test scripts, notes, future stray files) is not served.
ASSET_SUFFIXES = {
    ".css",
    ".js",
    ".svg",
    ".png",
    ".jpg",
    ".jpeg",
    ".gif",
    ".webp",
    ".ico",
    ".woff",
    ".woff2",
}

#: Token the served copy of overlay-client.js holds instead of a literal build
#: id. Replaced per request below, so the page starts life knowing exactly which
#: build its script came from.
OVERLAY_CLIENT_BUILD_PLACEHOLDER = '"__TB_BUILD__"'


def _git_short_sha() -> str:
    """Short HEAD sha, or ``nogit`` when the build tree has no git.

    The Docker image may be built from a context without ``.git``; the boot
    timestamp that follows still gives that case a changing id, because a
    restart is the only way a code change could land there.
    """
    try:
        result = subprocess.run(
            ["git", "-C", str(BASE_DIR), "rev-parse", "--short", "HEAD"],
            capture_output=True,
            text=True,
            timeout=2,
        )
    except (OSError, subprocess.SubprocessError):
        return "nogit"
    sha = result.stdout.strip()
    return sha if result.returncode == 0 and sha else "nogit"


#: Identity of the code THIS process is serving. Computed once at import: it
#: changes on a redeploy (new sha) and on a restart (new boot second), and the
#: overlays reload when it differs from the id their document was served with.
BOOT_TIME = time.time()
BUILD_ID = f"{_git_short_sha()}-{int(BOOT_TIME)}"

# Create router for both API settings and Overlay HTML views
router = APIRouter(tags=["overlay"])

# -------------------------------------------------------------
# Overlay Settings API
# -------------------------------------------------------------

def _read_scope(request: Request):
    """The scope of an overlay read, resolved with ``purpose="overlay"``.

    This is what makes an overlay key authoritative: the key **sets** the
    stream. ``TIKBOX_REQUIRE_SCOPE`` off (the default) refuses nothing new --
    an unscoped overlay keeps following the first enabled stream, exactly as
    today -- while a key holder is narrowed in both modes, because the key
    already names one stream.
    """
    scope = scoping.resolve_scope(request, purpose=scoping.PURPOSE_OVERLAY)
    if scope.is_none() and config.TIKBOX_REQUIRE_SCOPE:
        raise HTTPException(status_code=401, detail="login required")
    return scope


def _scoped_sid(scope, requested: "str | None") -> str:
    """The single stream id this read may query.

    ALL keeps today's rule (:func:`_resolve_stream`: the asked id, else the
    first enabled stream). STREAM goes through :func:`scoping.apply`, so
    ``?stream=<other>`` is 403 and an absent ``?stream=`` means the key's own
    stream -- never the first enabled one.
    """
    if scope.is_stream():
        return _require_stream(scoping.apply(scope, requested))
    return _resolve_stream(requested)


#: The JSON refusal for a stream whose overlays need a key. Wording is the
#: contract the tests and the widget fetch path assert on.
OVERLAY_KEY_REQUIRED_DETAIL = "this stream's overlays require a key"

#: The hub note shown when some streams are hidden because they require a key.
HUB_KEY_NOTE = (
    "Other streams require a key — mint one in Settings and open the keyed URL."
)


def _stream_requires_key(conn, stream_id: str) -> bool:
    """Whether ``streams.overlay_key_required`` is set for one row."""
    row = conn.execute(
        "SELECT overlay_key_required FROM streams WHERE id = ?", (stream_id,)
    ).fetchone()
    return bool(row and row["overlay_key_required"])


def _overlay_credentialed(scope) -> bool:
    """True if the caller proved *some* server-side right to this stream's data.

    The flag protects against strangers, not against the owner, so an operator
    session (``ALL``) and any scope derived from a verified credential for the
    exact stream (``STREAM``: an overlay key, a streamer session, or a code
    session) pass. Only an unauthenticated read (``NONE``) is held to the flag.
    """
    return scope.is_all() or scope.is_stream()


def _enforce_overlay_key(scope, stream_id: str) -> None:
    """403 the JSON overlay reads when the flag is on and the caller is a stranger."""
    if _overlay_credentialed(scope):
        return
    with get_connection() as conn:
        required = _stream_requires_key(conn, stream_id)
    if required:
        raise HTTPException(status_code=403, detail=OVERLAY_KEY_REQUIRED_DETAIL)


def _overlay_key_refusal(stream_id: str) -> PlainTextResponse:
    """The HTML widget refusal: one plain line naming the stream.

    An OBS browser source shows exactly what the server returns, so a blank
    white page is indistinguishable from a broken overlay. A one-line body that
    names the stream turns "why is this blank" into a visible instruction.
    """
    safe = stream_id.replace("\r", " ").replace("\n", " ")
    body = f"this stream's overlays require a key (stream: {safe})\n"
    return PlainTextResponse(status_code=403, content=body)


@router.get("/api/overlay/settings", response_model=OverlaySettings)
async def get_overlay_settings(request: Request):
    _read_scope(request)  # settings are global; the guard is the point
    conn = get_connection()
    try:
        cursor = conn.cursor()
        cursor.execute("SELECT value FROM overlay_settings WHERE key = 'current'")
        row = cursor.fetchone()
        if row and row["value"]:
            return OverlaySettings(**json.loads(row["value"]))
        return OverlaySettings()
    finally:
        conn.close()

@router.post("/api/overlay/settings", response_model=OverlaySettings, dependencies=[Depends(require_admin)])
async def update_overlay_settings(settings: OverlaySettings):
    conn = get_connection()
    try:
        cursor = conn.cursor()
        cursor.execute(
            """
            INSERT OR REPLACE INTO overlay_settings (key, value)
            VALUES ('current', ?)
            """,
            (json.dumps(settings.model_dump()),)
        )
        conn.commit()
        return settings
    finally:
        conn.close()


# -------------------------------------------------------------
# Overlay visibility
#
# One operator bit that every overlay honours. The flag lives beside the
# settings row so it survives a reconnect, and every change is broadcast as an
# ``overlay_visibility`` frame after the write, so an already-open OBS browser
# source reacts without a reload. The overlay-client library, which every
# widget loads, applies both paths (clear_overlays follows the same shape).
# -------------------------------------------------------------

VISIBILITY_KEY = "visible"


class OverlayVisibilityRequest(BaseModel):
    visible: bool = True


def _read_visibility(conn) -> bool:
    cursor = conn.cursor()
    cursor.execute("SELECT value FROM overlay_settings WHERE key = ?", (VISIBILITY_KEY,))
    row = cursor.fetchone()
    if row and row["value"]:
        try:
            return bool(json.loads(row["value"]).get("visible", True))
        except (ValueError, AttributeError):
            return True
    return True


@router.get("/api/overlay/visibility")
async def get_overlay_visibility(request: Request):
    scope = _read_scope(request)
    conn = get_connection()
    try:
        # The flag itself is global, but the response names the stream an
        # unscoped overlay read serves (same rule as the leaderboard), so a
        # widget can tell which row its data comes from. Never raises: the
        # show/hide bit must not depend on stream data.
        stream_id = (
            scope.stream_id
            if scope.is_stream()
            else _first_enabled_stream(conn) or "default"
        )
        if not _overlay_credentialed(scope) and _stream_requires_key(conn, stream_id):
            raise HTTPException(status_code=403, detail=OVERLAY_KEY_REQUIRED_DETAIL)
        return {"visible": _read_visibility(conn), "stream_id": stream_id}
    finally:
        conn.close()


@router.get("/api/overlay/streams")
async def list_overlay_streams(request: Request):
    """Public, read-only stream list for the event log's stream picker.

    Exactly ``id`` and ``enabled`` per stream, nothing else: no handles, no
    settings, no counts. Stream ids are already returned by
    ``/api/overlay/leaderboard``, so this exposes nothing a public overlay
    reader cannot already see; the full records stay on the operator-gated
    ``/api/streams``. Ordered the way the rest of the app orders streams, so
    the picker and the settings page agree.

    A scoped caller (an overlay key, a code session) gets exactly its own row:
    the list must never name a stream that caller could then be refused for,
    and the picker it drives must not offer one.
    """
    scope = _read_scope(request)
    conn = get_connection()
    try:
        rows = conn.execute(
            "SELECT id, enabled, overlay_key_required FROM streams "
            "ORDER BY sort_order, id"
        ).fetchall()
        if scope.is_stream():
            rows = [row for row in rows if row["id"] == scope.stream_id]
        elif not _overlay_credentialed(scope):
            # An unauthenticated picker may only offer streams whose overlays
            # are readable without a key; the rest would 403 the moment they
            # were chosen, so listing them would be a dead choice.
            rows = [row for row in rows if not row["overlay_key_required"]]
        return [{"id": row["id"], "enabled": bool(row["enabled"])} for row in rows]
    finally:
        conn.close()


@router.post("/api/overlay/visibility", dependencies=[Depends(require_admin)])
async def set_overlay_visibility(req: OverlayVisibilityRequest):
    conn = get_connection()
    try:
        conn.execute(
            "INSERT OR REPLACE INTO overlay_settings (key, value) VALUES (?, ?)",
            (VISIBILITY_KEY, json.dumps({"visible": req.visible})),
        )
        conn.commit()
    finally:
        conn.close()
    result = await _broadcast_control("overlay_visibility", visible=req.visible)
    result["visible"] = req.visible
    return result

# -------------------------------------------------------------
# Overlay Control API (driven by Stream Deck keys)
#
# The overlay widgets listen on /ws for these control events. Each key calls
# one of these REST endpoints, which broadcasts the matching frame so the
# served overlays actually react.
# -------------------------------------------------------------

class TimerExtendRequest(BaseModel):
    action: str = "add"
    seconds: float = 60.0


class AuctionToggleRequest(BaseModel):
    action: str = "toggle"


async def _broadcast_control(event_type: str, stream_id: str = None, **extra):
    # Only frames tied to one stream's gamification state carry a stream_id.
    # Genuinely global UI frames (clear, visibility, rotator, event feed) omit
    # it so every overlay on the box reacts, as before.
    payload = {"type": event_type, "event_type": event_type, **extra}
    if stream_id is not None:
        payload["stream_id"] = stream_id
    await event_bus.broadcast(payload)
    return {"status": "success", "broadcast": event_type, "payload": payload}


@router.post("/api/overlay/clear", dependencies=[Depends(require_admin)])
async def clear_overlays():
    return await _broadcast_control("clear_overlays")


@router.post("/api/overlay/rotator/next", dependencies=[Depends(require_admin)])
async def rotator_next():
    return await _broadcast_control("rotator_next")


@router.post("/api/overlay/throne/reset", dependencies=[Depends(require_admin)])
async def throne_reset(stream: str = Query("default")):
    return await _broadcast_control("throne_reset", stream_id=stream)


@router.post("/api/overlay/timer/extend", dependencies=[Depends(require_admin)])
async def overlay_timer_extend(req: TimerExtendRequest, stream: str = Query("default")):
    return await _broadcast_control("timer_control", stream_id=stream, action=req.action, seconds=req.seconds)


@router.post("/api/overlay/wheel/spin", dependencies=[Depends(require_admin)])
async def overlay_wheel_spin(stream: str = Query("default")):
    return await _broadcast_control("wheel_spin", stream_id=stream)


def _require_stream(stream_id: str) -> str:
    """Map an empty id to 'default' and 404 an id the streams table lacks.

    Same message as the simulator's guard: an unknown stream is a caller
    mistake, and it must not silently read an empty board. An explicit id is
    honoured exactly -- ``?stream=default`` means the row named ``default``
    even when the operator has disabled it.
    """
    sid = stream_id or "default"
    with get_connection() as conn:
        if not conn.execute("SELECT 1 FROM streams WHERE id = ?", (sid,)).fetchone():
            raise HTTPException(
                status_code=404,
                detail=f"stream '{sid}' not found; create it first via /api/streams",
            )
    return sid


def _first_enabled_stream(conn) -> str | None:
    """The stream an unscoped read follows: first enabled by sort_order."""
    row = conn.execute(
        "SELECT id FROM streams WHERE enabled = 1 ORDER BY sort_order, id LIMIT 1"
    ).fetchone()
    return row["id"] if row else None


def _resolve_stream(stream_id: str | None) -> str:
    """Pick the stream a public overlay read serves.

    This is the one place the "no ?stream= in the scene URL" trap is closed.
    An explicit id is honoured exactly (``_require_stream``, 404 included).
    Only an ABSENT id is resolved -- to the first ENABLED stream by
    ``sort_order``, so a disabled empty row can never be served by accident.
    When the operator has disabled every stream, the literal ``default`` keeps
    its old meaning rather than 500ing, and a genuinely empty stream still
    returns an empty board.
    """
    sid = (stream_id or "").strip()
    if sid:
        return _require_stream(sid)
    with get_connection() as conn:
        sid = _first_enabled_stream(conn) or "default"
    return _require_stream(sid)


@router.get("/api/overlay/leaderboard")
async def overlay_leaderboard(
    request: Request,
    metric: str = Query("likes", pattern="^(likes|comments)$"),
    stream: str | None = Query(None),
    limit: int = Query(5, ge=1, le=20),
):
    """Viewer leaderboard for the current stream. Public, like /api/points.

    An absent ``stream`` resolves to the first enabled stream (see
    ``_resolve_stream``); an explicit id is served exactly as asked. A scoped
    caller gets the stream its credential names -- an explicit, different id is
    403, never a silent fallback.

    Counters are maintained by record_event_in_db, so this is one indexed
    lookup and never a scan of the events table.
    """
    scope = _read_scope(request)
    sid = _scoped_sid(scope, stream)
    _enforce_overlay_key(scope, sid)
    column = metric  # constrained by the Query pattern above
    with get_connection() as conn:
        rows = conn.execute(
            f"SELECT user_id, username, display_name, profile_picture_url, "
            f"{column} AS count FROM viewer_activity "
            f"WHERE stream_id = ? AND {column} > 0 "
            f"ORDER BY {column} DESC, user_id ASC LIMIT ?",
            (sid, limit),
        ).fetchall()
        # One batched lookup for the board: inferred Heart Me state, never
        # TikTok's own flag (the wire carries none). Same stream as the rows.
        heart_states = fetch_states(conn, sid, [row["user_id"] for row in rows])

    # No stream start time is persisted anywhere (gamification keeps one in
    # memory only), so the window is honestly unknown rather than invented.
    entries = [
        {
            "rank": index + 1,
            "user_id": row["user_id"],
            "username": row["username"],
            "display_name": row["display_name"] or row["username"],
            "avatar_url": row["profile_picture_url"],
            "count": int(row["count"]),
            "heart_me": state_for(heart_states, row["user_id"]),
        }
        for index, row in enumerate(rows)
    ]
    return {
        "metric": metric,
        "stream_id": sid,
        "window_start": None,
        "entries": entries,
    }


# -------------------------------------------------------------
# Event log summary
#
# The event log page shows a feed. This answers the question the operator
# actually reads it for: how much happened in a window, per type, per gift and
# per chatter, without making them add rows up by eye.
# -------------------------------------------------------------

#: Rolling window length in seconds, measured back from the request instant.
EVENT_SUMMARY_WINDOWS = {"hour": 3600.0, "session": 8 * 3600.0, "day": 24 * 3600.0}

# A gift row's diamond count is JSON in raw_payload. Only a real JSON number is
# a count: a missing value stays NULL (SUM ignores it), a text value is dropped
# rather than coerced, and the nested CASE keeps json_type/json_extract off a
# payload that is not valid JSON at all. Nothing here invents a number.
_GIFT_DIAMONDS = (
    "CASE WHEN json_valid(raw_payload) THEN "
    "CASE WHEN json_type(raw_payload, '$.data.diamond_count') "
    "IN ('integer', 'real') "
    "THEN json_extract(raw_payload, '$.data.diamond_count') ELSE NULL END "
    "END"
)
_GIFT_NAME = (
    "CASE WHEN json_valid(raw_payload) "
    "THEN json_extract(raw_payload, '$.data.gift_name') END"
)

# A like frame's cumulative room total (`total_likes` in raw_payload, fed by
# `WebcastLikeMessage.total`). Same rule as the gift diamonds: only a real JSON
# number counts, so a text value is dropped rather than coerced, and json_* stay
# off a payload that is not valid JSON. MAX over the window is the true room
# total at the end of it because the source total only grows; a 0 means "no
# total on any frame" (every pre-fix row stored 0), not "the room had 0 likes".
_LIKE_TOTAL = (
    "CASE WHEN json_valid(raw_payload) THEN "
    "CASE WHEN json_type(raw_payload, '$.data.total_likes') "
    "IN ('integer', 'real') "
    "THEN json_extract(raw_payload, '$.data.total_likes') ELSE NULL END "
    "END"
)


@router.get("/api/overlay/event-summary")
async def overlay_event_summary(
    request: Request,
    stream: str | None = Query(None),
    window: str = Query("day", pattern="^(day|hour|session)$"),
):
    """Aggregate one stream's event log over a rolling window.

    This is a **derived read of the event log**, so it stands or falls with
    ``/api/events``: when ``events_require_session()`` is on an anonymous caller
    gets the same 401 ``{"detail": "login required"}`` the log itself returns,
    and when it is off nothing changes. Without that, counts of rows nobody may
    read would still be readable.

    An absent ``stream`` resolves to the first enabled stream (see
    ``_resolve_stream``); an unknown id 404s with the same message as every
    other overlay read. A scoped caller gets its own stream, and an explicit
    different id is 403.

    Every query below is bounded by ``stream_id`` and ``timestamp`` (and, for
    the per-gift and per-chatter tables, ``event_type``), which the events
    indexes in db.py cover -- the summary never scans the table per row.
    """
    scope = _read_scope(request)
    # The log's own gate, before the key check: with the switch on, an
    # anonymous caller learns nothing about these rows -- not even how many
    # there are. ``_read_scope`` already refuses NONE under the broad switch;
    # this covers TIKBOX_EVENTS_REQUIRE_SESSION alone.
    if scope.is_none() and config.events_require_session():
        raise HTTPException(status_code=401, detail="login required")
    sid = _scoped_sid(scope, stream)
    _enforce_overlay_key(scope, sid)
    until = time.time()
    since = until - EVENT_SUMMARY_WINDOWS[window]
    bounds = (sid, since, until)

    with get_connection() as conn:
        by_type = {
            row["event_type"]: int(row["count"])
            for row in conn.execute(
                "SELECT event_type, COUNT(*) AS count FROM events "
                "WHERE stream_id = ? AND timestamp >= ? AND timestamp <= ? "
                "GROUP BY event_type",
                bounds,
            )
        }
        last_event_at = conn.execute(
            "SELECT MAX(timestamp) AS last FROM events "
            "WHERE stream_id = ? AND timestamp >= ? AND timestamp <= ?",
            bounds,
        ).fetchone()["last"]
        unique_viewers = conn.execute(
            "SELECT COUNT(DISTINCT user_id) AS viewers FROM events "
            "WHERE stream_id = ? AND timestamp >= ? AND timestamp <= ?",
            bounds,
        ).fetchone()["viewers"]
        likes_total = conn.execute(
            f"SELECT MAX({_LIKE_TOTAL}) AS max_total FROM events "
            "WHERE stream_id = ? AND timestamp >= ? AND timestamp <= ? "
            "AND event_type = 'like'",
            bounds,
        ).fetchone()["max_total"]
        # The live count is the only summary field that is not an events
        # aggregate: it is one row per stream, written by the ingest daemon's
        # `viewers` frame. None means no frame has arrived in this process yet
        # -- not a room with zero viewers.
        viewer_row = conn.execute(
            "SELECT viewers, peak, total_users, anonymous, updated_at "
            "FROM stream_viewers WHERE stream_id = ?",
            (sid,),
        ).fetchone()
        gift_rows = conn.execute(
            f"SELECT {_GIFT_NAME} AS name, COUNT(*) AS count, "
            f"COALESCE(SUM({_GIFT_DIAMONDS}), 0) AS diamonds FROM events "
            "WHERE stream_id = ? AND timestamp >= ? AND timestamp <= ? "
            "AND event_type = 'gift' "
            "GROUP BY name "
            "ORDER BY diamonds DESC, count DESC, name ASC LIMIT 25",
            bounds,
        ).fetchall()
        chatter_rows = conn.execute(
            "SELECT COALESCE(NULLIF(TRIM(username), ''), user_id, '') AS user, "
            "COUNT(*) AS count FROM events "
            "WHERE stream_id = ? AND timestamp >= ? AND timestamp <= ? "
            "AND event_type = 'chat' "
            "GROUP BY user ORDER BY count DESC, user ASC LIMIT 10",
            bounds,
        ).fetchall()

    return {
        "stream_id": sid,
        "window": {"kind": window, "since": since, "until": until},
        "total": sum(by_type.values()),
        "last_event_at": last_event_at,
        "by_type": by_type,
        # Room-wide like total at the end of the window, from the frames'
        # cumulative `total` — NOT a sum of increments and not a frame count
        # (`by_type.like` stays the number of like FRAMES). None means no frame
        # carried a usable total; pre-fix rows all carried 0, so they read as
        # unknown rather than as a real 0.
        "likes_total": int(likes_total) if likes_total else None,
        "gifts": [
            {
                "name": row["name"],
                "count": int(row["count"]),
                "diamonds": int(row["diamonds"]),
            }
            for row in gift_rows
        ],
        "unique_viewers": int(unique_viewers),
        # Concurrent viewers, kept out of `total`/`by_type` (it is not an event).
        # `peak` is the highest count this process has stored for the stream, so
        # it is window-ish and never reset by a rolling window.
        "viewers": (
            {
                "count": viewer_row["viewers"],
                "peak": viewer_row["peak"],
                "total_users": viewer_row["total_users"],
                "anonymous": viewer_row["anonymous"],
                "updated_at": viewer_row["updated_at"],
            }
            if viewer_row is not None
            else None
        ),
        "top_chatters": [
            {"user": row["user"], "count": int(row["count"])}
            for row in chatter_rows
        ],
    }


@router.post("/api/overlay/leaderboard/reset", dependencies=[Depends(require_admin)])
async def overlay_leaderboard_reset(
    stream: str = Query("default"),
    metric: str = Query("likes", pattern="^(likes|comments|all)$"),
):
    sid = _require_stream(stream)
    now = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
    with get_connection() as conn:
        if metric == "all":
            row = conn.execute(
                "SELECT COALESCE(SUM(likes), 0) AS likes, "
                "COALESCE(SUM(comments), 0) AS comments "
                "FROM viewer_activity WHERE stream_id = ?",
                (sid,),
            ).fetchone()
            cleared = {"likes": int(row["likes"]), "comments": int(row["comments"])}
            conn.execute("DELETE FROM viewer_activity WHERE stream_id = ?", (sid,))
        else:
            column = metric  # constrained by the Query pattern above
            total = conn.execute(
                f"SELECT COALESCE(SUM({column}), 0) FROM viewer_activity "
                f"WHERE stream_id = ?",
                (sid,),
            ).fetchone()[0]
            conn.execute(
                f"UPDATE viewer_activity SET {column} = 0, updated_at = ? "
                f"WHERE stream_id = ?",
                (now, sid),
            )
            # Keep the other metric's rows; drop only the now-empty ones.
            conn.execute(
                "DELETE FROM viewer_activity "
                "WHERE stream_id = ? AND likes = 0 AND comments = 0",
                (sid,),
            )
            cleared = {metric: int(total)}
        conn.commit()
    return {"stream_id": sid, "metric": metric, "cleared": cleared}


@router.post("/api/overlay/auction/toggle", dependencies=[Depends(require_admin)])
async def overlay_auction_toggle(req: AuctionToggleRequest, stream: str = Query("default")):
    return await _broadcast_control("auction_toggle", stream_id=stream, action=req.action)


class PauseRequest(BaseModel):
    paused: bool = True


@router.post("/api/overlay/eventfeed/clear", dependencies=[Depends(require_admin)])
async def eventfeed_clear():
    return await _broadcast_control("eventfeed_clear")


@router.post("/api/overlay/eventfeed/pause", dependencies=[Depends(require_admin)])
async def eventfeed_pause(req: PauseRequest):
    return await _broadcast_control("eventfeed_pause", paused=req.paused)


@router.post("/api/overlay/rotator/pause", dependencies=[Depends(require_admin)])
async def rotator_pause(req: PauseRequest):
    return await _broadcast_control("rotator_pause", paused=req.paused)


# -------------------------------------------------------------
# Overlay Routes (Served at /overlays/...)
# -------------------------------------------------------------

OVERLAY_WIDGETS = [
    "alerts",
    "fountains",
    "goals",
    "timer",
    "throne",
    "auction",
    "wheel",
    "giftbox",
    "fireworks",
    "eventfeed",
    "rotator",
    "songticker",
    "hud",
    "mostlikes",
    "mostcomments"
]

@router.get("/overlays/build.json")
async def overlay_build_id():
    """The build id the overlays poll to notice a deploy without OBS's help.

    ``no-store`` on both sides: the answer must never be cached, or a deploy
    would be invisible exactly like it is with ``restart_when_active`` and
    ``shutdown: false``. Declared before ``/overlays/{widget_name}`` so the
    parameter route cannot swallow it.
    """
    return JSONResponse(
        {"build": BUILD_ID},
        headers={"Cache-Control": "no-store, max-age=0", "Pragma": "no-cache"},
    )


@router.get("/overlays/{widget_name}", response_class=HTMLResponse)
@router.get("/overlays/{widget_name}.html", response_class=HTMLResponse)
async def render_overlay(
    widget_name: str,
    request: Request,
    stream: str | None = Query(None),
):
    # Static assets a widget loads for itself (common.css, overlay-client.js,
    # images). One predicate decides, shared with the directory-enumeration
    # test: an allowlisted suffix, resolved inside the overlay directory.
    asset = OVERLAYS_DIR / widget_name
    if asset.suffix.lower() in ASSET_SUFFIXES and is_servable_overlay_file(asset):
        if asset.name == "overlay-client.js":
            # The page must know which build it is running, or a deploy that
            # lands mid-life is indistinguishable from no deploy. Stamp the
            # served copy (never the file on disk) and refuse to cache it.
            try:
                source = asset.read_text(encoding="utf-8")
            except OSError:
                raise HTTPException(status_code=404, detail="Overlay client not readable")
            return Response(
                source.replace(OVERLAY_CLIENT_BUILD_PLACEHOLDER, f'"{BUILD_ID}"', 1),
                media_type="application/javascript",
                headers={"Cache-Control": "no-store, max-age=0"},
            )
        return FileResponse(asset.resolve())

    # Normalize widget_name if it ends with .html
    clean_name = widget_name.replace(".html", "")
    if clean_name not in OVERLAY_WIDGETS:
        raise HTTPException(status_code=404, detail=f"Overlay widget '{widget_name}' not found")

    file_path = OVERLAYS_DIR / f"{clean_name}.html"
    if not file_path.exists():
        raise HTTPException(status_code=404, detail=f"Overlay template '{clean_name}.html' not found")

    # The flag is enforced here too, but as a plain one-line body rather than
    # JSON: an OBS browser source renders exactly what it gets.
    scope = scoping.resolve_scope(request, purpose=scoping.PURPOSE_OVERLAY)
    requested = (stream or "").strip() or None
    if scope.is_stream() and not requested:
        target = scope.stream_id
    else:
        target = _resolve_stream(requested)

    if scope.is_stream() and target != scope.stream_id:
        # A key names one stream; asking for another's widget is a refusal,
        # never a silent downgrade to the key's own stream.
        return _overlay_key_refusal(target)

    if not _overlay_credentialed(scope):
        with get_connection() as conn:
            required = _stream_requires_key(conn, target)
        if required:
            return _overlay_key_refusal(target)

    with open(file_path, "r", encoding="utf-8") as f:
        content = f.read()

    return HTMLResponse(content=content)

#: How old a ``stream_viewers`` row may be and still count as "frames are
#: landing". Same 180 s window mostlikes/mostcomments use before they mark a
#: board stale, so the hub cannot call a stream live while the overlay pinned to
#: it is sitting there frozen -- that mismatch is the failure this page exists to
#: stop, an operator trusting a source whose numbers stopped moving.
VIEWERS_FRESH_S = 180

#: The one explanation a disabled stream gets. A disabled stream stops feeding
#: its overlays, so an OBS source pinned to it keeps its last numbers forever.
DISABLED_REASON = "disabled — no longer ingesting, its overlays will not move"

#: Shown instead of the widget list when there is nothing to point an overlay at.
NO_STREAM_COPY = (
    "No stream is enabled, so an overlay has nothing to follow. Enable a stream "
    "on the Settings page and its widgets appear here."
)


def hub_streams(now: float | None = None) -> list[dict]:
    """Every configured stream with the facts the hub shows.

    ``enabled`` decides whether the stream can be chosen at all; ``live`` decides
    the dot's word; ``key_required`` lets an unauthenticated hub hide streams
    whose overlays would 403 without a key. Liveness prefers the ``stream_viewers`` row the overlays
    themselves read, because a fresh row means frames are still arriving and the
    overlay is still moving. With no row (or a stale one) it falls back to the
    ingest daemon's own connection state -- the same two signals, in the same
    order of trust, that the overlays use.
    """
    # Imported here: ingest is a sibling router, and the hub only needs it at
    # request time, so module import order never matters.
    from .ingest import stream_status

    stamp = time.time() if now is None else float(now)
    conn = get_connection()
    try:
        stream_rows = conn.execute(
            "SELECT id, enabled, overlay_key_required FROM streams "
            "ORDER BY sort_order, id"
        ).fetchall()
        viewer_rows = {
            row["stream_id"]: row["updated_at"]
            for row in conn.execute(
                "SELECT stream_id, updated_at FROM stream_viewers"
            ).fetchall()
        }
    finally:
        conn.close()

    out = []
    for row in stream_rows:
        sid = row["id"]
        updated = viewer_rows.get(sid)
        if isinstance(updated, (int, float)) and not isinstance(updated, bool):
            live = (stamp - float(updated)) <= VIEWERS_FRESH_S
        else:
            state = str(stream_status.snapshot_one(sid).get("state") or "").lower()
            live = state == "connected"
        out.append({
            "id": sid,
            "enabled": bool(row["enabled"]),
            "live": live,
            "key_required": bool(row["overlay_key_required"]),
        })
    return out


def _stream_chip(stream: dict, chosen: str | None) -> str:
    """One entry in the hub's stream row: a dot, the id, the status word."""
    sid = html.escape(stream["id"], quote=True)
    if not stream["enabled"]:
        # Not an anchor at all: a disabled stream cannot be picked, so there is
        # nothing to click. The reason line under the row says why.
        return (
            f'<span class="stream is-disabled" '
            f'title="{html.escape(DISABLED_REASON, quote=True)}">'
            f'<span class="dot"></span>{sid}'
            f'<span class="word">disabled</span></span>'
        )
    word = "live" if stream["live"] else "offline"
    dot = "live" if stream["live"] else "off"
    href = f'/overlays/?stream={quote(stream["id"], safe="")}'
    if stream["id"] == chosen:
        return (
            f'<a class="stream is-current" href="{href}" aria-current="true">'
            f'<span class="dot {dot}"></span>{sid}'
            f'<span class="word">{word}</span></a>'
        )
    return (
        f'<a class="stream" href="{href}">'
        f'<span class="dot {dot}"></span>{sid}'
        f'<span class="word">{word}</span></a>'
    )


def render_stream_selector(streams: list[dict], chosen: str | None) -> str:
    """The row of streams at the top of the hub, plus its one-line explanations."""
    chips = "".join(_stream_chip(s, chosen) for s in streams)
    row = f'<div class="streams"><span class="streams-label">stream</span>{chips}</div>'
    disablable = [s for s in streams if not s["enabled"]]
    if not any(s["enabled"] for s in streams):
        return row + f'<p class="streams-note">{html.escape(NO_STREAM_COPY)}</p>'
    if disablable:
        return row + f'<p class="streams-note">{html.escape(DISABLED_REASON)}</p>'
    return row


def hub_origin(request: Request) -> str:
    """Scheme and host the operator reached this page on.

    That is the address OBS can be pasted, behind the proxy or not. The proxy's
    ``X-Forwarded-Proto`` wins for the scheme; with no Host header it falls back
    to the loopback address the app itself listens on.
    """
    host = (request.headers.get("host") or "").strip()
    if not host:
        return f"http://127.0.0.1:{HTTP_PORT}"
    proto = (request.headers.get("x-forwarded-proto") or request.url.scheme).split(",")[0].strip()
    return f"{proto if proto in ('http', 'https') else 'http'}://{host}"


def render_widget_cards(chosen: str | None, origin: str) -> str:
    """One card per widget, each pinned to ``chosen`` -- relative and absolute.

    The absolute URL is the point: OBS takes a pasted URL, so the field holds the
    full thing, selected on click, no clipboard permission asked for.
    """
    if chosen is None:
        return ""
    query = quote(chosen, safe="")
    cards = []
    for widget in OVERLAY_WIDGETS:
        relative = f"/overlays/{widget}?stream={query}"
        absolute = f"{origin}{relative}"
        cards.append(
            f'<div class="card">'
            f'<div><h3>{widget}</h3>'
            f'<p class="path">{html.escape(relative)}</p></div>'
            f'<a href="{html.escape(relative, quote=True)}" target="_blank" '
            f'rel="noopener" class="btn">Open</a>'
            f'<label class="copy">copy URL'
            f'<input type="text" readonly value="{html.escape(absolute, quote=True)}" '
            f'onclick="this.select()" onfocus="this.select()">'
            f"</label>"
            f"</div>"
        )
    return "".join(cards)


@router.get("/overlays", response_class=HTMLResponse)
@router.get("/overlays/", response_class=HTMLResponse)
async def list_overlays(request: Request, stream: str | None = Query(None)):
    """Hub: every widget, pinned to one chosen stream.

    ``?stream=<id>`` on this page is the choice, and it is carried into every
    widget link -- so a browser source opened from here follows the stream the
    operator picked instead of whatever the first enabled stream happens to be.
    Absent, unknown or disabled falls back to the first enabled stream: the same
    rule an unscoped overlay read follows, so the two never disagree.
    """
    index_path = OVERLAYS_DIR / "index.html"
    if not index_path.exists():
        raise HTTPException(status_code=404, detail="Index template not found")

    # The hub stays reachable unauthenticated. What changes with the flag is
    # *which streams it offers*: a stranger is shown only streams whose overlays
    # are readable without a key, plus a note that others need one. Resolve the
    # scope directly (not via ``_read_scope``) so TIKBOX_REQUIRE_SCOPE can never
    # turn the public hub into a 401.
    scope = scoping.resolve_scope(request, purpose=scoping.PURPOSE_OVERLAY)
    all_streams = hub_streams()
    key_note = ""
    if scope.is_all():
        streams = all_streams
    elif scope.is_stream():
        streams = [s for s in all_streams if s["id"] == scope.stream_id]
    else:
        streams = [s for s in all_streams if not s["key_required"]]
        hidden = [s for s in all_streams if s["key_required"] and s["enabled"]]
        if hidden:
            key_note = HUB_KEY_NOTE

    enabled_ids = [s["id"] for s in streams if s["enabled"]]
    wanted = (stream or "").strip()
    chosen = wanted if wanted in enabled_ids else (enabled_ids[0] if enabled_ids else None)

    if streams:
        selector = render_stream_selector(streams, chosen)
        if key_note:
            selector += f'<p class="streams-note">{html.escape(key_note)}</p>'
    else:
        # Nothing was filtered away and nothing is enabled -> the ordinary
        # "enable a stream" sentence. Something was filtered -> only the key note.
        selector = f'<p class="streams-note">{html.escape(key_note or NO_STREAM_COPY)}</p>'

    with open(index_path, "r", encoding="utf-8") as f:
        content = f.read()

    rendered = (
        content.replace("{{ http_port }}", str(HTTP_PORT))
        .replace("{{ ws_port }}", str(HTTP_PORT))
        .replace("{{ stream_selector }}", selector)
        .replace("{{ widget_cards }}", render_widget_cards(chosen, hub_origin(request)))
    )
    return HTMLResponse(content=rendered)


def is_servable_overlay_file(path: Path) -> bool:
    """The single rule for what under OVERLAYS_DIR may ever reach HTTP.

    A file is servable only if it resolves inside OVERLAYS_DIR *and* is either an
    allowlisted asset (ASSET_SUFFIXES) or an .html template that belongs to a
    known widget (or the listing). An ALLOWLIST, never a blocklist: two test
    scripts once sat in this directory and were served as plain text because any
    file was.

    Every HTTP path that serves this directory goes through here, and the test
    suite enumerates the real directory against it, so a second route or a static
    mount cannot reintroduce a second, drifting rule.
    """
    try:
        resolved = path.resolve(strict=True)
    except (OSError, RuntimeError):
        return False
    if resolved.parent != OVERLAYS_DIR:
        return False
    if resolved.suffix.lower() == ".html":
        return resolved.name == "index.html" or resolved.stem in OVERLAY_WIDGETS
    return resolved.suffix.lower() in ASSET_SUFFIXES
