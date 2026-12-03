import pytest
import sqlite3
import time
from fastapi.testclient import TestClient
from pydantic import ValidationError
from backend.app.main import app
from backend.app.db import get_connection, init_db
from backend.app.models import SimulateGiftRequest
from backend.app.routers.simulator import SimulateBatchRequest

@pytest.fixture
def client():
    with TestClient(app) as c:
        yield c

# Defect 1: Stream validation
def test_defect_1_simulator_rejects_unknown_stream(client):
    for ep, payload in [
        ("/api/simulator/gift", {"username": "u1", "stream_id": "ft-no-such-stream"}),
        ("/api/simulator/chat", {"username": "u2", "stream_id": "ft-no-such-stream"}),
        ("/api/simulator/like", {"username": "u3", "stream_id": "ft-no-such-stream"}),
        ("/api/simulator/follow", {"username": "u4", "stream_id": "ft-no-such-stream"}),
        ("/api/simulator/subscribe", {"username": "u5", "stream_id": "ft-no-such-stream"}),
        ("/api/simulator/events/batch", {"preset": "gift", "count": 1, "stream_id": "ft-no-such-stream"}),
    ]:
        resp = client.post(ep, json=payload)
        assert resp.status_code == 404, f"Endpoint {ep} returned {resp.status_code}, expected 404"
        assert "ft-no-such-stream" in resp.json().get("detail", "")

# Defect 2: Provenance & Refusal to modify real viewer rows
def test_defect_2_simulator_refuses_to_touch_real_viewer(client):
    with get_connection() as conn:
        conn.execute(
            "INSERT INTO user_points (stream_id, user_id, username, display_name, points, total_diamonds_gifted, last_seen) "
            "VALUES ('default', 'real_user_1', 'real_user', 'Real User Original', 100, 10, ?) "
            "ON CONFLICT(stream_id, user_id) DO UPDATE SET display_name='Real User Original'",
            (time.time(),),
        )
        conn.commit()

    resp = client.post("/api/simulator/gift", json={
        "username": "impersonator",
        "user_id": "real_user_1",
        "display_name": "Impersonator Name",
        "gift_name": "Rose",
        "diamond_count": 1
    })
    assert resp.status_code in (400, 409), f"Got {resp.status_code}"
    assert "real" in resp.json().get("detail", "").lower() or "conflict" in resp.json().get("detail", "").lower()

def test_defect_2_simulator_modifies_sim_viewer(client):
    resp1 = client.post("/api/simulator/gift", json={
        "username": "sim_tester",
        "user_id": "sim_user_mod",
        "display_name": "Sim Tester",
        "gift_name": "Rose",
        "diamond_count": 1
    })
    assert resp1.status_code == 200

    resp2 = client.post("/api/simulator/gift", json={
        "username": "sim_tester",
        "user_id": "sim_user_mod",
        "display_name": "Sim Tester Renamed",
        "gift_name": "Rose",
        "diamond_count": 2
    })
    assert resp2.status_code == 200

def test_defect_2_field_bounds():
    # Bounds on diamond_count and combo_count
    with pytest.raises(ValidationError):
        SimulateGiftRequest(gift_name="Rose", diamond_count=-1)
    with pytest.raises(ValidationError):
        SimulateGiftRequest(gift_name="Rose", diamond_count=1000000)
    with pytest.raises(ValidationError):
        SimulateGiftRequest(gift_name="Rose", combo_count=-1)
    with pytest.raises(ValidationError):
        SimulateGiftRequest(gift_name="Rose", combo_count=100000)

# Gap 3: group_id and msg_id support & dedup
def test_gap_3_simulator_passes_group_id_and_msg_id(client):
    resp = client.post("/api/simulator/gift", json={
        "username": "streak_tester",
        "user_id": "streak_tester_1",
        "gift_name": "Rose",
        "diamond_count": 1,
        "combo_count": 3,
        "repeat_count": 3,
        "is_streak": True,
        "group_id": "group_test_123",
        "msg_id": "msg_test_456"
    })
    assert resp.status_code == 200
    data = resp.json()
    assert data["data"]["group_id"] == "group_test_123"
    assert data["data"]["msg_id"] == "msg_test_456"

def test_gap_3_simulated_streak_with_group_id_dedupes_duplicate_terminal_frame(client):
    u_id = f"sim_streak_dedup_{time.time_ns()}"
    g_id = f"group_streak_{time.time_ns()}"
    
    # Send frame 1 (streak in progress)
    r1 = client.post("/api/simulator/gift", json={
        "username": "streak_user",
        "user_id": u_id,
        "gift_name": "Rose",
        "diamond_count": 1,
        "combo_count": 3,
        "repeat_count": 1,
        "repeat_end": False,
        "is_streak": True,
        "group_id": g_id,
        "msg_id": "msg_1"
    })
    assert r1.status_code == 200

    # Send terminal frame (repeat_count=3, repeat_end=True)
    r2 = client.post("/api/simulator/gift", json={
        "username": "streak_user",
        "user_id": u_id,
        "gift_name": "Rose",
        "diamond_count": 1,
        "combo_count": 3,
        "repeat_count": 3,
        "repeat_end": True,
        "is_streak": True,
        "group_id": g_id,
        "msg_id": "msg_2"
    })
    assert r2.status_code == 200

    # Read points after terminal frame
    with get_connection() as conn:
        row = conn.execute("SELECT points, total_diamonds_gifted FROM user_points WHERE user_id = ? AND stream_id = 'default'", (u_id,)).fetchone()
    assert row is not None
    assert row["total_diamonds_gifted"] == 3
    assert row["points"] == 30

    # Resend identical duplicate terminal frame with same group_id
    r3 = client.post("/api/simulator/gift", json={
        "username": "streak_user",
        "user_id": u_id,
        "gift_name": "Rose",
        "diamond_count": 1,
        "combo_count": 3,
        "repeat_count": 3,
        "repeat_end": True,
        "is_streak": True,
        "group_id": g_id,
        "msg_id": "msg_2"
    })
    assert r3.status_code == 200

    # Points must remain unchanged (0 additional credit)
    with get_connection() as conn:
        row2 = conn.execute("SELECT points, total_diamonds_gifted FROM user_points WHERE user_id = ? AND stream_id = 'default'", (u_id,)).fetchone()
    assert row2["total_diamonds_gifted"] == 3
    assert row2["points"] == 30

def test_migration_v6_idempotency(tmp_path):
    db_path = str(tmp_path / "test_v6.db")
    init_db(db_path)
    with sqlite3.connect(db_path) as conn:
        cols1 = [r[1] for r in conn.execute("PRAGMA table_info(user_points)").fetchall()]
        ver1 = conn.execute("SELECT value FROM schema_meta WHERE key = 'schema_version'").fetchone()[0]
    assert "source" in cols1
    assert ver1 == "6"

    # Run init_db again (idempotent run)
    init_db(db_path)
    with sqlite3.connect(db_path) as conn:
        cols2 = [r[1] for r in conn.execute("PRAGMA table_info(user_points)").fetchall()]
        ver2 = conn.execute("SELECT value FROM schema_meta WHERE key = 'schema_version'").fetchone()[0]
    assert cols1 == cols2
    assert ver2 == "6"
