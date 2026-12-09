import os
from pathlib import Path
from fastapi import APIRouter, HTTPException, Request, Depends, Query
from fastapi.responses import HTMLResponse, FileResponse
from pydantic import BaseModel
from ..auth import require_admin
from ..models import OverlaySettings
from ..db import get_connection
from ..event_bus import event_bus
from ..config import HTTP_PORT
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

# Create router for both API settings and Overlay HTML views
router = APIRouter(tags=["overlay"])

# -------------------------------------------------------------
# Overlay Settings API
# -------------------------------------------------------------

@router.get("/api/overlay/settings", response_model=OverlaySettings)
async def get_overlay_settings():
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
async def get_overlay_visibility():
    conn = get_connection()
    try:
        # The flag itself is global, but the response names the stream an
        # unscoped overlay read serves (same rule as the leaderboard), so a
        # widget can tell which row its data comes from. Never raises: the
        # show/hide bit must not depend on stream data.
        stream_id = _first_enabled_stream(conn) or "default"
        return {"visible": _read_visibility(conn), "stream_id": stream_id}
    finally:
        conn.close()


@router.get("/api/overlay/streams")
async def list_overlay_streams():
    """Public, read-only stream list for the event log's stream picker.

    Exactly ``id`` and ``enabled`` per stream, nothing else: no handles, no
    settings, no counts. Stream ids are already returned by
    ``/api/overlay/leaderboard``, so this exposes nothing a public overlay
    reader cannot already see; the full records stay on the operator-gated
    ``/api/streams``. Ordered the way the rest of the app orders streams, so
    the picker and the settings page agree.
    """
    conn = get_connection()
    try:
        rows = conn.execute(
            "SELECT id, enabled FROM streams ORDER BY sort_order, id"
        ).fetchall()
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
    metric: str = Query("likes", pattern="^(likes|comments)$"),
    stream: str | None = Query(None),
    limit: int = Query(5, ge=1, le=20),
):
    """Viewer leaderboard for the current stream. Public, like /api/points.

    An absent ``stream`` resolves to the first enabled stream (see
    ``_resolve_stream``); an explicit id is served exactly as asked.

    Counters are maintained by record_event_in_db, so this is one indexed
    lookup and never a scan of the events table.
    """
    sid = _resolve_stream(stream)
    column = metric  # constrained by the Query pattern above
    with get_connection() as conn:
        rows = conn.execute(
            f"SELECT user_id, username, display_name, profile_picture_url, "
            f"{column} AS count FROM viewer_activity "
            f"WHERE stream_id = ? AND {column} > 0 "
            f"ORDER BY {column} DESC, user_id ASC LIMIT ?",
            (sid, limit),
        ).fetchall()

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
        }
        for index, row in enumerate(rows)
    ]
    return {
        "metric": metric,
        "stream_id": sid,
        "window_start": None,
        "entries": entries,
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

@router.get("/overlays/{widget_name}", response_class=HTMLResponse)
@router.get("/overlays/{widget_name}.html", response_class=HTMLResponse)
async def render_overlay(widget_name: str):
    # Static assets a widget loads for itself (common.css, overlay-client.js,
    # images). One predicate decides, shared with the directory-enumeration
    # test: an allowlisted suffix, resolved inside the overlay directory.
    asset = OVERLAYS_DIR / widget_name
    if asset.suffix.lower() in ASSET_SUFFIXES and is_servable_overlay_file(asset):
        return FileResponse(asset.resolve())

    # Normalize widget_name if it ends with .html
    clean_name = widget_name.replace(".html", "")
    if clean_name not in OVERLAY_WIDGETS:
        raise HTTPException(status_code=404, detail=f"Overlay widget '{widget_name}' not found")
    
    file_path = OVERLAYS_DIR / f"{clean_name}.html"
    if not file_path.exists():
        raise HTTPException(status_code=404, detail=f"Overlay template '{clean_name}.html' not found")
    
    with open(file_path, "r", encoding="utf-8") as f:
        content = f.read()
    
    return HTMLResponse(content=content)

@router.get("/overlays", response_class=HTMLResponse)
@router.get("/overlays/", response_class=HTMLResponse)
async def list_overlays():
    """Index page previewing all available standalone overlay URLs"""
    index_path = OVERLAYS_DIR / "index.html"
    if not index_path.exists():
        raise HTTPException(status_code=404, detail="Index template not found")
    
    with open(index_path, "r", encoding="utf-8") as f:
        content = f.read()
    
    cards_html = ""
    for w in OVERLAY_WIDGETS:
        cards_html += f"""
        <div class="card">
          <div>
            <h3>{w}</h3>
            <p>OBS Browser Source: <code>http://127.0.0.1:8980/overlays/{w}</code></p>
          </div>
          <a href="/overlays/{w}" target="_blank" class="btn">Open Preview</a>
        </div>
        """
    
    rendered = content.replace("{{ http_port }}", str(HTTP_PORT)).replace("{{ ws_port }}", str(HTTP_PORT))
    if "{% for widget in widgets %}" in rendered:
        start = rendered.find("{% for widget in widgets %}")
        end = rendered.find("{% endfor %}") + len("{% endfor %}")
        rendered = rendered[:start] + cards_html + rendered[end:]
        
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
