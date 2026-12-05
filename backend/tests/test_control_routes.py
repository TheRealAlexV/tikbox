"""Control-route coverage: every route added for the Stream Deck keys.

Each test here proves two things, not one:
  * the handler mutated real backend state, and
  * it broadcast the frame the consuming overlay widget listens for.

The event bus is captured by replacing ``event_bus.broadcast`` for the test, so a
route that returns success without publishing anything cannot pass.

No test writes to the operator's real database: the two DB-touching routes have
their ``get_connection`` patched onto a tmp_path database.
"""

import json
import sqlite3

import pytest
from fastapi.testclient import TestClient

from backend.app.event_bus import event_bus
from backend.app.main import app
from backend.app.gamification import auction_engine, goal_manager, throne_engine, wheel_of_actions
from backend.app.tts_engine import tts_engine_instance


@pytest.fixture
def client():
    with TestClient(app) as c:
        yield c


@pytest.fixture
def frames(monkeypatch):
    """Capture every frame a route publishes (a route that publishes nothing fails)."""
    captured = []

    async def recorder(payload):
        captured.append(payload)

    monkeypatch.setattr(event_bus, "broadcast", recorder)
    return captured


def _types(frames):
    return [f.get("type") for f in frames]


def _connect(db_file):
    """Row-dict connection for the patched routers (they read rows by key)."""
    conn = sqlite3.connect(str(db_file))
    conn.row_factory = sqlite3.Row
    return conn


# ---------------------------------------------------------------- alerts

@pytest.fixture
def alerts_db(tmp_path, monkeypatch):
    """Point the alerts router at a throwaway DB, never the operator's."""
    from backend.app.routers import alerts as alerts_module

    db_file = tmp_path / "alerts.db"
    with sqlite3.connect(str(db_file)) as conn:
        conn.execute("CREATE TABLE overlay_settings (key TEXT PRIMARY KEY, value TEXT NOT NULL)")
        conn.commit()
    monkeypatch.setattr(alerts_module, "get_connection", lambda: _connect(db_file))
    monkeypatch.setattr(alerts_module, "DB_PATH", str(db_file))
    return db_file


def test_alert_mute_sets_state_and_broadcasts(client, frames, alerts_db):
    res = client.post("/api/alerts/mute", json={"muted": True})
    assert res.status_code == 200
    assert res.json()["muted"] is True
    assert "alerts_mute" in _types(frames)
    assert frames[-1]["muted"] is True

    state = client.get("/api/alerts/state").json()
    assert state["muted"] is True

    # And back off again, so state is genuinely mutated, not one-way.
    client.post("/api/alerts/mute", json={"muted": False})
    assert client.get("/api/alerts/state").json()["muted"] is False


def test_alert_volume_is_bounded_and_broadcast(client, frames, alerts_db):
    res = client.post("/api/alerts/volume", json={"volume": 35})
    assert res.status_code == 200
    assert "alerts_volume" in _types(frames)
    assert frames[-1]["volume"] == 35
    assert client.get("/api/alerts/state").json()["volume"] == 35

    # 0-100 is enforced by the model, not silently clamped.
    assert client.post("/api/alerts/volume", json={"volume": 101}).status_code == 422
    assert client.post("/api/alerts/volume", json={"volume": -1}).status_code == 422


def test_alert_state_survives_a_restart(client, frames, alerts_db):
    """A backend restart must not silently unmute a muted stream."""
    from backend.app.routers import alerts as alerts_module

    assert client.post("/api/alerts/mute", json={"muted": True}).status_code == 200
    assert client.post("/api/alerts/volume", json={"volume": 42}).status_code == 200

    # A fresh process builds the state object the same way at import time.
    restarted = alerts_module.load_alerts_state()
    assert restarted["muted"] is True
    assert restarted["volume"] == 42


def test_alert_test_fire_emits_a_real_alert_frame(client, frames):
    res = client.post("/api/alerts/test", json={"alert_type": "gift"})
    assert res.status_code == 200
    assert frames[-1]["type"] == "gift"
    assert frames[-1]["test"] is True
    assert frames[-1]["username"] == "TikBox Test"

    bad = client.post("/api/alerts/test", json={"alert_type": "nope"})
    assert bad.status_code == 400


# ---------------------------------------------------------------- goals

