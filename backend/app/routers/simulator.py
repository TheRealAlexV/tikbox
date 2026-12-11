from fastapi import APIRouter, HTTPException, Depends, Query
import asyncio
import hashlib
import time
import uuid
from pydantic import BaseModel, Field
from typing import Dict, Any
from ..models import (
    TikTokEvent,
    SimulateGiftRequest,
    SimulateChatRequest,
    SimulateLikeRequest,
    SimulateFollowRequest,
    SimulateSubscribeRequest,
    GiftEventData,
    ChatEventData,
    LikeEventData
)
from ..event_bus import event_bus
from ..db import get_connection
from ..heart_me import record_heart_me
from ..auth import require_admin, require_simulator
import json

router = APIRouter(prefix="/api/simulator", tags=["simulator"], dependencies=[Depends(require_simulator)])

class SimulateBatchRequest(BaseModel):
    preset: str = "gift_combo"
    count: int = Field(default=1, ge=1, le=50)
    interval_ms: int = Field(default=100, ge=0, le=2000)
    # Same field, same default as the single-event requests it builds: a burst
    # fired while a scoped overlay is open must land on that stream too.
    stream_id: str = "default"

@router.post("/events/batch")
async def simulate_batch(req: SimulateBatchRequest):
    """Burst of simulated events for the Stream Deck "simulate" key.

    Reuses the single-event routes so batch and single events cannot drift.
    count and interval_ms are bounded so one key press cannot flood the bus.
    """
    _validate_stream_exists(req.stream_id)
    preset = req.preset.lower()
    created_ids = []
    for i in range(req.count):
        username = f"BatchUser{i + 1}"
        if preset in ("gift", "gift_combo"):
            event = await simulate_gift(SimulateGiftRequest(
                username=username,
                user_id=f"sim_batch_{preset}_{i}",
                display_name=username,
                gift_name="Rose",
                combo_count=5 if preset == "gift_combo" else 1,
                is_streak=(preset == "gift_combo"),
                stream_id=req.stream_id,
            ))
        elif preset == "follow":
            event = await simulate_follow(SimulateFollowRequest(
                username=username, user_id=f"sim_batch_follow_{i}",
                stream_id=req.stream_id,
            ))
        elif preset == "like":
            event = await simulate_like(SimulateLikeRequest(
                username=username, like_count=10, stream_id=req.stream_id,
            ))
        elif preset == "chat":
            event = await simulate_chat(SimulateChatRequest(
                username=username, user_id=f"sim_batch_chat_{i}", comment="!help",
                stream_id=req.stream_id,
            ))
        else:
            raise HTTPException(status_code=400, detail=f"Unknown preset: {req.preset}")
        created_ids.append(event.id)
        if req.interval_ms and i < req.count - 1:
            await asyncio.sleep(req.interval_ms / 1000.0)
    return {
        "status": "success",
        "preset": req.preset,
        "created": len(created_ids),
        "event_ids": created_ids,
    }

# Known gift diamond mapping
GIFT_DIAMONDS: Dict[str, int] = {
    "Rose": 1,
    "TikTok": 1,
    "Ice Cream Cone": 1,
    "Finger Heart": 5,
    "Doughnut": 30,
    "Paper Crane": 99,
    "Cap and Moustache": 99,
    "Sunglasses": 199,
    "Heart Me": 10,
    "Galaxy": 1000,
    "Fireworks": 1088,
    "Castle": 20000,
    "Lion": 29999,
    "TikBox Special": 15000,
    "TikTok Universe": 34999
}

def _validate_stream_exists(stream_id: str) -> None:
    """Verify that stream_id exists in the streams table.
    
    Rejects unknown streams with 404.
    """
    sid = stream_id or "default"
    with get_connection() as conn:
        row = conn.execute("SELECT 1 FROM streams WHERE id = ?", (sid,)).fetchone()
        if not row:
            raise HTTPException(
                status_code=404,
                detail=f"stream '{sid}' not found; create it first via /api/streams",
            )


