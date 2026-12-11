import asyncio
import logging
import json
from contextlib import asynccontextmanager
from fastapi import FastAPI, WebSocket, WebSocketDisconnect, status
from fastapi.middleware.cors import CORSMiddleware
from pydantic import ValidationError

from . import config
from . import scoping
from . import translate as translate_engine
from .config import (
    HTTP_PORT,
    WS_PORT,
    CORS_ORIGINS,
    SONG_TICKER_ENABLED,
    warn_if_auth_tokens_missing,
)
from .auth import bearer_token, verify_ingest_token
from .db import init_db, record_viewers_in_db, record_arrival_in_db
from .event_bus import event_bus
from .ingest_monitor import ingest_monitor
from .ingest_guard import dropped_frame_guard
from .livebox.song_ticker import SongTickerPoller
from .models import TikTokEvent
from .actions_engine import actions_engine
from .routers import (
    health,
    events,
    euler,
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
    index,
    settings,
    streams,
    admin_nav,
    stream,
    exports,
    translate,
    gifts,
)

logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(name)s: %(message)s")
logger = logging.getLogger("tikbox.main")

song_ticker = SongTickerPoller()


async def _dispatch_to_actions_engine(event: TikTokEvent) -> None:
    """Hand every published event to the gamification/trigger engine.

    The payload matches the shape ``ActionsEngine.process_tiktok_event`` is
    called with in ``tests/test_gamification.py``: event fields at the top
    level, with the event's ``data`` body spread over them. Registered once, on
    the bus the ``/ingest`` socket publishes to.
    """
    payload = {
        "user_id": event.user_id or event.username,
        "username": event.username,
        "display_name": event.display_name or event.username,
        "is_simulated": event.is_simulated,
        **event.data,
        # Last, so the envelope's stream always wins: the engine scopes points by
        # payload["stream_id"], and without this every live event credited
        # "default". The event body may carry its own copy; the envelope is truth.
        "stream_id": event.stream_id,
    }
    await actions_engine.process_tiktok_event(event.event_type, payload)


event_bus.register_callback(_dispatch_to_actions_engine)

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
        await translate_engine.close_session()
        logger.info("TikBox backend shutting down.")

def _docs_urls() -> dict:
    """Docs and the schema are a local development convenience, not a public page.

    On a public host ``/openapi.json`` hands out the whole route map -- every
    mutating route and the shape of the auth gate with it -- so non-development
    boxes switch all three off and let them 404, and a box with no ``TIKBOX_ENV``
    at all counts as non-development (fail closed; see ``config.DOCS_ENABLED``).

    The flag is read from ``config`` here, never bound at import: ``app =
    create_app()`` below runs at import, so a module-level copy would be frozen
    before a test could patch it. Reading ``config.DOCS_ENABLED`` at call time
    keeps one source of truth and lets a test build both modes from the same
    factory.
    """
    if not config.DOCS_ENABLED:
        return {"docs_url": None, "redoc_url": None, "openapi_url": None}
    return {}

