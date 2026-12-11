"""Regression tests for the five-defect repair pass.

1. plugin WebSocket URL derives from TIKBOX_HTTP and hits /events/ws
2. /api/simulator/events/batch exists and is bounded
3. every Stream Deck control key resolves to a working route
4. legacy blacklist schema migrates in place and rules persist
5. overlay index ws_port matches the served port
"""

import sqlite3

import pytest
from fastapi.testclient import TestClient

from backend.app import config
from backend.app.main import app


@pytest.fixture
def client():
    with TestClient(app) as c:
        yield c


# 2. Simulator batch route -------------------------------------------------

def test_batch_route_creates_bounded_burst(client):
    r = client.post(
        "/api/simulator/events/batch",
        json={"preset": "gift_combo", "count": 3, "interval_ms": 0},
    )
    assert r.status_code == 200
    body = r.json()
    assert body["status"] == "success"
    assert body["created"] == 3
    assert len(body["event_ids"]) == 3


def test_batch_route_rejects_unbounded_count(client):
    r = client.post(
        "/api/simulator/events/batch",
        json={"preset": "gift_combo", "count": 999},
    )
    assert r.status_code == 422


def test_batch_route_rejects_unknown_preset(client):
    r = client.post(
        "/api/simulator/events/batch",
        json={"preset": "does_not_exist", "count": 1, "interval_ms": 0},
    )
    assert r.status_code == 400


# 3. Every plugin control key resolves -------------------------------------

@pytest.mark.parametrize("path,event_type", [
    ("/api/overlay/clear", "clear_overlays"),
    ("/api/overlay/rotator/next", "rotator_next"),
    ("/api/overlay/throne/reset", "throne_reset"),
    ("/api/overlay/wheel/spin", "wheel_spin"),
])
def test_overlay_control_endpoints_broadcast(client, path, event_type):
    r = client.post(path)
    assert r.status_code == 200, f"{path} -> {r.status_code}"
    assert r.json()["broadcast"] == event_type


def test_overlay_timer_and_auction_control(client):
    r = client.post("/api/overlay/timer/extend", json={"action": "add", "seconds": 30})
    assert r.status_code == 200
    assert r.json()["payload"]["seconds"] == 30

    r = client.post("/api/overlay/auction/toggle", json={"action": "off"})
    assert r.status_code == 200
    assert r.json()["payload"]["action"] == "off"


def test_stream_deck_non_ws_keys_resolve(client, jockeybox_session):
    """Every REST endpoint called by plugin/app.js must answer (not 404).

    This only proves the route resolves. What the JockeyBox keys *forward* is
    asserted by the tests below, because the route turns a transport failure
    into a 200 and a status-code assertion therefore proves neither branch.
    """
    calls = [
        ("/api/tts/mute", {"muted": True}),
        ("/api/tts/skip", None),
        ("/api/simulator/events/batch",
         {"preset": "gift_combo", "count": 1, "interval_ms": 0}),
        ("/api/overlay/clear", None),
        ("/api/overlay/timer/extend", {"action": "add", "seconds": 60}),
        ("/api/overlay/wheel/spin", None),
        ("/api/overlay/throne/reset", None),
        ("/api/overlay/auction/toggle", {"action": "on"}),
        ("/api/overlay/rotator/next", None),
        ("/api/jockeybox/skip", None),
        ("/api/jockeybox/toggle-pause", None),
        ("/api/homeassistant/toggle", {"entity_id": "switch.stream_plug"}),
    ]
    for path, body in calls:
        r = client.post(path) if body is None else client.post(path, json=body)
        if r.status_code == 503 and "Home Assistant is not configured" in r.text:
            # The HA keys resolve to a real route that refuses when no token is
            # configured. That is the honest answer; test_homeassistant.py proves
            # the transport boundary with a stubbed session.
            continue
        assert r.status_code == 200, f"{path} -> {r.status_code}: {r.text[:120]}"


def test_skip_forwards_stop_all(client, jockeybox_session):
    """The skip key must stop JockeyBox playback, not merely answer 200.

    JockeyBox has no skip route, so "skip" is forwarded as the documented
    ``POST /stop-all``.
    """
    r = client.post("/api/jockeybox/skip")
    assert r.status_code == 200
    assert r.json()["jockeybox"] == {"forwarded": True, "jockeybox": {}}
    assert jockeybox_session.calls == [
        ("GET", f"{config.JOCKEYBOX_URL}/cues"),
        ("POST", f"{config.JOCKEYBOX_URL}/stop-all"),
    ]


def test_toggle_pause_forwards_playpause_to_deck_a(client, jockeybox_session):
    """Seed a queued song first: with an empty queue the route takes its idle
    branch, and a test that only ran that branch would pass even if the real
    forward sent the wrong action."""
    from backend.app.db import get_connection

    seeded = client.post(
        "/api/jockeybox/request",
        json={"user_id": "u_toggle", "username": "alex", "query": "toggle test"},
    )
    assert seeded.status_code == 200
    song_id = seeded.json()["id"]
    try:
        r = client.post("/api/jockeybox/toggle-pause")
        assert r.status_code == 200
        body = r.json()
        assert body["status"] == "success"
        # The non-idle branch must report the forward the way ``skip`` and the
        # idle branch do -- under the ``jockeybox`` key -- so a caller can tell
        # a real forward from a silent degradation.
        assert body["jockeybox"]["forwarded"] is True
        assert jockeybox_session.calls[-1] == (
            "POST",
            f"{config.JOCKEYBOX_URL}/transport/a/playpause",
        )
    finally:
        conn = get_connection()
        try:
            conn.execute("DELETE FROM song_requests WHERE id = ?", (song_id,))
            conn.commit()
        finally:
            conn.close()


