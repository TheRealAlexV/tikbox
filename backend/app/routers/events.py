from fastapi import APIRouter, HTTPException, Query
from fastapi.responses import FileResponse, HTMLResponse
from pathlib import Path
from typing import List, Optional
import json
from ..db import get_connection
from ..models import TikTokEvent

# events.stream_id is NOT NULL DEFAULT 'default' (see the db.py migration), so a
# row older than the column reads back as 'default' rather than NULL. No null branch.

router = APIRouter(prefix="/api/events", tags=["events"])

#: The operator event log at ``GET /events``. It is a diagnostic page, not an OBS
#: widget, so it lives beside ``frontend/overlays/`` rather than inside it:
#: ``overlay.py`` serves only widgets and their asset suffixes from that
#: directory, and its directory-walk test fails for any file it would refuse.
EVENTS_PAGE = Path(__file__).resolve().parents[3] / "frontend" / "events.html"

page_router = APIRouter(tags=["events"])


@page_router.get("/events", response_class=HTMLResponse, include_in_schema=False)
async def event_log_page():
    """Serve the log page; the data it shows comes from /api/events and /ws."""
    if not EVENTS_PAGE.is_file():
        raise HTTPException(status_code=404, detail="event log page is missing")
    return FileResponse(EVENTS_PAGE, headers={"Cache-Control": "no-store"})

# NOTE: this GET is intentionally unauthenticated. It is read-only, exposes no
# control surface, and the overlay/Stream Deck clients that poll it cannot attach
# a header. The real boundary is the network layer: uvicorn binds 127.0.0.1 only
# (see package.json) and a reverse proxy terminates auth in front of the backend.
@router.get("", response_model=List[dict])
async def list_events(
    limit: int = Query(50, le=200),
    event_type: Optional[str] = None,
    stream: Optional[str] = Query(None, description="Limit to one stream; omit for all streams")
):
    conn = get_connection()
    try:
        cursor = conn.cursor()
        where = []
        params: List[object] = []
        if event_type:
            where.append("event_type = ?")
            params.append(event_type)
        if stream:
            where.append("stream_id = ?")
            params.append(stream)
        clause = f" WHERE {' AND '.join(where)}" if where else ""
        cursor.execute(
            f"SELECT * FROM events{clause} ORDER BY timestamp DESC LIMIT ?",
            (*params, limit)
        )
        rows = cursor.fetchall()
        result = []
        for row in rows:
            raw = json.loads(row["raw_payload"]) if row["raw_payload"] else {}
            result.append({
                "id": row["id"],
                "event_type": row["event_type"],
                "timestamp": row["timestamp"],
                "user_id": row["user_id"],
                "username": row["username"],
                "display_name": row["display_name"],
                "raw_payload": raw,
                "processed": bool(row["processed"]),
                "stream_id": row["stream_id"]
            })
        return result
    finally:
        conn.close()
