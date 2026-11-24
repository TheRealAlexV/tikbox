import pytest
from fastapi.testclient import TestClient
from backend.app.main import app
from backend.app.db import init_db

@pytest.fixture(scope="session", autouse=True)
def setup_test_db(tmp_path_factory):
    test_db = tmp_path_factory.mktemp("data") / "test_tikbox.db"
    import backend.app.config as config
    config.DB_PATH = str(test_db)
    init_db(str(test_db))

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

def test_auth_verify_fallback(client):
    response = client.post("/api/auth/verify", json={"token": "tok_dev_test123"})
    assert response.status_code == 200
    data = response.json()
    assert data["valid"] is True
    assert data["role"] == "admin"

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
