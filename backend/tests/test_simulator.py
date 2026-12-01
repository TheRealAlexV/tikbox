import pytest
from fastapi.testclient import TestClient
from backend.app.main import app

@pytest.fixture
def client():
    with TestClient(app) as c:
        yield c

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