def create_app() -> FastAPI:
    """Build the application: routers, overlay files and the socket handlers."""
    application = FastAPI(
        title="TikBox Backend API",
        version="1.0.0",
        lifespan=lifespan,
        **_docs_urls(),
    )

    application.add_middleware(
        CORSMiddleware,
        allow_origins=CORS_ORIGINS,
        allow_credentials=True,
        allow_methods=["*"],
        allow_headers=["*"],
    )

    # Register routers
    application.include_router(index.router)  # front door at "/" - operator index
    application.include_router(admin_nav.router)  # GET /admin-nav, the nav's source of truth
    application.include_router(health.router)
    application.include_router(events.router)
    application.include_router(events.page_router)  # operator event log at /events
    application.include_router(euler.router)  # /api/euler/*, operator-only
    application.include_router(simulator.router)
    application.include_router(auth.router)
    application.include_router(points.router)
    application.include_router(actions.router)
    application.include_router(overlay.router)
    application.include_router(tts.router)
    application.include_router(tts.legacy_router)
    application.include_router(jockeybox.router)
    application.include_router(homeassistant.router)
    application.include_router(alerts.router)
    application.include_router(ingest.router)
    application.include_router(settings.router)
    application.include_router(streams.router)
    application.include_router(stream.page_router)  # streamer page at /stream
    application.include_router(stream.api_router)  # /api/my/*, principal-scoped
    application.include_router(exports.router)  # /api/events/export, /api/revenue
    application.include_router(gifts.router)  # /api/gifts/*, gift accounting
    application.include_router(translate.router)  # /api/translate, /api/translate/languages

    # Overlay pages and their assets have exactly one path: the overlay router.
    # There is deliberately no StaticFiles mount here -- a mount served every
    # file in frontend/overlays/ regardless of suffix (and every subdirectory),
    # which is the hole the ASSET_SUFFIXES allowlist in render_overlay closed on
    # the dynamic route only. One rule, one place: is_servable_overlay_file().

    # WebSocket endpoint for real-time live events and ingestion
    @application.websocket("/ws")
    @application.websocket("/events/ws")
    @application.websocket("/overlay/ws")
    async def websocket_endpoint(websocket: WebSocket):
        # Tenancy foundation: enforcement is OFF by default so nothing a caller
        # does today starts failing. With TIKBOX_WS_REQUIRE_SCOPE unset, /ws
        # accepts every socket and registers it as Scope.ALL -- byte-identical
        # to the pre-tenancy broadcast. With it on, a socket that presents no
        # server-verifiable credential is refused before accept().
        #
        # ``/events/ws`` is the log page's own socket, and it has its own switch
        # for the same reason the HTTP log routes do: the page is exempt from the
        # edge Google gate, so the app must refuse an anonymous socket even when
        # keyless overlays (``/ws``) are still an accepted posture.
        path = websocket.url.path.rstrip("/")
        events_socket = path.endswith("/events/ws")
        require_scope = bool(
            config.TIKBOX_WS_REQUIRE_SCOPE
            or (events_socket and config.events_require_session())
        )
        scope = scoping.ALL
        if require_scope:
            purpose = (
                scoping.PURPOSE_OVERLAY
                if path.endswith("/overlay/ws")
                else scoping.PURPOSE_APP
            )
            scope = scoping.resolve_scope(websocket, purpose=purpose)
            if scope.is_none():
                logger.warning(
                    "WebSocket refused: scope enforcement is on for %s and the "
                    "upgrade presented no valid stream credential",
                    path,
                )
                await websocket.close(code=status.WS_1008_POLICY_VIOLATION)
                return
        await websocket.accept()
        await event_bus.register_ws(websocket, scope=scope)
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

    @application.websocket("/ingest")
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
                except json.JSONDecodeError as exc:
                    # Rejected before anything touches the database.
                    dropped_frame_guard.record(exc)
                    continue

                # Status frames and event parsing share one guard so a malformed
                # status report cannot take the socket down, but only an event
                # frame that fails validation is counted as a dropped event.
                try:
                    # The daemon reports per-stream connection state on this
                    # same socket; it is not an event and must never reach
                    # TikTokEvent (a status frame is not a gift).
                    if isinstance(data, dict) and data.get("type") == "stream_status":
                        ingest.stream_status.apply_report(data.get("streams"))
                        continue
                    # The live viewer count also rides this socket but is not an
                    # event: it is one row per stream in stream_viewers, and it
                    # is broadcast on /ws so the page updates without polling.
                    if isinstance(data, dict) and data.get("type") == "viewers":
                        try:
                            row = record_viewers_in_db(data)
                        except Exception as exc:
                            # A bad frame or a locked database must not close the
                            # ingest socket: every other stream shares it.
                            logger.error(f"Could not record viewers frame: {exc}")
                            continue
                        if row is not None:
                            ingest_monitor.on_event()
                            await event_bus.broadcast(
                                {
                                    "type": "viewers",
                                    "stream_id": data.get("stream_id") or "default",
                                    "count": row["viewers"],
                                    "peak": row["peak"],
                                    "total_users": row["total_users"],
                                    "anonymous": row["anonymous"],
                                    "updated_at": row["updated_at"],
                                }
                            )
                        continue
                    # Arrival sources (member frames) are durable but are not
                    # events: the row goes to stream_arrivals and is deliberately
                    # NOT broadcast on /ws, because at room-enter rate it would
                    # spam every overlay connected to the socket. Handled before
                    # event validation so an `arrival` frame can never be
                    # mistaken for a malformed event.
                    if isinstance(data, dict) and data.get("type") == "arrival":
                        try:
                            if record_arrival_in_db(data):
                                ingest_monitor.on_event()
                        except Exception as exc:
                            # A locked database or a bad frame must not close the
                            # ingest socket: every other stream shares it.
                            logger.error(f"Could not record arrival frame: {exc}")
                        continue
                    # Parsing is the first operation that reads the frame's
                    # fields and it runs before any write, so a rejection here
                    # leaves nothing half-processed and one count is exact.
                    event = TikTokEvent.model_validate(data)
                except ValidationError as exc:
                    dropped_frame_guard.record(exc)
                    continue
                except Exception as exc:  # noqa: BLE001 - status apply_report
                    logger.error(f"Error applying ingest status frame: {exc}")
                    continue

                try:
                    simulator.record_event_in_db(event)
                    ingest_monitor.on_event()
                    ingest.stream_status.on_event(event.stream_id)
                    await event_bus.publish(event)
                except Exception as e:
                    # Deliberately not counted as dropped: record_event_in_db
                    # commits before the later steps run, so the event and its
                    # counters are already written when this fails.
                    logger.error(f"Error processing ingested event: {e}")
        except WebSocketDisconnect:
            ingest_monitor.on_disconnect()
            logger.info("Ingest connector disconnected.")
        except Exception as e:
            ingest_monitor.on_disconnect()
            logger.error(f"Ingest WebSocket error: {e}")

    return application


app = create_app()