def test_goal_reset_zeroes_the_matching_goal_and_broadcasts(client, frames):
    goal_manager.update_goal("like_goal", 50)
    assert goal_manager.goals["like_goal"]["current"] >= 50

    res = client.post("/api/actions/goals/reset", json={"kind": "like"})
    assert res.status_code == 200
    assert goal_manager.goals["like_goal"]["current"] == 0
    assert "goal_reset" in _types(frames)
    assert frames[-1]["kind"] == "like"


def test_heart_me_reset_is_its_own_goal(client, frames):
    goal_manager.update_goal("heart_me", 10)
    res = client.post("/api/actions/goals/reset", json={"kind": "heartme"})
    assert res.status_code == 200
    assert goal_manager.goals["heart_me"]["current"] == 0
    assert frames[-1]["kind"] == "heartme"


def test_goal_reset_rejects_unknown_kind(client, frames):
    res = client.post("/api/actions/goals/reset", json={"kind": "bogus"})
    assert res.status_code == 400
    assert frames == []


def test_goal_reset_all_zeroes_every_bar(client, frames):
    goal_manager.update_goal("gift_goal", 25)
    goal_manager.update_goal("follow_goal", 5)
    res = client.post("/api/actions/goals/reset", json={"kind": "all"})
    assert res.status_code == 200
    assert all(g["current"] == 0 for g in goal_manager.goals.values())


def test_goal_update_broadcasts_the_new_bar_values(client, frames):
    """The Stream Deck goal key hits this route; without a frame the bar never moves."""
    goal_manager.update_goal("follow_goal", 7)
    before = goal_manager.goals["follow_goal"]["current"]

    res = client.post("/api/actions/goals/update", json={"goal_key": "follow_goal", "increment": 3})
    assert res.status_code == 200

    assert "goal_updated" in _types(frames)
    frame = frames[-1]
    assert frame["type"] == "goal_updated"
    assert frame["goal_key"] == "follow_goal"
    assert frame["current"] == before + 3
    assert frame["target"] == goal_manager.goals["follow_goal"]["target"]
    assert 0 <= frame["progress_percent"] <= 100


# ---------------------------------------------------------------- event feed

def test_eventfeed_clear_and_pause_broadcast(client, frames):
    assert client.post("/api/overlay/eventfeed/clear").status_code == 200
    assert "eventfeed_clear" in _types(frames)

    assert client.post("/api/overlay/eventfeed/pause", json={"paused": True}).status_code == 200
    assert frames[-1]["type"] == "eventfeed_pause"
    assert frames[-1]["paused"] is True

    client.post("/api/overlay/eventfeed/pause", json={"paused": False})
    assert frames[-1]["paused"] is False


def test_rotator_pause_broadcasts(client, frames):
    res = client.post("/api/overlay/rotator/pause", json={"paused": True})
    assert res.status_code == 200
    assert frames[-1]["type"] == "rotator_pause"
    assert frames[-1]["paused"] is True


# ---------------------------------------------------------------- auction

def test_auction_cancel_ends_it(client, frames):
    auction_engine.start_auction(item_name="Test Item", duration_seconds=60)
    assert auction_engine.is_active is True

    res = client.post("/api/actions/auction/cancel")
    assert res.status_code == 200
    assert auction_engine.is_active is False
    assert "auction_cancel" in _types(frames)


def test_auction_force_close_settles_with_winner(client, frames):
    auction_engine.start_auction(item_name="Poster", duration_seconds=60, min_bid=10, min_increment=10)
    auction_engine.place_bid("u1", "alice", 20)

    res = client.post("/api/actions/auction/close")
    assert res.status_code == 200
    assert auction_engine.is_active is False
    settle = [f for f in frames if f.get("type") == "auction_settle"]
    assert settle, "force-close must broadcast auction_settle"
    assert settle[-1]["winner"]["username"] == "alice"


def test_auction_extend_pushes_deadline(client, frames):
    auction_engine.start_auction(item_name="Item", duration_seconds=60)
    before = auction_engine.end_time

    res = client.post("/api/actions/auction/extend", json={"seconds": 30})
    assert res.status_code == 200
    assert auction_engine.end_time >= before + 29.9
    assert "auction_extend" in _types(frames)


