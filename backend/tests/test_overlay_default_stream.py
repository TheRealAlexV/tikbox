"""Which stream a public overlay read serves when the caller names none.

The trap: an OBS scene URL that omits ``?stream=`` asked for the row literally
named ``default``. When that row is disabled and empty the board renders
header-only -- indistinguishable from a broken overlay. The rule now is:

* an explicit ``?stream=<id>`` is honoured exactly (disabled or not), and an
  unknown id still 404s with the existing message;
* only an ABSENT id is resolved: the first ENABLED stream by ``sort_order``,
  falling back to ``default`` when the operator has disabled every stream.

An empty board for a genuinely empty stream is still a correct 200.
"""

import shutil
import subprocess
import time
import uuid
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from backend.app.db import get_connection
from backend.app.main import app

ROOT = Path(__file__).resolve().parents[2]
HARNESS = Path(__file__).with_name("overlay_url_harness.mjs")

STREAM_COLUMNS = (
    "id",
    "display_name",
    "streamer_handle",
    "enabled",
    "euler_api_key",
    "sort_order",
    "created_at",
    "updated_at",
)


@pytest.fixture
def client():
    with TestClient(app) as c:
        yield c


class _Streams:
    """Seed streams without leaking rows into the shared session database."""

    def __init__(self):
        self.created = []

    def add(self, stream_id, enabled=1, sort=0):
        now = time.time()
        with get_connection() as conn:
            conn.execute(
                "INSERT OR REPLACE INTO streams "
                "(id, display_name, streamer_handle, enabled, sort_order, created_at, updated_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?)",
                (stream_id, stream_id, f"{stream_id}_handle", int(enabled), sort, now, now),
            )
            conn.commit()
        if stream_id not in self.created:
            self.created.append(stream_id)
        return stream_id

    def set_enabled(self, stream_id, enabled, sort=0):
        with get_connection() as conn:
            conn.execute(
                "UPDATE streams SET enabled = ?, sort_order = ? WHERE id = ?",
                (int(enabled), sort, stream_id),
            )
            conn.commit()

    def add_likes(self, stream_id, user_id, likes=3):
        with get_connection() as conn:
            conn.execute(
                "INSERT OR REPLACE INTO viewer_activity "
                "(stream_id, user_id, username, display_name, profile_picture_url, "
                "likes, comments, updated_at) VALUES (?, ?, ?, ?, ?, ?, 0, ?)",
                (stream_id, user_id, user_id, user_id, None, likes,
                 time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())),
            )
            conn.commit()


@pytest.fixture
def streams():
    with get_connection() as conn:
        before = [dict(row) for row in conn.execute("SELECT * FROM streams").fetchall()]
    seed = _Streams()
    try:
        yield seed
    finally:
        with get_connection() as conn:
            for stream_id in seed.created:
                conn.execute("DELETE FROM viewer_activity WHERE stream_id = ?", (stream_id,))
                conn.execute("DELETE FROM streams WHERE id = ?", (stream_id,))
            for row in before:
                conn.execute(
                    "INSERT OR REPLACE INTO streams "
                    "(" + ", ".join(STREAM_COLUMNS) + ") "
                    "VALUES (" + ", ".join("?" for _ in STREAM_COLUMNS) + ")",
                    tuple(row[column] for column in STREAM_COLUMNS),
                )
            conn.commit()


def test_absent_stream_resolves_to_the_first_enabled_stream(client, streams):
    streams.set_enabled("default", 0, 0)
    streams.add("secondary", enabled=1, sort=1)
    streams.add_likes("secondary", "bob", likes=7)

    response = client.get("/api/overlay/leaderboard")

    assert response.status_code == 200
    body = response.json()
    assert body["stream_id"] == "secondary"
    assert [entry["user_id"] for entry in body["entries"]] == ["bob"]


def test_explicit_default_is_honoured_even_when_disabled(client, streams):
    streams.set_enabled("default", 0, 0)
    streams.add("secondary", enabled=1, sort=1)

    response = client.get("/api/overlay/leaderboard", params={"stream": "default"})

    assert response.status_code == 200
    assert response.json()["stream_id"] == "default"


def test_unknown_explicit_id_still_404s_with_the_existing_message(client):
    unknown = f"missing-{uuid.uuid4().hex[:8]}"

    response = client.get("/api/overlay/leaderboard", params={"stream": unknown})

    assert response.status_code == 404
    detail = response.json()["detail"]
    assert f"stream '{unknown}' not found" in detail
    assert "create it first via /api/streams" in detail


def test_no_enabled_stream_falls_back_to_default(client, streams):
    streams.set_enabled("default", 0, 0)
    streams.add("also-off", enabled=0, sort=1)

    response = client.get("/api/overlay/leaderboard")

    assert response.status_code == 200
    assert response.json()["stream_id"] == "default"


def test_visibility_reports_the_resolved_stream(client, streams):
    streams.set_enabled("default", 0, 0)
    streams.add("secondary", enabled=1, sort=1)

    response = client.get("/api/overlay/visibility")

    assert response.status_code == 200
    body = response.json()
    assert isinstance(body["visible"], bool)
    assert body["stream_id"] == "secondary"


def test_pages_send_no_stream_parameter_when_the_url_has_none():
    node = shutil.which("node")
    if node is None:
        pytest.skip("node is not installed; the page URL harness needs it")
    result = subprocess.run(
        [node, str(HARNESS)],
        capture_output=True,
        text=True,
        timeout=60,
        cwd=ROOT,
    )
    assert result.returncode == 0, (
        f"page URL harness failed:\nstdout:\n{result.stdout}\nstderr:\n{result.stderr}"
    )
    assert "all assertions passed" in result.stdout
