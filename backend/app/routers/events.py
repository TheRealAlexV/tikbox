from fastapi import APIRouter, Query
from typing import List, Optional
import json
from ..db import get_connection
from ..models import TikTokEvent

router = APIRouter(prefix="/api/events", tags=["events"])

# NOTE: this GET is intentionally unauthenticated. It is read-only, exposes no
# control surface, and the overlay/Stream Deck clients that poll it cannot attach
# a header. The real boundary is the network layer: uvicorn binds 127.0.0.1 only
# (see package.json) and a reverse proxy terminates auth in front of the backend.
@router.get("", response_model=List[dict])
async def list_events(limit: int = Query(50, le=200), event_type: Optional[str] = None):
    conn = get_connection()
    try:
        cursor = conn.cursor()
        if event_type:
            cursor.execute(
                "SELECT * FROM events WHERE event_type = ? ORDER BY timestamp DESC LIMIT ?",
                (event_type, limit)
            )
        else:
            cursor.execute(
                "SELECT * FROM events ORDER BY timestamp DESC LIMIT ?",
                (limit,)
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
                "processed": bool(row["processed"])
            })
        return result
    finally:
        conn.close()