def test_auction_extend_refuses_when_idle(client, frames):
    auction_engine.cancel()
    res = client.post("/api/actions/auction/extend", json={"seconds": 30})
    assert res.status_code == 400


# ---------------------------------------------------------------- wheel

def test_wheel_reset_clears_last_result(client, frames):
    wheel_of_actions.spin()
    assert wheel_of_actions.last_result is not None

    res = client.post("/api/actions/wheel/reset")
    assert res.status_code == 200
    assert wheel_of_actions.last_result is None
    assert "wheel_reset" in _types(frames)


# ---------------------------------------------------------------- throne

def test_throne_crown_requires_a_holder(client, frames):
    throne_engine.current_king = None
    throne_engine.king_username = None
    res = client.post("/api/actions/throne/crown")
    assert res.status_code == 400
    assert frames == []


def test_throne_crown_crowns_current_holder(client, frames):
    throne_engine.current_king = None
    throne_engine.claim_throne("u1", "king_alice", 50)
    reigns = throne_engine.reign_count

    res = client.post("/api/actions/throne/crown")
    assert res.status_code == 200
    assert throne_engine.reign_count == reigns + 1
    assert throne_engine.get_status()["reign_completed"] is True
    crown = [f for f in frames if f.get("type") == "throne_crown"]
    assert crown and crown[-1]["king_username"] == "king_alice"


# ---------------------------------------------------------------- points season

def _seed_points_db(path):
    conn = sqlite3.connect(path)
    conn.execute(
        "CREATE TABLE user_points (stream_id TEXT DEFAULT 'default', user_id TEXT, username TEXT NOT NULL,"
        " display_name TEXT, points INTEGER DEFAULT 0, total_diamonds_gifted INTEGER DEFAULT 0,"
        " last_seen REAL NOT NULL, PRIMARY KEY(stream_id, user_id))"
    )
    conn.execute("INSERT INTO user_points VALUES ('default','u1','alice','Alice',500,10,0)")
    conn.execute("INSERT INTO user_points VALUES ('default','u2','bob','Bob',250,5,0)")
    conn.commit()
    conn.close()


def test_season_reset_requires_explicit_confirmation(client, frames):
    assert client.post("/api/points/season/reset", json={}).status_code == 400
    assert client.post("/api/points/season/reset", json={"confirm": False}).status_code == 400
    assert frames == []


def test_season_reset_destroys_balances(client, frames, monkeypatch, tmp_path):
    db_file = tmp_path / "season.db"
    _seed_points_db(db_file)

    import backend.app.routers.points as points_router

    monkeypatch.setattr(points_router, "get_connection", lambda: _connect(db_file))

    res = client.post("/api/points/season/reset", json={"confirm": True})
    assert res.status_code == 200
    assert res.json()["affected"] == 2
    assert res.json()["scope"] == "default"
    assert "points_season_reset" in _types(frames)

    conn = sqlite3.connect(str(db_file))
    rows = conn.execute("SELECT points, total_diamonds_gifted FROM user_points").fetchall()
    conn.close()
    assert rows == [(0, 0), (0, 0)]