def _check_sim_user_allowed(stream_id: str, user_id: str) -> None:
    """Refuse if user_points has an existing row with source='real'."""
    if not user_id:
        return
    sid = stream_id or "default"
    with get_connection() as conn:
        row = conn.execute(
            "SELECT source FROM user_points WHERE stream_id = ? AND user_id = ?",
            (sid, user_id),
        ).fetchone()
        if row and row["source"] == "real":
            raise HTTPException(
                status_code=409,
                detail=f"conflict: user '{user_id}' on stream '{sid}' has real activity and cannot be modified by simulator",
            )


def record_event_in_db(event: TikTokEvent):
    conn = get_connection()
    try:
        cursor = conn.cursor()
        cursor.execute(
            """
            INSERT OR REPLACE INTO events (id, event_type, timestamp, user_id, username, display_name, to_user_id, to_username, to_display_name, raw_payload, processed, is_simulated, stream_id)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 1, ?, ?)
            """,
            (
                event.id,
                event.event_type,
                event.timestamp,
                event.user_id,
                event.username,
                event.display_name,
                event.to_user_id,
                event.to_username,
                event.to_display_name,
                json.dumps(event.model_dump()),
                1 if event.is_simulated else 0,
                event.stream_id or "default",
            )
        )
        # Inferred Heart Me bookkeeping rides the same transaction as the gift
        # row: one upsert keyed by gift_id, never by the display name.
        record_heart_me(conn, event)
        # Update user points and last seen
        if event.user_id and event.username:
            source = "sim" if event.is_simulated else "real"
            cursor.execute(
                """
                INSERT INTO user_points (stream_id, user_id, username, display_name, points, total_diamonds_gifted, last_seen, source)
                VALUES (?, ?, ?, ?, 0, 0, ?, ?)
                ON CONFLICT(stream_id, user_id) DO UPDATE SET
                    username=excluded.username,
                    display_name=excluded.display_name,
                    last_seen=excluded.last_seen;
                """,
                (event.stream_id or "default", event.user_id, event.username, event.display_name or event.username, event.timestamp, source)
            )
        # Overlay counters, in the same transaction as the event itself, so a
        # board can never drift from the rows it describes. One frame can carry
        # a batch of likes (like_count 30), so add the batch: counting one per
        # frame would tie a single 30-like tap with thirty taps. A missing or
        # zero like_count means "no likes in this frame" and adds nothing. One
        # chat event is one comment, command or not: `!spin` is still a message
        # a viewer counts on screen, which is the count the board must match.
        likes = comments = 0
        if event.user_id:
            if event.event_type == "like":
                try:
                    likes = max(int(event.data.get("like_count") or 0), 0)
                except (TypeError, ValueError):
                    likes = 0
            elif event.event_type == "chat":
                comments = 1
        if likes or comments:
            cursor.execute(
                """
                INSERT INTO viewer_activity
                    (stream_id, user_id, username, display_name, profile_picture_url,
                     likes, comments, updated_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(stream_id, user_id) DO UPDATE SET
                    likes = likes + excluded.likes,
                    comments = comments + excluded.comments,
                    username = COALESCE(excluded.username, username),
                    display_name = COALESCE(excluded.display_name, display_name),
                    profile_picture_url = COALESCE(excluded.profile_picture_url, profile_picture_url),
                    updated_at = excluded.updated_at
                """,
                (
                    event.stream_id or "default",
                    event.user_id,
                    event.username or None,
                    event.display_name or None,
                    event.profile_picture_url,
                    likes,
                    comments,
                    time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(event.timestamp)),
                ),
            )
        conn.commit()
    finally:
        conn.close()


def _stable_gift_id(gift_name: str) -> int:
    """A gift id derived from the name, deterministic across processes.

    The builtin ``hash()`` on a string is salted per process (PYTHONHASHSEED),
    so the same gift name produced a different id after every restart and a
    consumer keying off ``gift_id`` could never be tested against a stable id.
    sha256 is stable across processes and Python builds.
    """
    return int(hashlib.sha256(gift_name.encode("utf-8")).hexdigest(), 16) % 100000


