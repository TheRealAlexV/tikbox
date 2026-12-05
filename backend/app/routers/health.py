from fastapi import APIRouter
import time
from ..actions_engine import actions_engine
from ..ingest_guard import dropped_frame_guard
from ..models import LiveBoxHealthResponse

router = APIRouter()
START_TIME = time.time()


def _unpriced_gift_events() -> int:
    """Read the engine's session counter without ever failing health.

    The engine is an application singleton, but a counter is not a reason to
    take /healthz down: an absent or half-initialised engine reads as 0, the
    same way every other field degrades to a neutral placeholder.
    """
    try:
        return max(0, int(getattr(actions_engine, "unpriced_gifts", 0) or 0))
    except Exception:  # noqa: BLE001 - health answers even if the counter is broken
        return 0


def _dropped_ingest_frames() -> int:
    """Ingest rejections, same never-fail-health rule as the gift counter."""
    try:
        return max(0, int(dropped_frame_guard.dropped_frames or 0))
    except Exception:  # noqa: BLE001 - health answers even if the counter is broken
        return 0


@router.get("/healthz", response_model=LiveBoxHealthResponse)
async def healthz():
    uptime = time.time() - START_TIME
    return LiveBoxHealthResponse(
        app="TikBox",
        version="1.0.0",
        protocol=1,
        state="running",
        uptime_s=round(uptime, 2),
        unpriced_gift_events=_unpriced_gift_events(),
        dropped_ingest_frames=_dropped_ingest_frames(),
    )
