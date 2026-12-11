"""The tenant boundary at the event bus.

The leak this closes: ``register_ws`` used to take no identity and
``_dispatch_event`` sent every event to every socket, so scoping was a
client-side predicate in ``overlay-client.js`` and any socket could read every
stream. These tests drive the bus with fake sockets and assert on the raw frames
each one received -- no browser, no frontend filter.
"""

from __future__ import annotations

import asyncio
import json
import time
from contextlib import closing

import pytest
from fastapi.testclient import TestClient
from starlette.websockets import WebSocketDisconnect

from backend.app import config, event_bus as event_bus_module, scoping, streamaccess
from backend.app.db import get_connection
from backend.app.event_bus import EventBus
from backend.app.main import app
from backend.app.models import TikTokEvent
from backend.app.scoping import ALL, NONE, Scope, for_stream


class Recorder:
    """A stand-in WebSocket that keeps every frame it was sent."""

    def __init__(self) -> None:
        self.frames: list[dict] = []

    async def send_text(self, payload: str) -> None:
        self.frames.append(json.loads(payload))


def _chat(stream_id: str) -> TikTokEvent:
    return TikTokEvent(event_type="chat", username="viewer", stream_id=stream_id)


def _run(coro):
    return asyncio.new_event_loop().run_until_complete(coro)


# --- Bus-level isolation ------------------------------------------------------


def test_stream_a_event_never_reaches_stream_b_socket():
    async def scenario():
        bus = EventBus()
        a, b = Recorder(), Recorder()
        await bus.register_ws(a, scope=for_stream("a"))
        await bus.register_ws(b, scope=for_stream("b"))

        await bus.publish(_chat("a"))
        return a, b

    a, b = _run(scenario())
    assert [f["stream_id"] for f in a.frames] == ["a"]
    assert b.frames == []  # the raw frame never arrives


def test_control_frame_reaches_every_scoped_socket():
    async def scenario():
        bus = EventBus()
        a, b = Recorder(), Recorder()
        await bus.register_ws(a, scope=for_stream("a"))
        await bus.register_ws(b, scope=for_stream("b"))
        await bus.broadcast({"type": "overlay_visibility", "visible": True})
        return a, b

    a, b = _run(scenario())
    assert a.frames == [{"type": "overlay_visibility", "visible": True}]
    assert b.frames == [{"type": "overlay_visibility", "visible": True}]


def test_all_scope_socket_still_sees_every_stream():
    async def scenario():
        bus = EventBus()
        viewer, stream_scoped = Recorder(), Recorder()
        await bus.register_ws(viewer)  # default scope
        await bus.register_ws(stream_scoped, scope=for_stream("a"))
        await bus.publish(_chat("a"))
        await bus.publish(_chat("b"))
        return viewer, stream_scoped

    viewer, stream_scoped = _run(scenario())
    assert [f["stream_id"] for f in viewer.frames] == ["a", "b"]
    assert [f["stream_id"] for f in stream_scoped.frames] == ["a"]
    assert event_bus_module.event_bus is not None  # module import stayed cheap


def test_broadcast_scoped_targets_one_stream():
    async def scenario():
        bus = EventBus()
        a, b, everything = Recorder(), Recorder(), Recorder()
        await bus.register_ws(a, scope=for_stream("a"))
        await bus.register_ws(b, scope=for_stream("b"))
        await bus.register_ws(everything, scope=ALL)
        await bus.broadcast_scoped({"type": "settings", "stream_id": "a"}, "a")
        return a, b, everything

    a, b, everything = _run(scenario())
    assert len(a.frames) == 1 and len(everything.frames) == 1
    assert b.frames == []


def test_none_scope_receives_nothing():
    async def scenario():
        bus = EventBus()
        nobody = Recorder()
        await bus.register_ws(nobody, scope=NONE)
        await bus.publish(_chat("a"))
        await bus.broadcast({"type": "overlay_visibility"})
        return nobody

    assert _run(scenario()).frames == []


def test_scope_matrix():
    assert ALL.allows("a") and ALL.allows(None)
    assert for_stream("a").allows("a") and for_stream("a").allows(None)
    assert not for_stream("a").allows("b")
    assert not NONE.allows("a") and not NONE.allows(None)
    # None registered scope means ALL, never NONE.
    bus = EventBus()

    async def register_and_check():
        rec = Recorder()
        await bus.register_ws(rec, scope=None)
        return bus.scope_of(rec)

    assert _run(register_and_check()) == ALL
    assert bus.scope_of(object()) == ALL


def test_unregister_removes_the_scope():
    async def scenario():
        bus = EventBus()
        rec = Recorder()
        await bus.register_ws(rec, scope=for_stream("a"))
        await bus.unregister_ws(rec)
        return bus.ws_clients, bus.ws_scopes

    clients, scopes = _run(scenario())
    assert clients == set()
    assert scopes == {}


