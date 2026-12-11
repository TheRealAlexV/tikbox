"""Broadcast target proof: every frame an operator route emits is handled.

The route list is read from the FastAPI app itself, never from a literal list.
That is the whole point: the previous version drove a hand-picked set of routes,
so ``POST /api/points/season/reset`` was never called and its frame could have
no overlay handler while the test stayed green. Enumerating from the app means a
newly added broadcasting route is exercised the moment it is registered.

For each mutating route a minimal *valid* body is synthesised from the route's
Pydantic request model. ``BODY_OVERRIDES`` only fills in bodies whose defaults
are deliberately inert (a destructive route that refuses without an explicit
``confirm``), and ``PREREQUISITES`` only seeds engine state a route needs
(an active auction, a throne holder). Neither is a route allowlist.

Frames are captured the way an overlay actually receives them: a recorder is
registered as a WebSocket client on ``event_bus``, so both the ``broadcast``
path (control frames) and the ``publish`` path (simulated TikTok events) are
observed.

``FIRE_AND_FORGET`` is the only set of types allowed to have no browser
handler; each entry names its real, non-browser consumer.
"""

import inspect
import json
import pathlib
import re
import sqlite3
import sys
import typing

import pytest
from fastapi.routing import APIRoute
from fastapi.testclient import TestClient

from backend.app import db as db_module
from backend.app.db import init_db
from backend.app.event_bus import event_bus
from backend.app.gamification import auction_engine, throne_engine
from backend.app.main import app

OVERLAYS = pathlib.Path(__file__).resolve().parents[2] / "frontend" / "overlays"
MUTATING_METHODS = {"POST", "PUT", "PATCH", "DELETE"}

#: Types with no browser-overlay consumer. Deliberate, not "make the test pass".
FIRE_AND_FORGET = {
    # The scene switch is consumed by the OBS side (obs_client), never a widget.
    "obs_scene_switch",
    # Audio ducking is driven by the audio pipeline, not a browser page.
    "ducking_signal",
    "audio_ducking",
    # Direct reply to a client "ping" on the socket; never broadcast.
    "pong",
}


# ---------------------------------------------------------------------------
# Enumeration: the app is the source of truth.
# ---------------------------------------------------------------------------

def _iter_api_routes(routes):
    """Yield every APIRoute, recursing into included routers.

    This FastAPI version keeps ``include_router`` results as nested
    ``_IncludedRouter`` objects instead of flattening them, so a flat scan of
    ``app.routes`` would see zero APIRoutes and make every assertion vacuous.
    Same recursion as ``test_auth.py``; deliberately not a second invention.
    """
    for route in routes:
        if isinstance(route, APIRoute):
            yield route
            continue
        nested = getattr(route, "original_router", None)
        if nested is not None:
            yield from _iter_api_routes(nested.routes)
            continue
        sub = getattr(route, "routes", None)
        if sub:
            yield from _iter_api_routes(sub)


def _mutating_routes():
    """(method, path, endpoint) for every mutating APIRoute on the app."""
    return [
        (method, route.path, route.endpoint)
        for route in _iter_api_routes(app.routes)
        for method in sorted(route.methods & MUTATING_METHODS)
    ]


def _handled_types() -> set[str]:
    types: set[str] = set()
    for page in OVERLAYS.glob("*.html"):
        types.update(re.findall(r"client\.on\('([a-z_]+)'", page.read_text(encoding="utf-8")))
    # Cross-widget handlers (volume, mute, overlay visibility) live in the shared
    # library every overlay loads, so it is a real browser consumer too.
    shared = OVERLAYS / "overlay-client.js"
    if shared.exists():
        types.update(
            re.findall(r"\.on\('([a-z_]+)'", shared.read_text(encoding="utf-8"))
        )
    return types


# ---------------------------------------------------------------------------
# Minimal valid request bodies, synthesised from the Pydantic model.
# ---------------------------------------------------------------------------

