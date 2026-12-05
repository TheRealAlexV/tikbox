"""Overlay leaderboards: likes and comments per viewer, per stream.

The counters come from ``record_event_in_db``, the single write path shared by
the live ``/ingest`` socket and the simulator, so every test here drives the
real socket with the field names the daemon sends.
"""

import json
import sqlite3
import time

import pytest
from fastapi.testclient import TestClient

from backend.app import config
from backend.app.db import get_connection, init_db
from backend.app.main import app

INGEST_TOKEN = "live-ingest-leaderboard-token-123456"
ADMIN = "test-admin-leaderboard-0123456789"
AUTH = {"Authorization": f"Bearer {ADMIN}"}


@pytest.fixture
def client(monkeypatch, tmp_path):
    monkeypatch.setattr(config, "TIKBOX_INGEST_TOKEN", INGEST_TOKEN, raising=False)
    monkeypatch.setattr(config, "TIKBOX_ADMIN_TOKEN", ADMIN, raising=False)
    monkeypatch.setattr(config, "STREAM_KEYS_DIR", str(tmp_path / "keys"), raising=False)
    with TestClient(app) as c:
        yield c


def _ensure_stream(stream_id):
    now = time.time()
    with get_connection() as conn:
        conn.execute(
            "INSERT OR IGNORE INTO streams "
            "(id, display_name, streamer_handle, enabled, sort_order, created_at, updated_at) "
            "VALUES (?, ?, ?, 1, 0, ?, ?)",
            (stream_id, stream_id, f"{stream_id}_handle", now, now),
        )
        conn.commit()


def _drop_stream(stream_id):
    with get_connection() as conn:
        conn.execute("DELETE FROM viewer_activity WHERE stream_id = ?", (stream_id,))
        conn.execute("DELETE FROM streams WHERE id = ?", (stream_id,))
        conn.commit()


def _frame(event_type, user_id, stream_id="default", data=None, avatar=None):
    return {
        "event_type": event_type,
        "timestamp": time.time(),
        "user_id": user_id,
        "username": f"{user_id}_name",
        "display_name": f"{user_id} display",
        "profile_picture_url": avatar,
        "data": data or {},
        "is_simulated": False,
        "stream_id": stream_id,
    }


def _send(client, frames):
    with client.websocket_connect(
        "/ingest", headers={"Authorization": f"Bearer {INGEST_TOKEN}"}
    ) as ws:
        for frame in frames:
            ws.send_text(json.dumps(frame))


def _entry(client, user_id, metric="likes", stream="default", limit=20):
    response = client.get(
        "/api/overlay/leaderboard",
        params={"metric": metric, "stream": stream, "limit": limit},
    )
    assert response.status_code == 200, response.text
    for entry in response.json()["entries"]:
        if entry["user_id"] == user_id:
            return entry
    return None


def _activity_rows(stream_id, user_id):
    with get_connection() as conn:
        return conn.execute(
            "SELECT 1 FROM viewer_activity WHERE stream_id = ? AND user_id = ?",
            (stream_id, user_id),
        ).fetchone()


def test_like_frames_add_the_batch_not_one_per_frame(client):
    user_id = "lb_like_batch"
    _send(
        client,
        [
            _frame("like", user_id, data={"like_count": 30}),
            _frame("like", user_id, data={"like_count": 5}),
        ],
    )
    assert _entry(client, user_id)["count"] == 35


def test_zero_and_missing_like_count_add_nothing(client):
    user_id = "lb_like_zero"
    _send(
        client,
        [
            _frame("like", user_id, data={"like_count": 7}),
            _frame("like", user_id, data={"like_count": 0}),
            _frame("like", user_id, data={}),
        ],
    )
    assert _entry(client, user_id)["count"] == 7


def test_each_chat_frame_is_one_comment_and_commands_count(client):
    user_id = "lb_chat_three"
    _send(
        client,
        [
            _frame("chat", user_id, data={"comment": "one", "is_command": False}),
            _frame("chat", user_id, data={"comment": "two", "is_command": False}),
            _frame("chat", user_id, data={"comment": "three", "is_command": False}),
        ],
    )
    assert _entry(client, user_id, metric="comments")["count"] == 3

    command_user = "lb_chat_command"
    _send(
        client,
        [_frame("chat", command_user, data={"comment": "!spin", "is_command": True})],
    )
    assert _entry(client, command_user, metric="comments")["count"] == 1