def test_toggle_pause_reports_degraded_forward_when_jockeybox_is_absent(client, jockeybox_session):
    """The non-idle branch must also report a *failed* forward: the queue still
    updates locally, but the caller learns the deck was never reached."""
    from backend.app.db import get_connection

    seeded = client.post(
        "/api/jockeybox/request",
        json={"user_id": "u_toggle_down", "username": "alex", "query": "toggle down"},
    )
    assert seeded.status_code == 200
    song_id = seeded.json()["id"]
    jockeybox_session.down = True
    try:
        r = client.post("/api/jockeybox/toggle-pause")
        assert r.status_code == 200
        body = r.json()
        assert body["status"] == "success"
        assert body["jockeybox"]["forwarded"] is False
        assert "no JockeyBox answered" in body["jockeybox"]["error"]
    finally:
        conn = get_connection()
        try:
            conn.execute("DELETE FROM song_requests WHERE id = ?", (song_id,))
            conn.commit()
        finally:
            conn.close()


def test_skip_reports_degraded_forward_when_jockeybox_is_absent(client, jockeybox_session):
    """The documented degraded branch: the queue still updates, the forward is
    reported as failed. This is asserted here so the success path above cannot
    be satisfied by a silent no-op."""
    jockeybox_session.down = True
    r = client.post("/api/jockeybox/skip")
    assert r.status_code == 200
    body = r.json()
    assert body["status"] == "success"
    assert body["jockeybox"]["forwarded"] is False
    assert "no JockeyBox answered" in body["jockeybox"]["error"]


def test_ws_ignores_unknown_frame_with_log(client, caplog):
    with caplog.at_level("WARNING"):
        with client.websocket_connect("/events/ws") as ws:
            ws.send_text('{"type": "totally_unknown"}')
            ws.send_text('{"type": "ping"}')
            assert ws.receive_text() == '{"type": "pong"}'
    assert any("Ignoring unknown frame on /ws" in rec.message for rec in caplog.records)


# 4. Blacklist schema migration + persistence ------------------------------

def test_legacy_blacklist_schema_migrates_and_persists(tmp_path):
    db = tmp_path / "legacy.db"
    conn = sqlite3.connect(db)
    conn.execute(
        "CREATE TABLE blacklist (id TEXT PRIMARY KEY, type TEXT NOT NULL, "
        "value TEXT NOT NULL, reason TEXT, created_at REAL NOT NULL)"
    )
    conn.execute(
        "INSERT INTO blacklist (id, type, value, reason, created_at) "
        "VALUES ('legacy-1', 'exact', 'oldword', 'legacy row', 1.0)"
    )
    conn.commit()
    conn.close()

    from backend.app.db import init_db
    init_db(str(db))

    cols = {r[1] for r in sqlite3.connect(db).execute("PRAGMA table_info(blacklist)")}
    assert {"pattern", "action", "exempt_roles"} <= cols

    from backend.app.tts_engine import BlacklistModerator, BlacklistRule

    mod = BlacklistModerator(db_path=str(db))
    assert any(r.pattern == "oldword" for r in mod.rules), "value must migrate into pattern"

    mod.add_rule(BlacklistRule(type="exact", pattern="persistme", action="mask"))
    reloaded = BlacklistModerator(db_path=str(db))
    assert any(r.pattern == "persistme" for r in reloaded.rules), "rule must survive reload"


def test_half_migrated_blacklist_still_rebuilds(tmp_path):
    """A columns-only half-migration (pattern present, value NOT NULL) must heal."""
    db = tmp_path / "half.db"
    conn = sqlite3.connect(db)
    conn.execute(
        "CREATE TABLE blacklist (id TEXT PRIMARY KEY, type TEXT NOT NULL, "
        "value TEXT NOT NULL, reason TEXT, created_at REAL NOT NULL, "
        "pattern TEXT NOT NULL DEFAULT '', action TEXT NOT NULL DEFAULT 'skip', "
        "exempt_roles TEXT DEFAULT '[]')"
    )
    conn.execute(
        "INSERT INTO blacklist (id, type, value, reason, created_at, pattern) "
        "VALUES ('half-1', 'exact', 'halfword', 'half', 1.0, 'halfword')"
    )
    conn.commit()
    conn.close()

    from backend.app.db import init_db
    init_db(str(db))

    cols = {r[1] for r in sqlite3.connect(db).execute("PRAGMA table_info(blacklist)")}
    assert "value" not in cols, "obsolete value column must be dropped"

    from backend.app.tts_engine import BlacklistModerator, BlacklistRule
    mod = BlacklistModerator(db_path=str(db))
    assert any(r.pattern == "halfword" for r in mod.rules)
    mod.add_rule(BlacklistRule(type="exact", pattern="afterheal", action="mask"))
    assert any(r.pattern == "afterheal" for r in BlacklistModerator(db_path=str(db)).rules)


# 5. Overlay ws_port consistency -------------------------------------------

def test_overlay_index_uses_served_port(client):
    # The hub's copy-URL fields follow the host the operator reached it on (so a
    # pasted URL works from another machine); reached on the served port, they
    # carry that port.
    body = client.get("/overlays", headers={"host": "127.0.0.1:8980"}).text
    assert "8981" not in body, "index must not advertise the unused WS port"
    assert "http://127.0.0.1:8980/overlays/" in body