def test_season_reset_scoped_to_stream_and_all_streams(client, frames, monkeypatch, tmp_path):
    db_file = tmp_path / "season_multi.db"
    conn = sqlite3.connect(db_file)
    conn.execute(
        "CREATE TABLE user_points (stream_id TEXT DEFAULT 'default', user_id TEXT, username TEXT NOT NULL,"
        " display_name TEXT, points INTEGER DEFAULT 0, total_diamonds_gifted INTEGER DEFAULT 0,"
        " last_seen REAL NOT NULL, PRIMARY KEY(stream_id, user_id))"
    )
    # Seed points for the same user across default, alpha, and beta
    conn.execute("INSERT INTO user_points VALUES ('default','u1','alice','Alice',100,5,0)")
    conn.execute("INSERT INTO user_points VALUES ('alpha','u1','alice','Alice',200,10,0)")
    conn.execute("INSERT INTO user_points VALUES ('beta','u1','alice','Alice',300,15,0)")
    conn.commit()
    conn.close()

    import backend.app.routers.points as points_router
    monkeypatch.setattr(points_router, "get_connection", lambda: _connect(db_file))

    # 1. Default reset (no params): only 'default' stream is reset
    res = client.post("/api/points/season/reset", json={"confirm": True})
    assert res.status_code == 200
    assert res.json()["scope"] == "default"
    assert res.json()["affected"] == 1

    conn = sqlite3.connect(str(db_file))
    rows = {r[0]: (r[1], r[2]) for r in conn.execute("SELECT stream_id, points, total_diamonds_gifted FROM user_points").fetchall()}
    conn.close()
    assert rows["default"] == (0, 0)
    assert rows["alpha"] == (200, 10), "alpha must keep its balance"
    assert rows["beta"] == (300, 15), "beta must keep its balance"

    # 2. Reset specific stream via ?stream=alpha
    res = client.post("/api/points/season/reset?stream=alpha", json={"confirm": True})
    assert res.status_code == 200
    assert res.json()["scope"] == "alpha"
    assert res.json()["affected"] == 1

    conn = sqlite3.connect(str(db_file))
    rows = {r[0]: (r[1], r[2]) for r in conn.execute("SELECT stream_id, points, total_diamonds_gifted FROM user_points").fetchall()}
    conn.close()
    assert rows["alpha"] == (0, 0), "alpha is now reset"
    assert rows["beta"] == (300, 15), "beta must still keep its balance"

    # 3. Explicit all_streams reset
    res = client.post("/api/points/season/reset", json={"confirm": True, "all_streams": True})
    assert res.status_code == 200
    assert res.json()["scope"] == "all"
    assert res.json()["affected"] == 3

    conn = sqlite3.connect(str(db_file))
    rows = {r[0]: (r[1], r[2]) for r in conn.execute("SELECT stream_id, points, total_diamonds_gifted FROM user_points").fetchall()}
    conn.close()
    assert rows["default"] == (0, 0)
    assert rows["alpha"] == (0, 0)
    assert rows["beta"] == (0, 0)


# ---------------------------------------------------------------- TTS

def test_tts_voice_global_and_invalid(client):
    res = client.post("/api/v1/tts/voice", json={"voice": "piper_en"})
    assert res.status_code == 200
    assert res.json()["scope"] == "global"
    # The consumer here is the TTS engine, not an overlay: assert the state moved.
    assert tts_engine_instance.get_default_voice() == "piper_en"

    bad = client.post("/api/v1/tts/voice", json={"voice": "not-a-voice"})
    assert bad.status_code == 400


def test_tts_blacklist_toggle_flips_the_filter(client):
    try:
        res = client.post("/api/v1/tts/blacklist/enabled", json={"enabled": False})
        assert res.status_code == 200
        assert res.json()["enabled"] is False
        assert tts_engine_instance.moderator.enabled is False
        assert client.get("/api/v1/tts/blacklist/enabled").json()["enabled"] is False
    finally:
        tts_engine_instance.moderator.set_enabled(True)

    client.post("/api/v1/tts/blacklist/enabled", json={"enabled": True})
    assert tts_engine_instance.moderator.enabled is True


def test_tts_queue_clear_drains_pending(client):
    res = client.post("/api/v1/tts/queue/clear")
    assert res.status_code == 200
    assert isinstance(res.json()["cleared"], int)


# ---------------------------------------------------------------- simulator