#: Required-field values by name. A value that is merely "some string" either
#: fails validation (422) or is refused (400) and never reaches the broadcast.
NAME_VALUES = {
    "user_id": "proof_user",
    "username": "proof_user",
    "display_name": "Proof User",
    "item_name": "Proof Item",
    "query": "proof query",
    "text": "proof text",
    "pattern": "proofword",
    "voice": "piper_en",
    "token": "proof-token-not-a-real-secret",
    "reward_id": "reward_proof",
    "action_type": "alert",      # a real, non-network action type
    "goal_key": "follow_goal",   # a key goal_manager already owns
    "domain": "light",
    "service": "turn_on",
    "entity_id": "light.proof",
}

#: Bodies whose model defaults are deliberately inert. Keep this tiny and
#: justified: these routes are *supposed* to do nothing until asked properly.
BODY_OVERRIDES = {
    # The default is confirm=False, a guard against accidental destruction.
    # Driving it with the real intent is the only way this route emits
    # ``points_season_reset`` -- the exact frame the old test never saw.
    "/api/points/season/reset": {"confirm": True},
    # The default preset is a streak combo, which ``event_bus.publish`` debounces
    # onto a timer that fires after the test's loop has closed. A non-streak
    # preset exercises the same publish path deterministically.
    "/api/simulator/events/batch": {"preset": "follow", "count": 1},
    # ``routers/translate.py`` imports ``annotations`` from ``__future__``, so
    # its body annotation is the string "TranslateRequest", not a Pydantic
    # model; the body cannot be synthesised from fields and is spelled out.
    "/api/translate": {"texts": ["hola"], "target": "en"},
}


#: Required *query* parameters that are not part of the JSON body.
QUERY_OVERRIDES = {
    "/api/jockeybox/{song_id}/status": {"status": "pending"},
}


def _unwrap(annotation):
    origin = typing.get_origin(annotation)
    if origin is typing.Union:
        args = [a for a in typing.get_args(annotation) if a is not type(None)]
        return args[0] if args else annotation
    return annotation


def _field_value(name, annotation):
    if name in NAME_VALUES:
        return NAME_VALUES[name]
    annotation = _unwrap(annotation)
    if annotation is str:
        return "proof"
    if annotation is bool:
        return True
    if annotation is int:
        return 10
    if annotation is float:
        return 30.0
    if annotation is dict:
        return {}
    if annotation is list:
        return []
    return None


def _request_model(endpoint):
    for param in inspect.signature(endpoint).parameters.values():
        if hasattr(param.annotation, "model_fields"):
            return param.annotation
    return None


def _body_for(path, endpoint):
    if path in BODY_OVERRIDES:
        return BODY_OVERRIDES[path]
    model = _request_model(endpoint)
    if model is None:
        return None
    body = {}
    for name, field in model.model_fields.items():
        if field.is_required():
            body[name] = _field_value(name, field.annotation)
    return body


def _concrete(path: str) -> str:
    """Replace ``{param}`` placeholders with the seeded user id."""
    return re.sub(r"\{user_id\}", "proof_user", path)


# ---------------------------------------------------------------------------
# Isolation: a throwaway database, and engine state a route may require.
# ---------------------------------------------------------------------------

@pytest.fixture
def isolated_db(tmp_path, monkeypatch):
    """Point every module that imported ``get_connection`` at a tmp database."""
    db_file = tmp_path / "broadcast.db"
    init_db(str(db_file))
    with sqlite3.connect(str(db_file)) as conn:
        conn.execute(
            "INSERT OR REPLACE INTO user_points "
            "(user_id, username, display_name, points, total_diamonds_gifted, last_seen) "
            "VALUES ('proof_user', 'proof_user', 'Proof User', 500, 0, 0)"
        )

    real = db_module.get_connection

    def connect(*_args, **_kwargs):
        return real(str(db_file))

    # Routers and engines each did ``from ..db import get_connection``, so they
    # hold their own reference; patch every loaded copy or writes leak through.
    for module in list(sys.modules.values()):
        if getattr(module, "get_connection", None) is real:
            monkeypatch.setattr(module, "get_connection", connect)
    monkeypatch.setattr(db_module, "get_connection", connect)

    # The lifespan calls ``init_db()`` at startup; aim it at the tmp file too.
    import backend.app.main as main_module
    monkeypatch.setattr(main_module, "init_db", lambda: init_db(str(db_file)))
    return db_file


