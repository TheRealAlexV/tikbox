from fastapi import APIRouter, HTTPException, Depends, Query
from pydantic import BaseModel, Field
from typing import Dict, Any, List, Optional

from ..auth import require_admin
from ..actions_engine import actions_engine, song_queue_manager
from ..event_bus import event_bus
from ..gamification import (
    get_auction_engine,
    get_goal_manager,
    get_throne_engine,
    get_wheel_of_actions,
)

router = APIRouter(prefix="/api/actions", tags=["actions"])


class TriggerActionRequest(BaseModel):
    action_type: str  # obs_scene, sound_fx, light_flash, tts, alert, wheel_spin, extend_timer, goal_progress
    parameters: Dict[str, Any] = Field(default_factory=dict)


class AuctionBidRequest(BaseModel):
    user_id: str
    username: str
    amount: int


class StartAuctionRequest(BaseModel):
    item_name: str
    duration_seconds: int = 120
    min_bid: int = 10
    min_increment: int = 10


class ThroneClaimRequest(BaseModel):
    user_id: str
    username: str
    diamonds: int


class GoalUpdateRequest(BaseModel):
    goal_key: str
    increment: int = 1


@router.post("/trigger", dependencies=[Depends(require_admin)])
async def trigger_action(req: TriggerActionRequest):
    result = await actions_engine.execute_action(req.action_type, req.parameters)
    return {
        "status": "success",
        "action": req.action_type,
        "parameters": req.parameters,
        "result": result,
        "executed": True
    }


# -------------------------------------------------------------
# Wheel Endpoints
# -------------------------------------------------------------

@router.post("/wheel/spin", dependencies=[Depends(require_admin)])
async def spin_wheel(stream: str = Query("default")):
    res = get_wheel_of_actions(stream).spin()
    await _broadcast("wheel_spin", stream, slice_index=res.get("slice_index"), target_index=res.get("slice_index"))
    return res


# -------------------------------------------------------------
# Auction Endpoints
# -------------------------------------------------------------

@router.post("/auction/start", dependencies=[Depends(require_admin)])
async def start_auction(req: StartAuctionRequest, stream: str = Query("default")):
    return get_auction_engine(stream).start_auction(
        item_name=req.item_name,
        duration_seconds=req.duration_seconds,
        min_bid=req.min_bid,
        min_increment=req.min_increment
    )


@router.post("/auction/bid", dependencies=[Depends(require_admin)])
async def place_bid(req: AuctionBidRequest, stream: str = Query("default")):
    res = get_auction_engine(stream).place_bid(req.user_id, req.username, req.amount)
    if not res.get("success"):
        raise HTTPException(status_code=400, detail=res.get("reason", "Bid rejected"))
    return res


@router.get("/auction/status")
async def get_auction_status(stream: str = Query("default")):
    return get_auction_engine(stream).get_status()


# -------------------------------------------------------------
# Throne Endpoints
# -------------------------------------------------------------

@router.post("/throne/claim", dependencies=[Depends(require_admin)])
async def claim_throne(req: ThroneClaimRequest, stream: str = Query("default")):
    res = get_throne_engine(stream).claim_throne(req.user_id, req.username, req.diamonds)
    return res


@router.get("/throne/status")
async def get_throne_status(stream: str = Query("default")):
    return get_throne_engine(stream).get_status()


# -------------------------------------------------------------
# Goals & Timers Endpoints
# -------------------------------------------------------------

@router.get("/goals")
async def get_goals(stream: str = Query("default")):
    return get_goal_manager(stream).get_status()


@router.post("/goals/update", dependencies=[Depends(require_admin)])
async def update_goal(req: GoalUpdateRequest, stream: str = Query("default")):
    res = get_goal_manager(stream).update_goal(req.goal_key, req.increment)
    # The overlay bar only moves if the route says so: the Stream Deck key hits
    # this route, not actions_engine.goal_progress, so without this frame the
    # database changed and the overlay never did.
    await _broadcast(
        "goal_updated",
        stream,
        goal_key=res["goal_key"],
        current=res["current"],
        target=res["target"],
        progress_percent=res["progress_percent"],
    )
    return res


