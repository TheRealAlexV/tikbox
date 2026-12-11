import time

from fastapi import APIRouter, HTTPException, Query, Depends, Request
from typing import List, Optional, Dict, Any
from pydantic import BaseModel, Field
from ..auth import require_admin
from ..db import get_connection
from ..heart_me import fetch_states, state_for
from ..models import UserPoints
from ..gamification import leaderboard_engine, points_manager
from ..event_bus import event_bus
from .. import config, scoping

router = APIRouter(prefix="/api/points", tags=["points"])


def _read_scope(request: Request):
    """Resolve the caller's read scope (purpose "app").

    ``TIKBOX_REQUIRE_SCOPE`` off (the default) means no new refusals for a
    caller with no credential: an anonymous read keeps today's answer, while a
    credential that names one stream still narrows through
    :func:`_scoped_stream`. An overlay key is refused in both modes -- a key
    is not a credential for the points API.
    """
    scope = scoping.resolve_scope(request, purpose=scoping.PURPOSE_APP)
    if not scope.is_none():
        return scope
    if not scoping.resolve_scope(request, purpose=scoping.PURPOSE_OVERLAY).is_none():
        raise HTTPException(
            status_code=403, detail="An overlay key may not read viewer points"
        )
    if config.TIKBOX_REQUIRE_SCOPE:
        raise HTTPException(status_code=401, detail="login required")
    return scope


def _scoped_stream(scope, requested: Optional[str]) -> Optional[str]:
    """``requested`` narrowed to ``scope``; ALL keeps today's meaning."""
    if scope.is_stream():
        # 403 on a different stream -- never a silent fallback to this one.
        return scoping.apply(scope, requested)
    return requested


class ModifyPointsRequest(BaseModel):
    points_delta: int
    reason: Optional[str] = "manual_adjustment"

class RedeemRewardRequest(BaseModel):
    # A negative cost would credit the viewer on redemption; the route only
    # checks the resulting balance, so the bound belongs here.
    cost: int = Field(ge=0, le=10_000_000)
    reward_id: str

@router.get("/leaderboard")
async def get_leaderboard(
    request: Request,
    timeframe: str = Query("all_time", pattern="^(stream|weekly|all_time)$"),
    metric: str = Query("points", pattern="^(points|diamonds)$"),
    limit: int = 10,
    stream: Optional[str] = Query(None, description="Limit to one stream; omit for all streams")
):
    # Deliberately public and unguarded: this is the viewer-facing board. A
    # scoped caller still reads only its own stream.
    stream = _scoped_stream(_read_scope(request), stream)
    entries = leaderboard_engine.get_leaderboard(
        timeframe=timeframe, metric=metric, limit=limit, stream_id=stream
    )
    # Same inferred Heart Me object the event log and the overlay boards carry,
    # for the whole page in ONE query. Stream None means "every stream the
    # caller may read" -- the scope was already resolved above.
    with get_connection() as conn:
        states = fetch_states(conn, stream, [entry.get("user_id") for entry in entries])
    for entry in entries:
        entry["heart_me"] = state_for(states, entry.get("user_id"))
    return entries

@router.get("/{user_id}", response_model=UserPoints)
async def get_user_points(request: Request, user_id: str, stream: Optional[str] = Query(None)):
    # Absent stream keeps today's "default" row; a scoped caller's absent
    # stream means its own stream, and another stream is 403.
    stream = _scoped_stream(_read_scope(request), stream) or "default"
    conn = get_connection()
    try:
        cursor = conn.cursor()
        cursor.execute(
            "SELECT * FROM user_points WHERE stream_id = ? AND user_id = ?",
            (stream, user_id),
        )
        row = cursor.fetchone()
        if not row:
            raise HTTPException(status_code=404, detail="User points record not found")
        return UserPoints(
            user_id=row["user_id"],
            username=row["username"],
            display_name=row["display_name"],
            points=row["points"],
            total_diamonds_gifted=row["total_diamonds_gifted"],
            last_seen=row["last_seen"]
        )
    finally:
        conn.close()

