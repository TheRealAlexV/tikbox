"""Phase 7: one overlay set follows one stream, filtered client-side.

The predicate lives in a browser script (``frontend/overlays/overlay-client.js``),
so pytest cannot import it. It is proven with a Node harness that requires the
same file every widget loads; this module runs that harness and also pins the
operator index: one link group per stream carrying ``?stream=<id>``, with the
unscoped links still present and first so existing bookmarks never move.
"""

import shutil
import subprocess
import time
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from backend.app.db import get_connection
from backend.app.main import app

ROOT = Path(__file__).resolve().parents[2]
HARNESS = Path(__file__).with_name("stream_scope_harness.mjs")


def test_client_scope_predicate_in_node():
    node = shutil.which("node")
    if node is None:
        pytest.skip("node is not installed; predicate harness needs it")
    result = subprocess.run(
        [node, str(HARNESS)],
        capture_output=True,
        text=True,
        timeout=60,
        cwd=ROOT,
    )
    assert result.returncode == 0, f"harness failed:\n{result.stdout}\n{result.stderr}"
    assert "all assertions passed" in result.stdout


@pytest.fixture
def extra_stream():
    """Seed one second stream; the shared test DB always carries ``default``."""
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


def test_hub_lists_every_stream_and_keeps_unscoped_links_first(extra_stream):
    body = TestClient(app).get("/").text

    # Unscoped links exist and come before any scoped link.
    unscoped = 'href="/overlays/alerts"'
    assert unscoped in body
    first_scoped = body.index("?stream=")
    assert body.index(unscoped) < first_scoped

    # One group per stream, default included, every widget link scoped.
    for stream_id in ("default", extra_stream):
        assert f'href="/overlays/alerts?stream={stream_id}"' in body
        assert f'href="/overlays/hud?stream={stream_id}"' in body
    assert f"Stream: {extra_stream.capitalize()}" in body


def test_hub_survives_a_broken_stream_read(monkeypatch):
    import backend.app.db as db

    def boom(*args, **kwargs):
        raise RuntimeError("db down")

    monkeypatch.setattr(db, "get_connection", boom)
    response = TestClient(app).get("/")
    assert response.status_code == 200
    assert 'href="/overlays/alerts"' in response.text
    assert "?stream=" not in response.text
