import pytest
import time
from fastapi.testclient import TestClient
from backend.app.main import app
from backend.app.db import get_connection

@pytest.fixture
def client():
    with TestClient(app) as c:
        yield c

@pytest.fixture
def extra_stream():
    """Seed one second stream ('alpha'); the shared test DB always carries 'default'."""
    now = time.time()
    with get_connection() as conn:
        conn.execute(
            "INSERT OR REPLACE INTO streams "
            "(id, display_name, streamer_handle, enabled, sort_order, created_at, updated_at) "
            "VALUES ('alpha', 'Alpha', '@alpha', 1, 10, ?, ?)",
            (now, now),
        )
        conn.commit()
    yield "alpha"
    with get_connection() as conn:
        conn.execute("DELETE FROM streams WHERE id = 'alpha'")
        conn.commit()


def test_simulate_gift_rose(client):
    payload = {
        "username": "TestRoseGifter",
        "user_id": "user_rose_1",
        "display_name": "Rose Gifter",
        "gift_name": "Rose",
        "diamond_count": 1,
        "combo_count": 10,
        "is_streak": False
    }
    response = client.post("/api/simulator/gift", json=payload)
    assert response.status_code == 200
    data = response.json()
    assert data["event_type"] == "gift"
    assert data["username"] == "TestRoseGifter"
    assert data["data"]["gift_name"] == "Rose"
    assert data["data"]["combo_count"] == 10
    assert data["is_simulated"] is True

def test_simulate_gift_lion(client):
    payload = {
        "username": "BigSpender",
        "user_id": "user_lion_99",
        "display_name": "Lion King",
        "gift_name": "Lion",
        "combo_count": 1,
        "is_streak": False
    }
    response = client.post("/api/simulator/gift", json=payload)
    assert response.status_code == 200
    data = response.json()
    assert data["data"]["diamond_count"] == 29999

def test_simulate_chat_and_command(client):
    payload = {
        "username": "ChattyUser",
        "user_id": "chat_user_1",
        "comment": "!song Despacito"
    }
    response = client.post("/api/simulator/chat", json=payload)
    assert response.status_code == 200
    data = response.json()
    assert data["event_type"] == "chat"
    assert data["data"]["is_command"] is True
    assert data["data"]["command"] == "song"
    assert data["data"]["command_args"] == "Despacito"

def test_simulate_like(client):
    payload = {
        "username": "Liker123",
        "like_count": 50
    }
    response = client.post("/api/simulator/like", json=payload)
    assert response.status_code == 200
    data = response.json()
    assert data["event_type"] == "like"
    assert data["data"]["like_count"] == 50

def test_simulate_follow(client):
    payload = {
        "username": "NewFollower",
        "user_id": "user_follow_88"
    }
    response = client.post("/api/simulator/follow", json=payload)
    assert response.status_code == 200
    data = response.json()
    assert data["event_type"] == "follow"

def test_simulate_subscribe(client):
    payload = {
        "username": "NewSubscriber",
        "user_id": "user_sub_99",
        "tier": 2
    }
    response = client.post("/api/simulator/subscribe", json=payload)
    assert response.status_code == 200
    data = response.json()
    assert data["event_type"] == "subscribe"
    assert data["data"]["tier"] == 2

def test_events_list_and_points_accumulation(client):
    # Seed this test's own event instead of trusting rows written by earlier
    # tests in the file: alone, the DB holds no events and this asserted 0 > 0.
    seeded = client.post(
        "/api/simulator/gift",
        json={
            "username": "BigSpender",
            "user_id": "user_lion_99",
            "display_name": "Lion King",
            "gift_name": "Lion",
            "combo_count": 1,
            "is_streak": False,
        },
    )
    assert seeded.status_code == 200

    # Check that events list returns events
    resp = client.get("/api/events?limit=10")
    assert resp.status_code == 200
    events = resp.json()
    assert len(events) > 0

    # Check leaderboard
    lb_resp = client.get("/api/points/leaderboard")
    assert lb_resp.status_code == 200
    leaderboard = lb_resp.json()
    assert len(leaderboard) > 0
    assert any(user["username"] == "BigSpender" for user in leaderboard)


def test_record_event_in_db_persists_stream_id(client):
    """A simulated event keeps its stream_id in events, not just raw_payload."""
    from backend.app.models import TikTokEvent
    from backend.app.routers.simulator import record_event_in_db
    from backend.app.db import get_connection

    scoped = TikTokEvent(
        event_type="chat",
        username="StreamTwoUser",
        stream_id="stream_two",
        data={"comment": "hi"},
    )
    legacy = TikTokEvent(
        event_type="chat",
        username="NoStreamUser",
        data={"comment": "hi"},
    )
    record_event_in_db(scoped)
    record_event_in_db(legacy)

    conn = get_connection()
    try:
        rows = dict(
            conn.execute(
                "SELECT id, stream_id FROM events WHERE id IN (?, ?)",
                (scoped.id, legacy.id),
            ).fetchall()
        )
    finally:
        conn.close()

    assert rows[scoped.id] == "stream_two"
    assert rows[legacy.id] == "default"