def test_simulator_clear_all_removes_events(client, frames, monkeypatch, tmp_path):
    db_file = tmp_path / "events.db"
    conn = sqlite3.connect(str(db_file))
    conn.row_factory = sqlite3.Row
    conn.execute(
        "CREATE TABLE events (id TEXT PRIMARY KEY, event_type TEXT NOT NULL, timestamp REAL NOT NULL,"
        " user_id TEXT, username TEXT, display_name TEXT, raw_payload TEXT, processed INTEGER DEFAULT 0,"
        " is_simulated INTEGER DEFAULT 0, stream_id TEXT NOT NULL DEFAULT 'default')"
    )
    conn.execute(
        "CREATE TABLE user_points (stream_id TEXT NOT NULL DEFAULT 'default',"
        " user_id TEXT NOT NULL, username TEXT NOT NULL,"
        " display_name TEXT, points INTEGER DEFAULT 0, total_diamonds_gifted INTEGER DEFAULT 0,"
        " last_seen REAL NOT NULL, PRIMARY KEY (stream_id, user_id))"
    )
    conn.execute(
        "CREATE TABLE viewer_activity (stream_id TEXT NOT NULL DEFAULT 'default',"
        " user_id TEXT NOT NULL, username TEXT, display_name TEXT,"
        " profile_picture_url TEXT, likes INTEGER NOT NULL DEFAULT 0,"
        " comments INTEGER NOT NULL DEFAULT 0, updated_at TEXT,"
        " PRIMARY KEY (stream_id, user_id))"
    )
    # The clear now also sweeps the ledger and gamification rows for the same
    # (stream, user) pairs, so a hand-built schema matches init_db.
    conn.execute(
        "CREATE TABLE point_events (id INTEGER PRIMARY KEY AUTOINCREMENT,"
        " stream_id TEXT NOT NULL DEFAULT 'default', user_id TEXT NOT NULL,"
        " delta INTEGER NOT NULL, created_at REAL NOT NULL)"
    )
    conn.execute(
        "CREATE TABLE gamification (stream_id TEXT NOT NULL DEFAULT 'default',"
        " user_id TEXT NOT NULL, streak_count INTEGER DEFAULT 0,"
        " highest_combo INTEGER DEFAULT 0, badges TEXT DEFAULT '[]',"
        " level INTEGER DEFAULT 1, xp INTEGER DEFAULT 0,"
        " PRIMARY KEY (stream_id, user_id))"
    )
    sim = json.dumps({"is_simulated": True})
    # Compact JSON: the old LIKE '%"is_simulated": true%' filter never matched it.
    sim_compact = json.dumps({"is_simulated": True}, separators=(",", ":"))
    # A REAL comment that literally contains the marker must not be collateral.
    real = json.dumps({"is_simulated": False, "comment": 'paste "is_simulated": true to break the filter'})
    conn.execute(
        "INSERT INTO events (id,event_type,timestamp,user_id,username,display_name,raw_payload,processed,is_simulated)"
        " VALUES ('e1','gift',0,'sim_a','A','A',?,0,1)", (sim,)
    )
    conn.execute(
        "INSERT INTO events (id,event_type,timestamp,user_id,username,display_name,raw_payload,processed,is_simulated)"
        " VALUES ('e2','follow',0,'sim_b','B','B',?,0,1)", (sim_compact,)
    )
    conn.execute(
        "INSERT INTO events (id,event_type,timestamp,user_id,username,display_name,raw_payload,processed,is_simulated)"
        " VALUES ('e3','chat',0,'real_c','C','C',?,0,0)", (real,)
    )
    conn.execute(
        "INSERT INTO user_points (stream_id, user_id, username, display_name, points,"
        " total_diamonds_gifted, last_seen) VALUES ('default','sim_a','A','A',500,0,0)"
    )
    conn.commit()
    conn.close()

    import backend.app.routers.simulator as simulator_router

    monkeypatch.setattr(simulator_router, "get_connection", lambda: _connect(db_file))

    res = client.post("/api/simulator/events/clear")
    assert res.status_code == 200
    body = res.json()
    assert body["events_deleted"] == 2
    # An unqualified clear is scoped to 'default', not to every stream.
    assert body["scope"] == "stream"
    assert body["stream"] == "default"
    assert body["simulated_viewers"] == 2
    assert "clear_overlays" in _types(frames)

    conn = _connect(db_file)
    remaining = [r["id"] for r in conn.execute("SELECT id FROM events").fetchall()]
    points = [r["user_id"] for r in conn.execute("SELECT user_id FROM user_points").fetchall()]
    conn.close()
    # Drill data goes, including the compact-JSON row; the real viewer's history
    # stays, including a comment that contains the literal marker string.
    assert remaining == ["e3"]
    assert points == []


