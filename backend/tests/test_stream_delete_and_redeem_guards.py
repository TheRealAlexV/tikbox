"""Deleting a stream takes its data with it, and redemption cannot pay the viewer."""

import time

import pytest
from fastapi.testclient import TestClient

from backend.app import config
from backend.app.db import get_connection
from backend.app.gamification import _STREAM_ENGINES, get_throne_engine
from backend.app.main import app
from backend.app.routers.ingest import stream_status

ADMIN = "test-admin-token-delete-0123456789"
AUTH = {"Authorization": f"Bearer {ADMIN}"}


@pytest.fixture
def keys_dir(tmp_path, monkeypatch):
    target = tmp_path / "stream-keys"
    monkeypatch.setattr(config, "STREAM_KEYS_DIR", str(target), raising=False)
    return target


def _clean_scoped_rows():
    with get_connection() as conn:
        conn.execute("DELETE FROM streams WHERE id <> 'default'")
        for table in ("user_points", "gamification", "viewer_activity", "events"):
            conn.execute(f"DELETE FROM {table} WHERE stream_id <> 'default'")
        conn.commit()


@pytest.fixture
def client(monkeypatch, keys_dir):
    monkeypatch.setattr(config, "TIKBOX_ADMIN_TOKEN", ADMIN, raising=False)
    monkeypatch.setattr(config, "TIKBOX_MAX_STREAMS", 5, raising=False)
    _clean_scoped_rows()
    with TestClient(app) as c:
        stream_status._reports.clear()
        yield c
    _clean_scoped_rows()
    _STREAM_ENGINES.pop("second", None)


def test_delete_stream_removes_every_scoped_row(client):
    assert client.post("/api/streams", headers=AUTH, json={
        "id": "second",
        "display_name": "Second room",
        "streamer_handle": "second_handle",
    }).status_code == 201

    now = time.time()
    with get_connection() as conn:
        conn.execute(
            "INSERT INTO user_points (stream_id, user_id, username, display_name, points, "
            "total_diamonds_gifted, last_seen) VALUES ('second', 'v1', 'viewer', 'Viewer', 500, 50, ?)",
            (now,),
        )
        conn.execute(
            "INSERT INTO gamification (stream_id, user_id, streak_count, xp) "
            "VALUES ('second', 'v1', 3, 120)"
        )
        conn.execute(
            "INSERT INTO events (id, event_type, timestamp, username, stream_id) "
            "VALUES ('evt_second', 'chat', ?, 'viewer', 'second')",
            (now,),
        )
        conn.execute(
            "INSERT INTO viewer_activity (stream_id, user_id, username, likes, comments) "
            "VALUES ('second', 'v1', 'viewer', 7, 2)"
        )
        conn.commit()

    # Engine state is per stream and must not survive into a recreated id.
    get_throne_engine("second").current_king = "v1"
    assert "second" in _STREAM_ENGINES

    assert client.delete("/api/streams/second", headers=AUTH).status_code == 200

    with get_connection() as conn:
        for table in ("user_points", "gamification", "viewer_activity", "events"):
            count = conn.execute(
                f"SELECT COUNT(*) FROM {table} WHERE stream_id = 'second'"
            ).fetchone()[0]
            assert count == 0, f"{table} still holds rows for the deleted stream"
    assert "second" not in _STREAM_ENGINES


def test_redeem_rejects_negative_and_absurd_cost(client):
    for cost in (-1, 10_000_001):
        resp = client.post(
            "/api/points/v1/redeem",
            json={"cost": cost, "reward_id": "thing"},
            params={"stream": "default"},
        )
        assert resp.status_code == 422, resp.text

    assert client.post(
        "/api/points/v1/redeem",
        json={"cost": 0, "reward_id": "free"},
        params={"stream": "default"},
    ).status_code != 422
