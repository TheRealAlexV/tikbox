"""The overlay self-refresh contract (deploy becomes visible within a minute).

``restart_when_active`` cannot do this job with ``shutdown: false``: the CEF
document survives a scene switch, so nothing asks for new bytes and a deploy
stays invisible. The page checks ``/overlays/build.json`` itself instead. These
tests pin the server half -- the endpoint, its non-cacheability, and the build id
stamped into the served script -- and run the Node harness that proves the client
half (constant build = zero reloads over five minutes; changed build = one reload;
a broken endpoint = none).
"""

import shutil
import subprocess
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app.main import app
from app.routers.overlay import BUILD_ID, OVERLAY_CLIENT_BUILD_PLACEHOLDER

ROOT = Path(__file__).resolve().parents[2]
HARNESS = Path(__file__).with_name("build_watch_harness.mjs")

client = TestClient(app)


def test_build_endpoint_reports_this_process_build():
    response = client.get("/overlays/build.json")
    assert response.status_code == 200
    assert response.json() == {"build": BUILD_ID}
    assert BUILD_ID, "the build id must never be empty"


def test_build_endpoint_is_never_cached():
    response = client.get("/overlays/build.json")
    cache_control = response.headers.get("cache-control", "").lower()
    assert "no-store" in cache_control, (
        "a cached build id cannot report a deploy; /overlays/build.json must be no-store"
    )


def test_build_endpoint_is_not_swallowed_by_the_widget_route():
    # "/overlays/{widget_name}" would otherwise claim build.json and 404 on the
    # suffix allowlist. A JSON answer proves the explicit route won.
    response = client.get("/overlays/build.json")
    assert response.headers["content-type"].startswith("application/json")


def test_served_client_carries_the_build_stamp():
    response = client.get("/overlays/overlay-client.js")
    assert response.status_code == 200
    assert OVERLAY_CLIENT_BUILD_PLACEHOLDER not in response.text, (
        "the placeholder must be replaced at serve time, never shipped"
    )
    assert f'const TB_BUILD = "{BUILD_ID}"' in response.text
    assert "no-store" in response.headers.get("cache-control", "").lower()


def test_other_assets_still_serve_plainly():
    # Stamping is scoped to overlay-client.js; images/CSS must be untouched.
    response = client.get("/overlays/common.css")
    assert response.status_code == 200
    assert "overlay-container" in response.text


def test_build_watch_logic_in_node():
    node = shutil.which("node")
    if node is None:
        pytest.skip("node is not installed; build-watch harness needs it")
    result = subprocess.run(
        [node, str(HARNESS)],
        capture_output=True,
        text=True,
        timeout=60,
        cwd=ROOT,
    )
    assert result.returncode == 0, f"harness failed:\n{result.stdout}\n{result.stderr}"
    assert "all assertions passed" in result.stdout