def test_gift_follow_share_and_subscribe_do_not_count(client):
    followed = "lb_followed"
    shared = "lb_shared"
    subscribed = "lb_subscribed"
    gifted = "lb_gifted"
    _send(
        client,
        [
            _frame("follow", followed),
            _frame("share", shared),
            _frame("subscribe", subscribed),
            _frame(
                "gift",
                gifted,
                data={"gift_id": 1, "gift_name": "Rose", "diamond_count": 1},
            ),
        ],
    )
    for user_id in (followed, shared, subscribed, gifted):
        assert _activity_rows("default", user_id) is None, user_id


def test_stream_status_frames_are_ignored(client):
    with client.websocket_connect(
        "/ingest", headers={"Authorization": f"Bearer {INGEST_TOKEN}"}
    ) as ws:
        ws.send_text(
            json.dumps({"type": "stream_status", "streams": [{"user": "lb_status"}]})
        )
    assert _activity_rows("default", "lb_status") is None


def test_ranking_is_descending_with_contiguous_ranks_and_limit(client):
    stream = "lb_rank"
    _ensure_stream(stream)
    try:
        _send(
            client,
            [
                _frame("like", "lb_rank_low", stream, {"like_count": 3}),
                _frame("like", "lb_rank_high", stream, {"like_count": 10}),
                _frame("like", "lb_rank_mid", stream, {"like_count": 7}),
            ],
        )
        response = client.get(
            "/api/overlay/leaderboard",
            params={"metric": "likes", "stream": stream, "limit": 2},
        )
        assert response.status_code == 200
        body = response.json()
        assert body["metric"] == "likes"
        assert body["stream_id"] == stream
        assert body["window_start"] is None
        entries = body["entries"]
        assert [e["rank"] for e in entries] == [1, 2]
        assert [e["user_id"] for e in entries] == ["lb_rank_high", "lb_rank_mid"]
        assert [e["count"] for e in entries] == [10, 7]

        full = client.get(
            "/api/overlay/leaderboard",
            params={"metric": "likes", "stream": stream, "limit": 20},
        ).json()["entries"]
        assert [e["rank"] for e in full] == [1, 2, 3]
        assert [e["count"] for e in full] == [10, 7, 3]
    finally:
        _drop_stream(stream)


def test_two_streams_do_not_leak_into_each_other(client):
    alpha, beta = "lb_alpha", "lb_beta"
    _ensure_stream(alpha)
    _ensure_stream(beta)
    try:
        user_id = "lb_cross_stream"
        _send(
            client,
            [
                _frame("like", user_id, alpha, {"like_count": 4}),
                _frame("like", user_id, beta, {"like_count": 9}),
            ],
        )
        assert _entry(client, user_id, stream=alpha)["count"] == 4
        assert _entry(client, user_id, stream=beta)["count"] == 9

        # And a 404 for a stream that was never created.
        missing = client.get(
            "/api/overlay/leaderboard",
            params={"metric": "likes", "stream": "lb_never_created"},
        )
        assert missing.status_code == 404
        assert "not found" in missing.json()["detail"]
    finally:
        _drop_stream(alpha)
        _drop_stream(beta)


def test_deleting_a_stream_removes_its_counters(client):
    stream = "lb_cascade"
    _ensure_stream(stream)
    user_id = "lb_cascade_user"
    _send(client, [_frame("like", user_id, stream, {"like_count": 6})])
    assert _activity_rows(stream, user_id) is not None

    deleted = client.delete(f"/api/streams/{stream}", headers=AUTH)
    assert deleted.status_code == 200, deleted.text
    assert _activity_rows(stream, user_id) is None
    gone = client.get(
        "/api/overlay/leaderboard",
        params={"metric": "likes", "stream": stream},
    )
    assert gone.status_code == 404


