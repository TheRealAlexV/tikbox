from fastapi import APIRouter
import time
from ..models import LiveBoxHealthResponse

router = APIRouter()
START_TIME = time.time()

@router.get("/healthz", response_model=LiveBoxHealthResponse)
async def healthz():
    uptime = time.time() - START_TIME
    return LiveBoxHealthResponse(
        app="TikBox",
        version="1.0.0",
        protocol=1,
        state="running",
        uptime_s=round(uptime, 2)
    )