@router.post("/{user_id}/adjust", response_model=UserPoints, dependencies=[Depends(require_admin)])
async def adjust_user_points(user_id: str, req: ModifyPointsRequest, stream: str = Query("default")):
    conn = get_connection()
    try:
        cursor = conn.cursor()
        cursor.execute(
            """
            UPDATE user_points
            SET points = points + ?
            WHERE stream_id = ? AND user_id = ?
            """,
            (req.points_delta, stream, user_id)
        )
        if cursor.rowcount == 0:
            raise HTTPException(status_code=404, detail="User points not found")
        cursor.execute(
            "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'point_events'"
        )
        if req.points_delta and cursor.fetchone():
            cursor.execute(
                "INSERT INTO point_events (stream_id, user_id, delta, created_at) "
                "VALUES (?, ?, ?, ?)",
                (stream, user_id, req.points_delta, time.time()),
            )
        conn.commit()

        cursor.execute(
            "SELECT * FROM user_points WHERE stream_id = ? AND user_id = ?",
            (stream, user_id),
        )
        row = cursor.fetchone()
        return UserPoints(
            user_id=row["user_id"],
            username=row["username"],
            display_name=row["display_name"],
            points=row["points"],
            total_diamonds_gifted=row["total_diamonds_gifted"],
            last_seen=row["last_seen"]
        )
    finally:
        conn.close()

@router.post("/{user_id}/redeem", dependencies=[Depends(require_admin)])
async def redeem_reward(user_id: str, req: RedeemRewardRequest, stream: str = Query("default")):
    success, bal, msg = points_manager.redeem_reward(user_id, cost=req.cost, reward_id=req.reward_id, stream_id=stream)
    if not success:
        raise HTTPException(status_code=400, detail=msg)
    return {
        "success": True,
        "user_id": user_id,
        "remaining_points": bal,
        "message": msg
    }


class SeasonResetRequest(BaseModel):
    # Destructive and irreversible: requires an explicit true, never a default.
    confirm: bool = False
    stream: Optional[str] = None
    all_streams: bool = False


@router.post("/season/reset", dependencies=[Depends(require_admin)])
async def reset_season(req: SeasonResetRequest, stream: Optional[str] = Query(None)):
    """Zero viewer balances for a new season.

    Default scope is the 'default' stream. An explicit stream can be specified
    via ?stream=<id> or {"stream": "<id>"}. An all-stream reset requires explicit
    opt-in via {"all_streams": true}.
    """
    if req.confirm is not True:
        raise HTTPException(
            status_code=400,
            detail={"error": "season reset destroys balances; send {\"confirm\": true} to proceed"},
        )

    target_all = req.all_streams
    target_stream = req.stream or stream

    if target_all:
        scope = "all"
    elif target_stream:
        scope = target_stream
    else:
        scope = "default"

    conn = get_connection()
    try:
        cursor = conn.cursor()
        # Check if table has stream_id column for compatibility with unmigrated DBs
        cursor.execute("PRAGMA table_info(user_points)")
        cols = {row["name"] if isinstance(row, dict) or hasattr(row, "keys") else row[1] for row in cursor.fetchall()}
        has_stream_id = "stream_id" in cols
        cursor.execute(
            "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'point_events'"
        )
        has_ledger = cursor.fetchone() is not None

        if scope == "all" or not has_stream_id:
            cursor.execute("SELECT COUNT(*) AS n FROM user_points")
            affected = cursor.fetchone()["n"]
            if has_stream_id and has_ledger:
                # A reset is a real balance change: record the offset so the
                # ledger's running sum stays equal to the new (zero) balance
                # and windowed boards do not resurrect wiped earnings.
                cursor.execute(
                    "INSERT INTO point_events (stream_id, user_id, delta, created_at) "
                    "SELECT stream_id, user_id, -points, ? FROM user_points "
                    "WHERE points != 0",
                    (time.time(),),
                )
            cursor.execute("UPDATE user_points SET points = 0, total_diamonds_gifted = 0")
        else:
            cursor.execute("SELECT COUNT(*) AS n FROM user_points WHERE stream_id = ?", (scope,))
            affected = cursor.fetchone()["n"]
            if has_ledger:
                cursor.execute(
                    "INSERT INTO point_events (stream_id, user_id, delta, created_at) "
                    "SELECT stream_id, user_id, -points, ? FROM user_points "
                    "WHERE stream_id = ? AND points != 0",
                    (time.time(), scope),
                )
            cursor.execute(
                "UPDATE user_points SET points = 0, total_diamonds_gifted = 0 WHERE stream_id = ?",
                (scope,)
            )
        conn.commit()
    finally:
        conn.close()

    payload = {
        "type": "points_season_reset",
        "event_type": "points_season_reset",
        "scope": scope,
        "affected": affected,
    }
    await event_bus.broadcast(payload)
    return {"status": "success", "reset": True, "scope": scope, "affected": affected, "broadcast": "points_season_reset"}
