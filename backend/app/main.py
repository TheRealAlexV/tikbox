import asyncio
import logging
import json
from contextlib import asynccontextmanager
from fastapi import FastAPI, WebSocket, WebSocketDisconnect, status
from fastapi.middleware.cors import CORSMiddleware

from fastapi.staticfiles import StaticFiles
from pathlib import Path
from .config import (
    HTTP_PORT,
    WS_PORT,
    CORS_ORIGINS,
    SONG_TICKER_ENABLED,
    warn_if_auth_tokens_missing,
)
from .auth import bearer_token, verify_ingest_token
from .db import init_db
from .event_bus import event_bus
from .ingest_monitor import ingest_monitor
from .livebox.song_ticker import SongTickerPoller
from .models import TikTokEvent
from .routers import (
    health,
    events,
    simulator,
    auth,
    points,
    actions,
    overlay,
    tts,
    jockeybox,
    homeassistant,
    alerts,
    ingest,
)

BASE_DIR = Path(__file__).resolve().parent.parent.parent
FRONTEND_DIR = BASE_DIR / "frontend"

logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(name)s: %(message)s")
logger = logging.getLogger("tikbox.main")

song_ticker = SongTickerPoller()

@asynccontextmanager
async def lifespan(app: FastAPI):
    # Initialize DB schema
    init_db()
    # Auth tokens are required in production; warn loudly and fail closed if unset.
    warn_if_auth_tokens_missing(logger)
    if SONG_TICKER_ENABLED:
        song_ticker.start()
        logger.info("Song ticker poller started.")
    logger.info("TikBox backend startup complete.")
    try:
        yield
    finally:
        if SONG_TICKER_ENABLED:
            await song_ticker.stop()
            logger.info("Song ticker poller stopped.")
        logger.info("TikBox backend shutting down.")

app = FastAPI(
    title="TikBox Backend API",
    version="1.0.0",
    lifespan=lifespan
)

app.add_middleware(
    CORSMiddleware,
    allow_origins=CORS_ORIGINS,
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

# Register routers
app.include_router(health.router)
app.include_router(events.router)
app.include_router(simulator.router)
app.include_router(auth.router)
app.include_router(points.router)
app.include_router(actions.router)
app.include_router(overlay.router)
app.include_router(tts.router)
app.include_router(tts.legacy_router)
app.include_router(jockeybox.router)
app.include_router(homeassistant.router)
app.include_router(alerts.router)
app.include_router(ingest.router)

# Mount static overlays files
if (FRONTEND_DIR / "overlays").exists():
    app.mount("/overlays", StaticFiles(directory=str(FRONTEND_DIR / "overlays"), html=True), name="overlays")


# WebSocket endpoint for real-time live events and ingestion
@app.websocket("/ws")
@app.websocket("/events/ws")
@app.websocket("/overlay/ws")
async def websocket_endpoint(websocket: WebSocket):
    await websocket.accept()
    await event_bus.register_ws(websocket)
    try:
        while True:
            data = await websocket.receive_text()
            try:
                # Handle client messages or heartbeat
                payload = json.loads(data)
                frame_type = payload.get("type")
                if frame_type == "ping":
                    await websocket.send_text(json.dumps({"type": "pong"}))
                else:
                    # Control keys go through REST now; log so a future dead key
                    # is visible instead of being silently swallowed.
                    logger.warning(
                        f"Ignoring unknown frame on /ws: type={frame_type!r} payload={payload}"
                    )
            except json.JSONDecodeError:
                logger.warning(f"Ignoring non-JSON frame on /ws: {data[:120]!r}")
    except WebSocketDisconnect:
        await event_bus.unregister_ws(websocket)
    except Exception as e:
        logger.error(f"WebSocket error: {e}")
        await event_bus.unregister_ws(websocket)

@app.websocket("/ingest")
async def websocket_ingest(websocket: WebSocket):
    """Ingest endpoint receiving normalized events from Node.js TikTok connector.

    Authenticated by ``Authorization: Bearer <TIKBOX_INGEST_TOKEN>`` on the
    handshake. This endpoint lets an attacker forge gifts/points/scene switches,
    so the check happens BEFORE the connection is accepted. The query string is
    not read for auth: a token in the URL is written to every access log, which
    is the leak this header removes.
    """
    token = bearer_token(websocket.headers.get("authorization"))
    if not verify_ingest_token(token):
        # Reject before accept: closes the handshake, never registers the socket.
        await websocket.close(code=status.WS_1008_POLICY_VIOLATION)
        return
    await websocket.accept()
    ingest_monitor.on_connect(websocket.query_params.get("streamer"))
    logger.info("Ingest connector connected via WebSocket.")
    try:
        while True:
            text = await websocket.receive_text()
            try:
                data = json.loads(text)
                event = TikTokEvent(**data)
                simulator.record_event_in_db(event)
                ingest_monitor.on_event()
                await event_bus.publish(event)
            except Exception as e:
                logger.error(f"Error parsing ingested event: {e}")
    except WebSocketDisconnect:
        ingest_monitor.on_disconnect()
        logger.info("Ingest connector disconnected.")
    except Exception as e:
        ingest_monitor.on_disconnect()
        logger.error(f"Ingest WebSocket error: {e}")