# -------------------------------------------------------------
# Reset / settle controls (Stream Deck keys)
#
# Each handler mutates the real engine and then broadcasts the frame its
# overlay widget listens for, so a key press is visible on air, not only in
# backend memory.
# -------------------------------------------------------------

class GoalResetRequest(BaseModel):
    kind: str = "all"  # gift | like | follow | heartme | all


class AuctionExtendRequest(BaseModel):
    seconds: float = Field(default=30.0, gt=0, le=3600)


async def _broadcast(frame: str, stream_id: str, **extra) -> Dict[str, Any]:
    # Every frame built here belongs to one stream's gamification state. The
    # overlay client ignores the field only when it is absent, so a frame for
    # stream B used to act on stream A's widget.
    payload = {"type": frame, "event_type": frame, "stream_id": stream_id, **extra}
    await event_bus.broadcast(payload)
    return payload


@router.post("/goals/reset", dependencies=[Depends(require_admin)])
async def reset_goal(req: GoalResetRequest, stream: str = Query("default")):
    res = get_goal_manager(stream).reset_goal(req.kind)
    if not res.get("success"):
        raise HTTPException(status_code=400, detail=res)
    await _broadcast("goal_reset", stream, kind=res["kind"], reset=res["reset"], goals=res["goals"])
    return {"status": "success", "broadcast": "goal_reset", "result": res}


@router.post("/wheel/reset", dependencies=[Depends(require_admin)])
async def reset_wheel(stream: str = Query("default")):
    res = get_wheel_of_actions(stream).reset()
    await _broadcast("wheel_reset", stream, slice_count=res["slice_count"])
    return {"status": "success", "broadcast": "wheel_reset", "result": res}


@router.post("/auction/cancel", dependencies=[Depends(require_admin)])
async def cancel_auction(stream: str = Query("default")):
    res = get_auction_engine(stream).cancel()
    await _broadcast("auction_cancel", stream, item_name=res.get("item_name"), cancelled=res.get("cancelled"))
    # auction.html also understands the shared auction_toggle frame; send both so
    # neither overlay generation is left blind.
    await _broadcast("auction_toggle", stream, action="cancel", item_name=res.get("item_name"))
    return {"status": "success", "broadcast": "auction_cancel", "result": res}


@router.post("/auction/close", dependencies=[Depends(require_admin)])
async def close_auction(stream: str = Query("default")):
    """Force-close: settle the auction now instead of waiting for the clock."""
    res = get_auction_engine(stream).force_close()
    await _broadcast(
        "auction_settle",
        stream,
        item_name=res.get("item_name"),
        winner=res.get("winner"),
        settled=res.get("settled"),
    )
    return {"status": "success", "broadcast": "auction_settle", "result": res}


@router.post("/auction/extend", dependencies=[Depends(require_admin)])
async def extend_auction(req: AuctionExtendRequest, stream: str = Query("default")):
    res = get_auction_engine(stream).extend(req.seconds)
    if not res.get("success"):
        raise HTTPException(status_code=400, detail=res)
    await _broadcast(
        "auction_extend",
        stream,
        seconds=res["extended_by_s"],
        end_time=res["end_time"],
        time_remaining_s=res["time_remaining_s"],
    )
    await _broadcast("auction_toggle", stream, action="extend", seconds=res["extended_by_s"])
    return {"status": "success", "broadcast": "auction_extend", "result": res}


@router.post("/throne/crown", dependencies=[Depends(require_admin)])
async def crown_throne(stream: str = Query("default")):
    res = get_throne_engine(stream).crown_current()
    if not res.get("success"):
        raise HTTPException(status_code=400, detail=res)
    await _broadcast(
        "throne_crown",
        stream,
        king_username=res.get("king_username"),
        diamonds=res.get("diamonds"),
    )
    return {"status": "success", "broadcast": "throne_crown", "result": res}