# --- /ws accept behaviour -----------------------------------------------------


def _seed_stream(stream_id: str, *, code: str | None = None) -> None:
    now = time.time()
    with closing(get_connection()) as conn:
        conn.execute(
            "INSERT OR REPLACE INTO streams "
            "(id, display_name, streamer_handle, enabled, created_at, updated_at, "
            " access_code_hash, code_version) "
            "VALUES (?, ?, ?, 1, ?, ?, ?, ?)",
            (
                stream_id,
                stream_id.title(),
                f"{stream_id}-handle",
                now,
                now,
                streamaccess.hash_code(code) if code else None,
                1 if code else 0,
            ),
        )
        conn.commit()


@pytest.fixture
def flag_off(monkeypatch):
    monkeypatch.setattr(config, "TIKBOX_WS_REQUIRE_SCOPE", False)
    return False


def test_ws_with_flag_off_still_accepts_and_answers_ping(flag_off):
    """Byte-identical to today: open socket, ping/pong, registered as ALL."""
    with TestClient(app) as client:
        with client.websocket_connect("/ws") as ws:
            ws.send_text(json.dumps({"type": "ping"}))
            assert ws.receive_json() == {"type": "pong"}
            assert event_bus_module.event_bus.ws_clients
            scopes = list(event_bus_module.event_bus.ws_scopes.values())
            assert scopes and all(scope == ALL for scope in scopes)
        # Closing unregisters, as before.
    assert not event_bus_module.event_bus.ws_clients


def test_ws_with_flag_on_refuses_without_credential(monkeypatch):
    monkeypatch.setattr(config, "TIKBOX_WS_REQUIRE_SCOPE", True)
    with TestClient(app) as client:
        with pytest.raises((WebSocketDisconnect, ConnectionError)):
            with client.websocket_connect("/ws") as ws:
                ws.receive_json()
    assert not event_bus_module.event_bus.ws_clients


def test_ws_with_flag_on_registers_the_credential_scope(monkeypatch):
    monkeypatch.setattr(config, "TIKBOX_WS_REQUIRE_SCOPE", True)
    monkeypatch.setattr(config, "TIKBOX_STREAMCODE_SECRET", "e" * 64)
    _seed_stream("ws-scoped", code="letmein")
    token = streamaccess.mint_code_session("ws-scoped", 1)

    with TestClient(app) as client:
        client.cookies.set(streamaccess.COOKIE_NAME, token)
        with client.websocket_connect("/ws"):
            scopes = list(event_bus_module.event_bus.ws_scopes.values())
            assert scopes == [for_stream("ws-scoped")]


def test_resolve_scope_reads_only_server_state(monkeypatch):
    """No cookie, no key -> NONE; a bogus cookie -> NONE; overlay key only on overlay."""
    monkeypatch.setattr(config, "TIKBOX_STREAMCODE_SECRET", "f" * 64)
    _seed_stream("scope-a", code="secret")

    class Req:
        def __init__(self, cookies=None, headers=None, query=None):
            self.cookies = cookies or {}
            self.headers = headers or {}
            self.query_params = query or {}

    assert scoping.resolve_scope(Req()) == NONE
    assert scoping.resolve_scope(Req(cookies={streamaccess.COOKIE_NAME: "a|1|1|bad"})) == NONE

    good = streamaccess.mint_code_session("scope-a", 1)
    assert scoping.resolve_scope(Req(cookies={streamaccess.COOKIE_NAME: good})) == for_stream("scope-a")

    key = streamaccess.mint_overlay_key("scope-a")
    assert scoping.resolve_scope(Req(query={"key": key}), purpose=scoping.PURPOSE_APP) == NONE
    assert (
        scoping.resolve_scope(Req(query={"key": key}), purpose=scoping.PURPOSE_OVERLAY)
        == for_stream("scope-a")
    )


def test_apply_never_silently_falls_back():
    assert scoping.apply(ALL, "b") == "b"
    assert scoping.apply(for_stream("a"), None) == "a"
    assert scoping.apply(for_stream("a"), "a") == "a"
    with pytest.raises(Exception) as excinfo:
        scoping.apply(for_stream("a"), "b")
    assert getattr(excinfo.value, "status_code", None) == 403
    assert scoping.apply(NONE, "a") is None


def test_apply_all_defaults_to_first_enabled_stream():
    with closing(get_connection()) as conn:
        row = conn.execute(
            "SELECT id FROM streams WHERE enabled = 1 ORDER BY sort_order, id LIMIT 1"
        ).fetchone()
    assert scoping.apply(ALL, None) == row["id"]


def test_scope_allows_control_frames_only_for_real_scopes():
    assert Scope("stream", "a").allows(None)
    assert not Scope("none").allows(None)