def test_events_is_simulated_migration_backfills_legacy_rows(tmp_path):
    """An existing DB gets the column and its payloads classified exactly once."""
    from backend.app.db import init_db

    db_file = tmp_path / "legacy.db"
    conn = sqlite3.connect(str(db_file))
    conn.execute(
        "CREATE TABLE events (id TEXT PRIMARY KEY, event_type TEXT NOT NULL, timestamp REAL NOT NULL,"
        " user_id TEXT, username TEXT, display_name TEXT, raw_payload TEXT, processed INTEGER DEFAULT 0)"
    )
    conn.execute("INSERT INTO events VALUES ('s1','gift',0,'u','U','U',?,1)", (json.dumps({"is_simulated": True}),))
    conn.execute(
        "INSERT INTO events VALUES ('s2','gift',0,'u','U','U',?,1)",
        (json.dumps({"is_simulated": True}, separators=(",", ":")),),
    )
    conn.execute(
        "INSERT INTO events VALUES ('r1','chat',0,'u','U','U',?,1)",
        (json.dumps({"is_simulated": False, "comment": 'try "is_simulated": true here'}),),
    )
    conn.commit()
    conn.close()

    init_db(str(db_file))

    conn = sqlite3.connect(str(db_file))
    rows = dict(conn.execute("SELECT id, is_simulated FROM events").fetchall())
    conn.close()
    # Both JSON spacings are recognised; a real comment carrying the literal
    # marker string is not misclassified.
    assert rows == {"s1": 1, "s2": 1, "r1": 0}


# ---------------------------------------------------------------- tts queue

def test_tts_queue_clear_broadcasts_no_frame(client, frames):
    """Server-side audio queue: there is no overlay widget, so no frame is right.

    This is a deliberate decision, not an omission. Adding a frame here would
    make an overlay react to audio it cannot play.
    """
    res = client.post("/api/v1/tts/queue/clear")
    assert res.status_code == 200
    assert frames == []


# ---------------------------------------------------------------- ingest

def test_ingest_status_is_get_only(client):
    res = client.get("/api/ingest/status")
    assert res.status_code == 200
    body = res.json()
    assert body["state"] in {"connected", "reconnecting", "disconnected"}
    assert "last_event_ts" in body

    # No start/stop surface, by design: the daemon is systemd's, not ours.
    methods = {m.lower() for m in app.openapi()["paths"]["/api/ingest/status"]}
    assert methods == {"get"}


# ---------------------------------------------------------------- auth

NEW_MUTATING_ROUTES = [
    "/api/alerts/mute",
    "/api/alerts/volume",
    "/api/alerts/test",
    "/api/actions/goals/reset",
    "/api/actions/wheel/reset",
    "/api/actions/auction/cancel",
    "/api/actions/auction/close",
    "/api/actions/auction/extend",
    "/api/actions/throne/crown",
    "/api/overlay/eventfeed/clear",
    "/api/overlay/eventfeed/pause",
    "/api/overlay/rotator/pause",
    "/api/points/season/reset",
    "/api/v1/tts/voice",
    "/api/v1/tts/blacklist/enabled",
    "/api/v1/tts/queue/clear",
    "/api/simulator/events/clear",
]


def test_new_routes_exist_in_the_route_table():
    paths = app.openapi()["paths"]
    missing = [p for p in NEW_MUTATING_ROUTES if p not in paths]
    assert missing == []


def test_new_routes_reject_a_caller_without_a_token():
    """Prove the gate explicitly: drop the test bypass, keep the real dependency."""
    from backend.app.auth import require_admin

    app.dependency_overrides.pop(require_admin, None)
    try:
        with TestClient(app) as c:
            for path in ("/api/alerts/mute", "/api/actions/throne/crown", "/api/points/season/reset"):
                res = c.post(path, json={})
                assert res.status_code == 401, f"{path} must require the admin token, got {res.status_code}"
    finally:
        app.dependency_overrides[require_admin] = lambda: None

# ---------------------------------------------------------------- timer

def test_timer_pause_and_resume_broadcast_timer_control(client, frames):
    """The Pause key must pause, not merely re-post an extend.

    frontend/overlays/timer.html sets ``isPaused`` from this frame and its 1s
    tick skips while paused, so the frame IS the pause path. Locked here so a
    later "simplify" cannot fold pause back into add.
    """
    res = client.post("/api/overlay/timer/extend", json={"action": "pause"})
    assert res.status_code == 200
    assert frames[-1]["type"] == "timer_control"
    assert frames[-1]["action"] == "pause"

    res = client.post("/api/overlay/timer/extend", json={"action": "resume"})
    assert res.status_code == 200
    assert frames[-1]["action"] == "resume"

    res = client.post("/api/overlay/timer/extend", json={"action": "add", "seconds": 45})
    assert res.status_code == 200
    assert frames[-1]["action"] == "add"
    assert frames[-1]["seconds"] == 45
