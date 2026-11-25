import pytest
from fastapi.testclient import TestClient
from pathlib import Path
from app.main import app
from app.routers.overlay import (
    ASSET_SUFFIXES,
    OVERLAYS_DIR,
    OVERLAY_WIDGETS,
    is_servable_overlay_file,
)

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


def test_every_file_in_overlay_directory_is_servable():
    """Enumerate the REAL directory: nothing may sit there that HTTP would serve.

    This is the drift guard for the hole closed in 2cef9b8's follow-up: a
    StaticFiles mount served every suffix in this directory while the dynamic
    route honoured ASSET_SUFFIXES. The assertion walks what is on disk now, so a
    file dropped in later (a .mjs helper, a .bak, an accidentally copied .env)
    fails the suite instead of silently becoming public.
    """
    files = sorted(p for p in OVERLAYS_DIR.rglob("*") if p.is_file())
    assert files, f"no files under {OVERLAYS_DIR} - the walk would pass vacuously"

    not_servable = sorted(
        p.relative_to(OVERLAYS_DIR).as_posix()
        for p in files
        if not is_servable_overlay_file(p)
    )
    assert not not_servable, (
        f"{OVERLAYS_DIR} contains file(s) the app must not serve: {not_servable}. "
        "Move them out, or name the suffix in ASSET_SUFFIXES deliberately."
    )

    # Suffix-level statement of the same rule, so a nested-namespace .html cannot
    # slip through the widget branch either.
    unexpected = sorted({p.suffix.lower() for p in files} - ASSET_SUFFIXES - {".html"})
    assert not unexpected, f"unlisted suffixes in the overlay directory: {unexpected}"


def test_planted_disallowed_files_are_refused():
    """Prove the rule bites: plant a .mjs and an .env, expect 404 not 200."""
    planted = {
        "probe_planted.mjs": "// planted\n",
        "probe_planted.env": "SECRET=planted\n",
    }
    for name, body in planted.items():
        (OVERLAYS_DIR / name).write_text(body, encoding="utf-8")
    try:
        for name in planted:
            assert client.get(f"/overlays/{name}").status_code == 404, name
        # The real widgets are unaffected while the plants are present.
        for widget in OVERLAY_WIDGETS:
            assert client.get(f"/overlays/{widget}").status_code == 200, widget
    finally:
        for name in planted:
            (OVERLAYS_DIR / name).unlink(missing_ok=True)


def test_no_static_mount_serves_the_overlay_directory():
    """The root-cause guard: no Mount may expose frontend/overlays again.

    A mount is matched after the routers, so it silently served every subpath the
    dynamic route did not handle -- any suffix, any subdirectory.
    """
    from starlette.routing import Mount

    offenders = [
        route.path
        for route in app.routes
        if isinstance(route, Mount) and str(route.path).rstrip("/") == "/overlays"
    ]
    assert not offenders, (
        f"StaticFiles mount(s) on /overlays: {offenders}. Overlay files must be "
        "served only through overlay.py so the ASSET_SUFFIXES rule cannot be bypassed."
    )

    assert client.get("/overlays/overlays_probe/sub/probe.mjs").status_code == 404