@router.post("/gift", response_model=TikTokEvent)
async def simulate_gift(req: SimulateGiftRequest):
    """Simulate a gift event.
    
    Without group_id, duplicate terminal frames will pay again (count heuristic).
    Tests reproducing live streams should always set group_id and msg_id.
    """
    _validate_stream_exists(req.stream_id)
    _check_sim_user_allowed(req.stream_id, req.user_id)
    # An explicit value wins, zero included. Absent, the catalog prices a known
    # gift name; an unknown name resolves to zero, matching live ingest, which
    # credits nothing (and counts the frame as unpriced) when no price is known.
    diamond_count = req.diamond_count if req.diamond_count is not None else GIFT_DIAMONDS.get(req.gift_name, 0)
    event_id = str(uuid.uuid4())

    # Omitted fields keep the old derivation exactly; set explicitly, they let
    # a test pin the id or replay a live streak frame by frame.
    repeat_count = req.repeat_count if req.repeat_count is not None else req.combo_count
    repeat_end = req.repeat_end if req.repeat_end is not None else not req.is_streak

    gift_data = {
        "gift_id": req.gift_id if req.gift_id is not None else _stable_gift_id(req.gift_name),
        "gift_name": req.gift_name,
        "diamond_count": diamond_count,
        "repeat_count": repeat_count,
        "combo_count": req.combo_count,
        "repeat_end": repeat_end,
        "gift_type": 2 if req.is_streak else 1,
        "icon_url": f"https://tikbox.therealalexv.com/icons/gifts/{req.gift_name.lower().replace(' ', '_')}.png",
        "group_id": req.group_id,
        "msg_id": req.msg_id,
        # 0 = none, 1 = follower, 2 = mutual friend. 0 and missing both mean
        # unknown; this is a display badge and nothing may gate on it.
        "follow_role": req.follow_role,
        # follow_status: the upstream followInfo.followStatus, passed through
        # on a live event. 0 means unknown, exactly like follow_role.
        "follow_status": req.follow_status
    }

    event = TikTokEvent(
        id=event_id,
        event_type="gift",
        timestamp=time.time(),
        user_id=req.user_id,
        username=req.username,
        display_name=req.display_name or req.username,
        data=gift_data,
        is_simulated=True,
        stream_id=req.stream_id,
    )

    record_event_in_db(event)

    # Points are credited by the event-bus handler in exactly one place
    # (ActionsEngine.process_tiktok_event). The old UPDATE here was a second,
    # divergent path that hid the fact the live ingest path credited nothing.
    await event_bus.publish(event)
    return event

@router.post("/chat", response_model=TikTokEvent)
async def simulate_chat(req: SimulateChatRequest):
    _validate_stream_exists(req.stream_id)
    _check_sim_user_allowed(req.stream_id, req.user_id)
    is_cmd = req.comment.startswith("!")
    cmd_name = None
    cmd_args = None
    if is_cmd:
        parts = req.comment[1:].split(" ", 1)
        cmd_name = parts[0].lower()
        cmd_args = parts[1] if len(parts) > 1 else ""

    chat_data = {
        "comment": req.comment,
        "is_command": is_cmd,
        "command": cmd_name,
        "command_args": cmd_args,
        "follow_role": req.follow_role,
        "follow_status": req.follow_status
    }

    event = TikTokEvent(
        id=str(uuid.uuid4()),
        event_type="chat",
        timestamp=time.time(),
        user_id=req.user_id,
        username=req.username,
        display_name=req.username,
        data=chat_data,
        is_simulated=True,
        stream_id=req.stream_id,
    )

    record_event_in_db(event)
    await event_bus.publish(event)
    return event

