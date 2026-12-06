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
        for table in ("user_points", "gamification", "viewer_activity", "events", "point_events"):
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
        for delta in (5, 7, -2):
            conn.execute(
                "INSERT INTO point_events (stream_id, user_id, delta, created_at) "
                "VALUES ('second', 'v1', ?, ?)",
                (delta, now),
            )
        conn.commit()

    # Engine state is per stream and must not survive into a recreated id.
    get_throne_engine("second").current_king = "v1"
    assert "second" in _STREAM_ENGINES

    assert client.delete("/api/streams/second", headers=AUTH).status_code == 200

    with get_connection() as conn:
        for table in ("user_points", "gamification", "viewer_activity", "events", "point_events"):
            count = conn.execute(
                f"SELECT COUNT(*) FROM {table} WHERE stream_id = 'second'"
            ).fetchone()[0]
            assert count == 0, f"{table} still holds rows for the deleted stream"
    assert "second" not in _STREAM_ENGINES

def test_delete_stream_drops_its_ledger_from_both_point_boards(client):
    """The ledger is what the weekly and stream boards sum.

    A route that only cleared events/user_points/activity would leave the
    deleted stream scoring on both boards through ``point_events``, and a
    recreated stream id would inherit those rows.
    """
    board_user = "ledger_board_user"
    assert client.post("/api/streams", headers=AUTH, json={
        "id": "ledger-room",
        "display_name": "Ledger room",
        "streamer_handle": "ledger_handle",
    }).status_code == 201

    now = time.time()
    with get_connection() as conn:
        default_before = {
            table: conn.execute(
                f"SELECT COUNT(*) FROM {table} WHERE stream_id = 'default'"
            ).fetchone()[0]
            for table in ("user_points", "gamification", "viewer_activity",
                          "events", "point_events")
        }
        conn.execute(
            "INSERT INTO user_points (stream_id, user_id, username, display_name, points, "
            "total_diamonds_gifted, last_seen) VALUES ('ledger-room', ?, 'board', 'Board', 900, 9, ?)",
            (board_user, now),
        )
        conn.execute(
            "INSERT INTO gamification (stream_id, user_id, streak_count, xp) "
            "VALUES ('ledger-room', ?, 4, 300)",
            (board_user,),
        )
        conn.execute(
            "INSERT INTO viewer_activity (stream_id, user_id, username, likes, comments) "
            "VALUES ('ledger-room', ?, 'board', 11, 3)",
            (board_user,),
        )
        conn.execute(
            "INSERT INTO events (id, event_type, timestamp, username, stream_id) "
            "VALUES ('evt_ledger_room', 'chat', ?, 'board', 'ledger-room')",
            (now,),
        )
        for delta in (40, 25, 10):
            conn.execute(
                "INSERT INTO point_events (stream_id, user_id, delta, created_at) "
                "VALUES ('ledger-room', ?, ?, ?)",
                (board_user, delta, now),
            )
        conn.commit()

    def board(timeframe):
        response = client.get("/api/points/leaderboard", params={
            "timeframe": timeframe, "metric": "points", "limit": 200,
        })
        assert response.status_code == 200
        return [row["user_id"] for row in response.json()]

    # Sanity: before the delete this stream's ledger does score on both boards.
    for timeframe in ("weekly", "stream"):
        assert board_user in board(timeframe)

    assert client.delete("/api/streams/ledger-room", headers=AUTH).status_code == 200

    with get_connection() as conn:
        for table in ("user_points", "gamification", "viewer_activity",
                      "events", "point_events"):
            count = conn.execute(
                f"SELECT COUNT(*) FROM {table} WHERE stream_id = 'ledger-room'"
            ).fetchone()[0]
            assert count == 0, f"{table} still holds rows for the deleted stream"
        default_after = {
            table: conn.execute(
                f"SELECT COUNT(*) FROM {table} WHERE stream_id = 'default'"
            ).fetchone()[0]
            for table in ("user_points", "gamification", "viewer_activity",
                          "events", "point_events")
        }
    assert default_after == default_before, "deleting a stream touched 'default'"

    # The visible consequence, not just the row counts: no board may still
    # rank the deleted stream's viewer.
    for timeframe in ("weekly", "stream"):
        assert board_user not in board(timeframe)
        scoped = client.get("/api/points/leaderboard", params={
            "timeframe": timeframe, "metric": "points", "limit": 200,
            "stream": "ledger-room",
        })
        assert scoped.status_code == 200
        assert scoped.json() == []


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