class _OverlayRecorder:
    """A WebSocket client that records the frames an overlay would receive."""

    def __init__(self):
        self.frames: list[dict] = []

    async def send_text(self, text: str) -> None:
        try:
            payload = json.loads(text)
        except json.JSONDecodeError:
            return
        if isinstance(payload, dict):
            self.frames.append(payload)


@pytest.fixture
def client(isolated_db):
    recorder = _OverlayRecorder()
    event_bus.ws_clients.add(recorder)
    try:
        with TestClient(app) as test_client:
            test_client.recorder = recorder
            yield test_client
    finally:
        event_bus.ws_clients.discard(recorder)


@pytest.fixture(autouse=True)
def _clean_engine_state():
    """Routes must not depend on what an earlier parametrised case left behind."""
    try:
        auction_engine.cancel()
    except Exception:
        pass
    yield


# ---------------------------------------------------------------------------
# Prerequisites: only state a route legitimately requires.
# ---------------------------------------------------------------------------

def _start_auction():
    try:
        auction_engine.start_auction("Proof Item", 60)
    except Exception:
        pass


def _claim_throne():
    throne_engine.claim_throne("proof_user", "Proof User", 10)


PREREQUISITES = {
    "/api/actions/auction/bid": _start_auction,
    "/api/actions/auction/close": _start_auction,
    "/api/actions/auction/extend": _start_auction,
    "/api/actions/auction/cancel": _start_auction,
    "/api/actions/throne/crown": _claim_throne,
}


# ---------------------------------------------------------------------------
# Tests
# ---------------------------------------------------------------------------

def test_route_enumeration_finds_mutating_routes():
    # Guard against enumeration silently matching nothing, which would make
    # every assertion below vacuous.
    routes = _mutating_routes()
    assert len(routes) > 20, f"only found {len(routes)} mutating routes"
    assert any(path == "/api/points/season/reset" for _m, path, _e in routes), (
        "season reset is not enumerated; the recursion is broken"
    )


def test_overlay_layer_registers_handlers():
    handled = _handled_types()
    for frame_type in ("follow", "auction_toggle", "clear_overlays", "goal_reset",
                       "points_season_reset", "song_update"):
        assert frame_type in handled, f"{frame_type} has no overlay handler"


def test_every_emitted_frame_type_is_handled(client, jockeybox_session):
    handled = _handled_types()
    recorder = client.recorder

    bad_bodies = []
    server_errors = []
    for method, path, endpoint in _mutating_routes():
        setup = PREREQUISITES.get(path)
        if setup is not None:
            setup()
        response = client.request(
            method,
            _concrete(path),
            json=_body_for(path, endpoint),
            params=QUERY_OVERRIDES.get(path),
        )
        if response.status_code == 422:
            # A 422 means the synthesised body is invalid: a spec gap, not a
            # backend bug. Fail so BODY_OVERRIDES/NAME_VALUES gets fixed.
            bad_bodies.append((method, path, response.text[:200]))
        elif response.status_code >= 500:
            # A deliberately unconfigured dependency is an answer, not a crash:
            # the HA routes return 503 with this exact detail when no token is
            # set, and this harness has no Home Assistant to talk to.
            if response.status_code == 503 and "Home Assistant is not configured" in response.text:
                continue
            server_errors.append((method, path, response.text[:200]))

    assert not bad_bodies, f"no valid body synthesised for: {bad_bodies}"
    assert not server_errors, f"route raised a server error: {server_errors}"

    emitted = {
        frame.get("type") or frame.get("event_type")
        for frame in recorder.frames
        if frame.get("type") or frame.get("event_type")
    }
    unhandled = emitted - handled - FIRE_AND_FORGET
    assert not unhandled, f"frames no widget handles: {sorted(unhandled)}"

    # Non-vacuous: the routes that emit control frames actually ran. In
    # particular ``points_season_reset`` is here because the old hardcoded list
    # never drove its route.
    assert {
        "points_season_reset",
        "follow",
        "goal_reset",
        "auction_toggle",
        "clear_overlays",
        "alerts_mute",
    } <= emitted, f"expected control frames missing from {sorted(emitted)}"
