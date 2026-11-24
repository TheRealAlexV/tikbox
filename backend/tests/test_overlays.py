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


def test_overlay_visibility_persists_and_broadcasts():
    """The overlayvis key needs a real mutation every overlay can follow.

    Old code had no visibility route at all: the key wrote show_* flags into the
    settings blob, which no overlay ever read, so pressing it changed nothing on
    screen. This fails with a 404 on that code.
    """
    original = client.get("/api/overlay/visibility")
    assert original.status_code == 200
    assert original.json()["visible"] is True

    try:
        hidden = client.post("/api/overlay/visibility", json={"visible": False})
        assert hidden.status_code == 200
        assert hidden.json()["visible"] is False
        # The frame an open OBS browser source reacts to, not just a DB write.
        assert hidden.json()["broadcast"] == "overlay_visibility"
        assert hidden.json()["payload"]["visible"] is False

        # Persisted: a freshly loaded overlay reads it back.
        assert client.get("/api/overlay/visibility").json()["visible"] is False
    finally:
        client.post("/api/overlay/visibility", json={"visible": True})

    assert client.get("/api/overlay/visibility").json()["visible"] is True


def test_overlay_assets_are_an_allowlist():
    """A file dropped in overlays/ must not be served just because it is there.

    The route used to serve any existing file before checking the widget list,
    so the two .mjs test scripts were publicly fetchable as text. The probe is a
    real file with a non-asset suffix: old code returns 200 for it.
    """
    from app.routers.overlay import OVERLAYS_DIR

    probe = OVERLAYS_DIR / "probe_should_not_be_served.mjs"
    probe.write_text("// probe\n", encoding="utf-8")
    try:
        assert client.get("/overlays/probe_should_not_be_served.mjs").status_code == 404
    finally:
        probe.unlink()

    # The allowlisted types still work for the widgets that need them.
    assert client.get("/overlays/common.css").status_code == 200
    assert client.get("/overlays/overlay-client.js").status_code == 200
    assert client.get("/overlays/avatar-fallback.svg").status_code == 200


def test_test_scripts_live_outside_the_served_directory():
    from app.routers.overlay import OVERLAYS_DIR

    tests_dir = OVERLAYS_DIR.parent / "tests"
    for name in ("test_ws_url.mjs", "test_xss.mjs"):
        assert not (OVERLAYS_DIR / name).exists(), f"{name} is still inside the served overlay directory"
        assert (tests_dir / name).exists(), f"{name} is missing from frontend/tests/"
        assert client.get(f"/overlays/{name}").status_code == 404