def test_avatar_url_is_the_stored_picture_or_null(client):
    with_avatar = "lb_avatar_user"
    without_avatar = "lb_no_avatar_user"
    _send(
        client,
        [
            _frame("like", with_avatar, data={"like_count": 2}, avatar="https://cdn/x.jpg"),
            _frame("like", without_avatar, data={"like_count": 1}),
        ],
    )
    assert _entry(client, with_avatar)["avatar_url"] == "https://cdn/x.jpg"
    assert _entry(client, without_avatar)["avatar_url"] is None


def test_metrics_limit_and_unknown_metric(client):
    assert (
        client.get(
            "/api/overlay/leaderboard", params={"metric": "nonsense"}
        ).status_code
        == 422
    )
    assert (
        client.get(
            "/api/overlay/leaderboard", params={"metric": "likes", "limit": 0}
        ).status_code
        == 422
    )
    assert (
        client.get(
            "/api/overlay/leaderboard", params={"metric": "likes", "limit": 21}
        ).status_code
        == 422
    )
    # Default limit is 5.
    body = client.get("/api/overlay/leaderboard").json()
    assert len(body["entries"]) <= 5


def test_reset_clears_the_chosen_metric_and_reports_it(client):
    stream = "lb_reset"
    _ensure_stream(stream)
    try:
        _send(
            client,
            [
                _frame("like", "lb_reset_like", stream, {"like_count": 5}),
                _frame("chat", "lb_reset_chat", stream, {"comment": "hi"}),
            ],
        )
        response = client.post(
            "/api/overlay/leaderboard/reset",
            params={"stream": stream, "metric": "likes"},
        )
        assert response.status_code == 200, response.text
        cleared = response.json()
        assert cleared["stream_id"] == stream
        assert cleared["cleared"] == {"likes": 5}

        assert _entry(client, "lb_reset_like", stream=stream) is None
        assert _entry(client, "lb_reset_chat", metric="comments", stream=stream)["count"] == 1

        all_cleared = client.post(
            "/api/overlay/leaderboard/reset",
            params={"stream": stream, "metric": "all"},
        ).json()
        assert all_cleared["cleared"] == {"likes": 0, "comments": 1}
        assert not _activity_rows(stream, "lb_reset_chat")

        missing = client.post(
            "/api/overlay/leaderboard/reset",
            params={"stream": "lb_reset_missing", "metric": "likes"},
        )
        assert missing.status_code == 404
    finally:
        _drop_stream(stream)


def test_numeric_user_id_on_the_live_socket_lands_as_digits(client):
    """A JSON-number id must land, not reject the frame and empty the board."""
    raw_id = 1234567890123456789
    _send(
        client,
        [
            {
                "event_type": "like",
                "timestamp": time.time(),
                "user_id": raw_id,
                "username": "numeric_id_user",
                "display_name": "Numeric",
                "data": {"like_count": 4},
                "is_simulated": False,
                "stream_id": "default",
            }
        ],
    )
    expected = "1234567890123456789"
    with get_connection() as conn:
        event = conn.execute(
            "SELECT user_id FROM events WHERE user_id = ?", (expected,)
        ).fetchone()
        activity = conn.execute(
            "SELECT likes FROM viewer_activity WHERE user_id = ?", (expected,)
        ).fetchone()
        points = conn.execute(
            "SELECT 1 FROM user_points WHERE user_id = ?", (expected,)
        ).fetchone()
    assert event is not None, "the numeric frame was dropped before the events table"
    assert event["user_id"] == expected
    assert activity is not None and activity["likes"] == 4
    assert points is not None, "points write for the numeric id is missing"
    assert _entry(client, expected)["count"] == 4


def test_migration_is_idempotent_and_version_is_eight(tmp_path):
    db_path = str(tmp_path / "lb_migration.db")
    init_db(db_path)
    init_db(db_path)

    with sqlite3.connect(db_path) as conn:
        version = conn.execute(
            "SELECT value FROM schema_meta WHERE key = 'schema_version'"
        ).fetchone()[0]
        assert version == "8"
        columns = {row[1] for row in conn.execute("PRAGMA table_info(viewer_activity)")}
        assert {"stream_id", "user_id", "likes", "comments", "updated_at"} <= columns
        indexes = {row[1] for row in conn.execute("PRAGMA index_list(viewer_activity)")}
        assert any("like" in name for name in indexes)
        assert any("comment" in name for name in indexes)
