import pytest
from fastapi.testclient import TestClient
from pathlib import Path
from app.main import app
from app.routers.overlay import OVERLAY_WIDGETS

client = TestClient(app)

def test_list_overlays_index():
    response = client.get("/overlays")
    assert response.status_code == 200
    assert "TikBox Visual Overlay Suite" in response.text
    for widget in OVERLAY_WIDGETS:
        assert widget in response.text

@pytest.mark.parametrize("widget", OVERLAY_WIDGETS)
def test_render_individual_overlays(widget):
    response = client.get(f"/overlays/{widget}")
    assert response.status_code == 200
    assert "TikBox" in response.text or "overlay-client.js" in response.text

def test_render_invalid_overlay():
    response = client.get("/overlays/non_existent_widget")
    assert response.status_code == 404

def test_static_overlay_assets():
    css = client.get("/overlays/common.css")
    assert css.status_code == 200
    assert "overlay-container" in css.text

    js = client.get("/overlays/overlay-client.js")
    assert js.status_code == 200
    assert "TikBoxOverlay" in js.text

def test_overlay_settings_api():
    # Test GET settings
    get_res = client.get("/api/overlay/settings")
    assert get_res.status_code == 200
    data = get_res.json()
    assert "theme" in data

    # Test POST settings
    new_settings = {
        "theme": "cyberpunk_neon",
        "show_chat": True,
        "show_gifts": True,
        "show_likes": True,
        "show_alerts": True,
        "gift_min_diamonds": 50,
        "tts_enabled": True,
        "tts_min_diamonds": 100
    }
    post_res = client.post("/api/overlay/settings", json=new_settings)
    assert post_res.status_code == 200
    saved = post_res.json()
    assert saved["gift_min_diamonds"] == 50
    assert saved["theme"] == "cyberpunk_neon"
