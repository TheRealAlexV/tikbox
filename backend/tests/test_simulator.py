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