@pytest.mark.parametrize("endpoint,payload", [
    ("/api/simulator/gift", {"username": "BadgeGifter", "user_id": "badge_gift_1"}),
    ("/api/simulator/chat", {"username": "BadgeChatter", "user_id": "badge_chat_1", "comment": "hi"}),
    ("/api/simulator/like", {"username": "BadgeLiker"}),
])
def test_simulated_events_carry_follow_role(client, endpoint, payload):
    """The downstream badge needs follow_role from every simulator event type."""
    default_resp = client.post(endpoint, json=payload)
    assert default_resp.status_code == 200
    assert default_resp.json()["data"]["follow_role"] == 0

    mutual = dict(payload, follow_role=2)
    mutual_resp = client.post(endpoint, json=mutual)
    assert mutual_resp.status_code == 200
    assert mutual_resp.json()["data"]["follow_role"] == 2


@pytest.mark.parametrize("endpoint,payload,credits_points", [
    ("/api/simulator/gift", {"username": "AlphaGifter", "user_id": "sim_alpha_gift", "gift_name": "Rose"}, True),
    ("/api/simulator/chat", {"username": "AlphaChatter", "user_id": "sim_alpha_chat", "comment": "hi"}, True),
    # Like only moves the stream's like goal; the engine never writes a
    # user_points row for it, so only the event row is scoped.
    ("/api/simulator/like", {"username": "AlphaLiker", "user_id": "sim_alpha_like"}, False),
])
def test_simulated_events_target_the_named_stream(client, extra_stream, endpoint, payload, credits_points):
    """A test key pressed while one stream's overlay is open must land there.

    Scoped events are the whole point: an overlay opened with ``?stream=alpha``
    filters out anything still written to ``default``.
    """
    resp = client.post(endpoint, json=dict(payload, stream_id="alpha"))
    assert resp.status_code == 200
    body = resp.json()
    assert body["stream_id"] == "alpha"

    from backend.app.db import get_connection

    conn = get_connection()
    try:
        row = conn.execute(
            "SELECT stream_id FROM events WHERE id = ?", (body["id"],)
        ).fetchone()
        points = conn.execute(
            "SELECT stream_id, points FROM user_points WHERE user_id = ?",
            (body["user_id"],),
        ).fetchall()
    finally:
        conn.close()

    assert row["stream_id"] == "alpha"
    assert "default" not in [p["stream_id"] for p in points]
    if credits_points:
        assert [p["stream_id"] for p in points] == ["alpha"]
        assert points[0]["points"] > 0, "the event did not credit the alpha stream"


def _batch_rows(event_ids):
    from backend.app.db import get_connection

    conn = get_connection()
    try:
        placeholders = ",".join("?" * len(event_ids))
        return conn.execute(
            f"SELECT id, stream_id FROM events WHERE id IN ({placeholders})",
            tuple(event_ids),
        ).fetchall()
    finally:
        conn.close()


@pytest.mark.parametrize("preset", ["gift_combo", "chat", "like", "follow"])
def test_batch_burst_targets_the_named_stream(client, extra_stream, preset):
    """A burst from the Stream Deck key must land on the stream being shown.

    The batch route reuses the single-event builders, so it was the last path
    still writing every simulated event to 'default', where a scoped overlay
    dropped the whole burst.
    """
    resp = client.post(
        "/api/simulator/events/batch",
        json={"preset": preset, "count": 3, "interval_ms": 0, "stream_id": "alpha"},
    )
    assert resp.status_code == 200
    ids = resp.json()["event_ids"]
    assert len(ids) == 3

    rows = _batch_rows(ids)
    assert len(rows) == 3
    assert [row["stream_id"] for row in rows] == ["alpha"] * 3


@pytest.mark.parametrize("preset", ["gift_combo", "chat", "like", "follow"])
def test_batch_burst_without_a_stream_stays_on_default(client, preset):
    """Existing callers, including the plugin, send no stream and must not move."""
    resp = client.post(
        "/api/simulator/events/batch",
        json={"preset": preset, "count": 1, "interval_ms": 0},
    )
    assert resp.status_code == 200
    rows = _batch_rows(resp.json()["event_ids"])
    assert [row["stream_id"] for row in rows] == ["default"]