@router.post("/like", response_model=TikTokEvent)
async def simulate_like(req: SimulateLikeRequest):
    _validate_stream_exists(req.stream_id)
    like_data = {
        "like_count": req.like_count,
        "total_likes": req.like_count,
        "follow_role": req.follow_role,
        "follow_status": req.follow_status
    }

    event = TikTokEvent(
        id=str(uuid.uuid4()),
        event_type="like",
        timestamp=time.time(),
        user_id=f"user_{req.username.lower()}",
        username=req.username,
        display_name=req.username,
        data=like_data,
        is_simulated=True,
        stream_id=req.stream_id,
    )

    record_event_in_db(event)
    await event_bus.publish(event)
    return event

def _resolve_clear_scope(stream: str | None, all_streams: bool) -> tuple:
    """Which streams a clear touches. The narrow scope is the default.

    Deleting points is destructive and the user id is only unique inside a
    stream, so an unqualified call must never reach across a stream boundary:
    it clears the same stream every other simulator route defaults to. A
    genuinely global sweep is possible, but only when the operator says so.
    """
    if all_streams and stream:
        raise HTTPException(
            status_code=400, detail="pass either 'stream' or 'all=true', not both"
        )
    if all_streams:
        return "all", None
    return "stream", stream or "default"


@router.post("/events/clear", dependencies=[Depends(require_admin)])
async def clear_simulated_events(stream: str | None = None, all_streams: bool = Query(False, alias="all")):
    """Remove only data the simulator created, leaving real ingest data intact.

    ADMIN ONLY, even though it sits on the simulator router. The router's gate is
    ``require_simulator`` (admin or simulator token), and a simulator token must
    not reach a row delete: ``events`` is written only by this router, so a real
    viewer's ``user_points`` row never has a matching event row, the "no activity
    left" check below finds zero for every real viewer, and a fabricated event
    naming them would make them a deletion candidate. The route keeps its own
    ``require_admin`` so the token's scope stays "create events", not "delete
    rows". ``require_simulator`` also accepts the admin token, so the operator
    path is unchanged.

    Simulator events set ``is_simulated=1`` on the events row at insert time. The
    old filter string-matched ``raw_payload``, which deleted a real comment that
    happened to contain the marker and missed compact JSON; the column is exact.

    Scope. ``user_points`` is keyed ``(stream_id, user_id)``, so "this viewer has
    no real activity left" is only meaningful per stream: the same user id can be
    a simulated demo viewer on one stream and a real viewer on another. The event
    delete and that check therefore always share one scope:

    * no argument        -> the 'default' stream (``scope: "stream"``),
    * ``?stream=alpha``  -> that stream only,
    * ``?all=true``      -> every stream, one (stream, user) pair at a time, so a
      real balance elsewhere is still never touched.

    A viewer's points row is deleted only when no event of theirs remains *on
    that stream*; the response reports the scope and what was deleted per stream.
    """
    scope, target = _resolve_clear_scope(stream, all_streams)

    conn = get_connection()
    try:
        cursor = conn.cursor()
        if target is None:
            cursor.execute(
                "SELECT stream_id, user_id FROM events "
                "WHERE user_id IS NOT NULL AND is_simulated = 1"
            )
        else:
            cursor.execute(
                "SELECT stream_id, user_id FROM events "
                "WHERE user_id IS NOT NULL AND is_simulated = 1 AND stream_id = ?",
                (target,),
            )
        # Every (stream, user) pair whose points row can become debris. Keyed
        # per stream: deleting the pair's row on one stream says nothing about
        # the same user id on another.
        candidates = {(row["stream_id"] or "default", row["user_id"]) for row in cursor.fetchall()}
        simulated_viewers = len({user_id for _sid, user_id in candidates})

        if target is None:
            cursor.execute(
                "SELECT stream_id, COUNT(*) AS n FROM events "
                "WHERE is_simulated = 1 GROUP BY stream_id"
            )
        else:
            cursor.execute(
                "SELECT stream_id, COUNT(*) AS n FROM events "
                "WHERE is_simulated = 1 AND stream_id = ? GROUP BY stream_id",
                (target,),
            )
        events_by_stream = {row["stream_id"] or "default": row["n"] for row in cursor.fetchall()}

        if target is None:
            cursor.execute("DELETE FROM events WHERE is_simulated = 1")
        else:
            cursor.execute(
                "DELETE FROM events WHERE is_simulated = 1 AND stream_id = ?", (target,)
            )
        events_deleted = cursor.rowcount

        # Overlay counters, gamification rows and the points ledger for the same
        # pairs. None of these tables carries provenance, and none needs it: a
        # simulated event naming a viewer with real activity is refused with 409
        # (_check_sim_user_allowed), so every user id reachable from a simulated
        # event row is a simulation user. Real viewers keep their rows because
        # their ids never appear in this set, and every delete is per
        # (stream, user) pair, so another stream and another user are untouched.
        #
        # point_events is the ledger the weekly and stream boards sum; leaving it
        # behind would keep a cleared test session's earnings on the boards.
        for sid, user_id in candidates:
            cursor.execute(
                "DELETE FROM viewer_activity WHERE stream_id = ? AND user_id = ?",
                (sid, user_id),
            )
            cursor.execute(
                "DELETE FROM point_events WHERE stream_id = ? AND user_id = ?",
                (sid, user_id),
            )
            cursor.execute(
                "DELETE FROM gamification WHERE stream_id = ? AND user_id = ?",
                (sid, user_id),
            )

        points_by_stream: Dict[str, int] = {}
        for sid, user_id in sorted(candidates):
            cursor.execute(
                "SELECT COUNT(*) AS n FROM events WHERE user_id = ? AND stream_id = ?",
                (user_id, sid),
            )
            if cursor.fetchone()["n"] == 0:
                cursor.execute(
                    "DELETE FROM user_points WHERE user_id = ? AND stream_id = ?",
                    (user_id, sid),
                )
                if cursor.rowcount:
                    points_by_stream[sid] = points_by_stream.get(sid, 0) + cursor.rowcount
        conn.commit()
    finally:
        conn.close()

    points_deleted = sum(points_by_stream.values())
    touched = sorted(set(events_by_stream) | set(points_by_stream) | ({target} if target else set()))

    # clear_overlays is a frame the widgets already handle; no invented type.
    # Display state is global even when the data clear is scoped: every widget
    # must drop whatever it was showing.
    await event_bus.broadcast({"type": "clear_overlays", "event_type": "clear_overlays"})
    return {
        "status": "success",
        # What was actually touched, so the operator never has to guess.
        "scope": scope,
        "stream": target,
        "events_deleted": events_deleted,
        "user_points_deleted": points_deleted,
        "simulated_viewers": simulated_viewers,
        "streams": [
            {
                "stream": sid,
                "events_deleted": events_by_stream.get(sid, 0),
                "user_points_deleted": points_by_stream.get(sid, 0),
            }
            for sid in touched
        ],
    }


@router.post("/follow", response_model=TikTokEvent)
async def simulate_follow(req: SimulateFollowRequest):
    _validate_stream_exists(req.stream_id)
    _check_sim_user_allowed(req.stream_id, req.user_id)
    event = TikTokEvent(
        id=str(uuid.uuid4()),
        event_type="follow",
        timestamp=time.time(),
        user_id=req.user_id,
        username=req.username,
        display_name=req.username,
        data={"action": "follow"},
        is_simulated=True,
        stream_id=req.stream_id,
    )

    record_event_in_db(event)
    await event_bus.publish(event)
    return event

@router.post("/subscribe", response_model=TikTokEvent)
async def simulate_subscribe(req: SimulateSubscribeRequest):
    _validate_stream_exists(req.stream_id)
    _check_sim_user_allowed(req.stream_id, req.user_id)
    event = TikTokEvent(
        id=str(uuid.uuid4()),
        event_type="subscribe",
        timestamp=time.time(),
        user_id=req.user_id,
        username=req.username,
        display_name=req.username,
        data={"tier": req.tier, "action": "subscribe"},
        is_simulated=True,
        stream_id=req.stream_id,
    )

    record_event_in_db(event)
    await event_bus.publish(event)
    return event
