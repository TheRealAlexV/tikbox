from fastapi import APIRouter, HTTPException, Depends
import asyncio
import time
from typing import List, Optional
from pydantic import BaseModel
from ..auth import require_admin
from ..db import get_connection
from ..models import SongRequest
from ..livebox.jockeybox_client import JockeyBoxClient, JockeyBoxError

router = APIRouter(prefix="/api/jockeybox", tags=["jockeybox"])


async def _forward_transport(action: str) -> dict:
    """Forward a Stream Deck key to JockeyBox's real transport routes.

    JockeyBox (CueApiRouter.cs) exposes POST /transport/{a|b}/playpause and
    POST /stop-all; it has no next/skip route, so "skip" stops playback.
    The local DB is still the queue of record; a JockeyBox that is absent is
    reported, not raised.

    Bounded: discovery can try several ports at 5s each, but a key press must
    answer now, so the whole forward is capped well under one second of waiting.
    """
    client = JockeyBoxClient()
    try:
        call = client.stop_all() if action == "stop" else client.play_pause("a")
        result = await asyncio.wait_for(call, timeout=2.0)
        return {"forwarded": True, "jockeybox": result}
    except asyncio.TimeoutError:
        return {"forwarded": False, "error": "JockeyBox did not answer within 2s"}
    except JockeyBoxError as exc:
        return {"forwarded": False, "error": str(exc)}
    finally:
        await client.close()

class AddSongRequest(BaseModel):
    user_id: str
    username: str
    query: str

@router.get("/queue", response_model=List[SongRequest])
async def get_queue():
    conn = get_connection()
    try:
        cursor = conn.cursor()
        cursor.execute("SELECT * FROM song_requests WHERE status IN ('pending', 'playing') ORDER BY created_at ASC")
        rows = cursor.fetchall()
        return [
            SongRequest(
                id=r["id"],
                user_id=r["user_id"],
                username=r["username"],
                query=r["query"],
                title=r["title"],
                url=r["url"],
                status=r["status"],
                created_at=r["created_at"],
                played_at=r["played_at"]
            ) for r in rows
        ]
    finally:
        conn.close()

@router.post("/request", response_model=SongRequest, dependencies=[Depends(require_admin)])
async def request_song(req: AddSongRequest):
    song = SongRequest(
        user_id=req.user_id,
        username=req.username,
        query=req.query,
        title=f"Song matching: {req.query}",
        url=f"https://music.youtube.com/search?q={req.query}"
    )
    conn = get_connection()
    try:
        cursor = conn.cursor()
        cursor.execute(
            """
            INSERT INTO song_requests (id, user_id, username, query, title, url, status, created_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (song.id, song.user_id, song.username, song.query, song.title, song.url, song.status, song.created_at)
        )
        conn.commit()
        return song
    finally:
        conn.close()

@router.post("/{song_id}/status", dependencies=[Depends(require_admin)])
async def update_song_status(song_id: str, status: str):
    conn = get_connection()
    try:
        cursor = conn.cursor()
        cursor.execute("UPDATE song_requests SET status = ? WHERE id = ?", (status, song_id))
        if cursor.rowcount == 0:
            raise HTTPException(status_code=404, detail="Song request not found")
        conn.commit()
        return {"id": song_id, "status": status}
    finally:
        conn.close()

@router.post("/skip", dependencies=[Depends(require_admin)])
async def skip_current_song():
    """Mark the currently playing request as played (Stream Deck next key)."""
    conn = get_connection()
    try:
        cursor = conn.cursor()
        cursor.execute(
            "UPDATE song_requests SET status = 'played', played_at = ? WHERE status = 'playing'",
            (time.time(),)
        )
        conn.commit()
        forwarded = await _forward_transport("stop")
        return {"status": "success", "skipped": cursor.rowcount, "jockeybox": forwarded}
    finally:
        conn.close()

@router.post("/toggle-pause", dependencies=[Depends(require_admin)])
async def toggle_pause_song():
    """Toggle the next queued song between playing and pending (pause key)."""
    conn = get_connection()
    try:
        cursor = conn.cursor()
        cursor.execute(
            "SELECT id, status FROM song_requests WHERE status IN ('playing', 'pending') "
            "ORDER BY created_at ASC LIMIT 1"
        )
        row = cursor.fetchone()
        if not row:
            return {"status": "idle", "paused": False, "jockeybox": await _forward_transport("playpause")}
        new_status = "pending" if row["status"] == "playing" else "playing"
        cursor.execute("UPDATE song_requests SET status = ? WHERE id = ?", (new_status, row["id"]))
        conn.commit()
        forwarded = await _forward_transport("playpause")
        return {
            "status": "success",
            "id": row["id"],
            "song_status": new_status,
            "paused": new_status == "pending",
            "jockeybox": forwarded,
        }
    finally:
        conn.close()
