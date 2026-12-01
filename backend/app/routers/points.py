from fastapi import APIRouter, HTTPException, Query, Depends
from typing import List, Optional, Dict, Any
from pydantic import BaseModel
from ..auth import require_admin
from ..db import get_connection
from ..models import UserPoints
from ..gamification import leaderboard_engine, points_manager
from ..event_bus import event_bus

router = APIRouter(prefix="/api/points", tags=["points"])

class ModifyPointsRequest(BaseModel):
    points_delta: int
    reason: Optional[str] = "manual_adjustment"

class RedeemRewardRequest(BaseModel):
    cost: int
    reward_id: str

@router.get("/leaderboard")
async def get_leaderboard(
    timeframe: str = Query("all_time", pattern="^(stream|weekly|all_time)$"),
    metric: str = Query("points", pattern="^(points|diamonds)$"),
    limit: int = 10,
    stream: Optional[str] = Query(None, description="Limit to one stream; omit for all streams")
):
    # Deliberately public and unguarded: this is the viewer-facing board.
    return leaderboard_engine.get_leaderboard(timeframe=timeframe, metric=metric, limit=limit, stream_id=stream)

@router.get("/{user_id}", response_model=UserPoints)
async def get_user_points(user_id: str, stream: str = Query("default")):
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


@router.post("/season/reset", dependencies=[Depends(require_admin)])
async def reset_season(req: SeasonResetRequest):
    """Zero every viewer's balance for a new season.

    This destroys earned points, so it refuses unless the caller passes
    ``{"confirm": true}``. There is no undo.
    """
    if req.confirm is not True:
        raise HTTPException(
            status_code=400,
            detail={"error": "season reset destroys balances; send {\"confirm\": true} to proceed"},
        )

    conn = get_connection()
    try:
        cursor = conn.cursor()
        cursor.execute("SELECT COUNT(*) AS n FROM user_points")
        affected = cursor.fetchone()["n"]
        cursor.execute("UPDATE user_points SET points = 0, total_diamonds_gifted = 0")
        conn.commit()
    finally:
        conn.close()

    payload = {"type": "points_season_reset", "event_type": "points_season_reset", "affected": affected}
    await event_bus.broadcast(payload)
    return {"status": "success", "reset": True, "affected": affected, "broadcast": "points_season_reset"}
