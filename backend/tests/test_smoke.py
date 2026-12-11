import json
import time

import pytest
from fastapi.testclient import TestClient
from backend.app.main import app

INGEST_TOKEN = "health-counter-token-0123456789"

@pytest.fixture
def client():
    with TestClient(app) as c:
        yield c

def test_healthz_livebox_spec(client):
    response = client.get("/healthz")
    assert response.status_code == 200
    data = response.json()
    assert data["app"] == "TikBox"
    assert data["version"] == "1.0.0"
    assert data["protocol"] == 1
    assert data["state"] == "running"
    assert isinstance(data["uptime_s"], (int, float))
    assert data["uptime_s"] >= 0

def test_auth_verify_rejects_unknown_token(client):
    """The reject path: an arbitrary token is not a dev token."""
    response = client.post("/api/auth/verify", json={"token": "nope"})
    assert response.status_code == 200
    data = response.json()
    assert data["valid"] is False
    assert data["error"] == "Invalid token"

def test_overlay_settings_read_write(client):
    settings = {
        "theme": "neon_cyber",
        "show_chat": True,
        "show_gifts": True,
        "show_likes": True,
        "show_alerts": True,
        "gift_min_diamonds": 5,
        "tts_enabled": True,
        "tts_min_diamonds": 10,
        "custom_css": "body { background: transparent; }"
    }
    post_resp = client.post("/api/overlay/settings", json=settings)
    assert post_resp.status_code == 200
    assert post_resp.json()["gift_min_diamonds"] == 5

    get_resp = client.get("/api/overlay/settings")
    assert get_resp.status_code == 200
    assert get_resp.json()["theme"] == "neon_cyber"


# --- the unpriced-gift counter is visible on /healthz -------------------------

def test_healthz_reports_zero_unpriced_gifts_on_a_fresh_engine(client, monkeypatch):
    from backend.app.actions_engine import ActionsEngine
    from backend.app.routers import health

    # A real, fresh engine: the same class production runs, just never fed.
    monkeypatch.setattr(health, "actions_engine", ActionsEngine())
    data = client.get("/healthz").json()
    assert data["unpriced_gift_events"] == 0


def test_healthz_tracks_an_unpriced_gift_through_ingest(client, monkeypatch):
    from backend.app import config
    from backend.app.actions_engine import ActionsEngine, actions_engine

    monkeypatch.setattr(config, "TIKBOX_INGEST_TOKEN", INGEST_TOKEN, raising=False)

    async def _skip(self, action_type, parameters):
        return {"status": "skipped", "action": action_type}

    monkeypatch.setattr(ActionsEngine, "execute_action", _skip)
    before = actions_engine.unpriced_gifts

    with client.websocket_connect(
        "/ingest", headers={"Authorization": f"Bearer {INGEST_TOKEN}"}
    ) as ws:
        ws.send_text(json.dumps({
            "event_type": "gift",
            "timestamp": time.time(),
            "user_id": "health_unpriced",
            "username": "health_unpriced_name",
            "stream_id": "default",
            "data": {
                "gift_id": 800001,
                "gift_name": "Rose",
                "diamond_count": None,
                "repeat_count": 1,
                "combo_count": 1,
                "repeat_end": True,
            },
        }))

    data = client.get("/healthz").json()
    assert actions_engine.unpriced_gifts == before + 1
    assert data["unpriced_gift_events"] == before + 1


def test_healthz_survives_a_missing_engine(client, monkeypatch):
    from backend.app.routers import health

    # No counter at all: health must answer 200 with 0, never 500.
    monkeypatch.setattr(health, "actions_engine", object())
    response = client.get("/healthz")
    assert response.status_code == 200
    assert response.json()["unpriced_gift_events"] == 0
