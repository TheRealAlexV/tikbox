"""``GET /api/overlay/event-summary`` aggregates the event log per stream.

The event log used to make the operator read a feed by hand to know how many
likes, comments and gifts a window held. This route answers the same question in
one indexed pass: totals by type, the gift table with real diamond sums (a row
without a readable count contributes 0, never a guessed number), distinct
viewers, and the loudest chatters.

Window semantics: ``day`` is a rolling 24 h, ``hour`` the last hour and
``session`` the last 8 h, all ending at the moment of the request.
"""

import json
import time

import pytest
from fastapi.testclient import TestClient

from backend.app import config
from backend.app.db import get_connection
from backend.app.main import app

HOUR = 3600.0


@pytest.fixture
def client():
    with TestClient(app) as c:
        yield c


def _ensure_stream(conn, stream_id: str, *, enabled: int = 1, sort_order: int = 500):
    now = time.time()
    conn.execute(
        "INSERT OR IGNORE INTO streams "
        "(id, display_name, streamer_handle, enabled, sort_order, created_at, updated_at) "
        "VALUES (?, ?, ?, ?, ?, ?, ?)",
        (stream_id, stream_id, stream_id, enabled, sort_order, now, now),
    )


def _seed(stream_id: str, rows):
    """Insert events: (id, event_type, timestamp, user, gift_name, diamonds)."""
    with get_connection() as conn:
        _ensure_stream(conn, stream_id)
        for event_id, event_type, when, user_id, username, gift, diamonds in rows:
            data = {}
            if gift is not None:
                data["gift_name"] = gift
            if diamonds is not None:
                data["diamond_count"] = diamonds
            payload = {
                "id": event_id,
                "event_type": event_type,
                "timestamp": when,
                "user_id": user_id,
                "username": username,
                "data": data,
            }
            conn.execute(
                "INSERT OR REPLACE INTO events "
                "(id, event_type, timestamp, user_id, username, display_name, "
                "raw_payload, processed, is_simulated, stream_id) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, 1, 0, ?)",
                (
                    event_id,
                    event_type,
                    when,
                    user_id,
                    username,
                    username,
                    json.dumps(payload),
                    stream_id,
                ),
            )
        conn.commit()


@pytest.fixture
def summary_stream():
    stream_id = "summary-test-a"
    yield stream_id
    with get_connection() as conn:
        conn.execute("DELETE FROM events WHERE stream_id = ?", (stream_id,))
        # The stream row is test scaffolding: leaving it behind changes the
        # stream list every other suite asserts on.
        conn.execute("DELETE FROM streams WHERE id = ?", (stream_id,))
        conn.commit()


def _summary(client, stream_id, window="day"):
    response = client.get(
        "/api/overlay/event-summary", params={"stream": stream_id, "window": window}
    )
    assert response.status_code == 200, response.text
    return response.json()


def test_gifts_aggregate_by_name_across_rows(client, summary_stream):
    now = time.time()
    _seed(
        summary_stream,
        [
            ("gs-1", "gift", now - 30, "u1", "Ables", "Heart Me", 1),
            ("gs-2", "gift", now - 20, "u2", "Bella", "Heart Me", 1),
            ("gs-3", "gift", now - 10, "u3", "Cara", "Rose", 5),
        ],
    )
    body = _summary(client, summary_stream)

    gifts = {gift["name"]: gift for gift in body["gifts"]}
    assert gifts["Heart Me"] == {"name": "Heart Me", "count": 2, "diamonds": 2}
    assert gifts["Rose"] == {"name": "Rose", "count": 1, "diamonds": 5}
    # Ordered by diamonds desc, then count desc.
    assert [gift["name"] for gift in body["gifts"]] == ["Rose", "Heart Me"]


def test_null_diamond_count_counts_zero_without_poisoning_the_sum(
    client, summary_stream
):
    now = time.time()
    _seed(
        summary_stream,
        [
            ("gd-1", "gift", now - 30, "u1", "Ables", "Rose", 5),
            ("gd-2", "gift", now - 20, "u2", "Bella", "Rose", None),
        ],
    )
    body = _summary(client, summary_stream)

    assert body["gifts"] == [{"name": "Rose", "count": 2, "diamonds": 5}]


def test_window_filters_events(client, summary_stream):
    now = time.time()
    _seed(
        summary_stream,
        [
            ("gw-1", "chat", now - 60, "u1", "Ables", None, None),  # last minute
            ("gw-2", "chat", now - 2 * HOUR, "u2", "Bella", None, None),  # 2 h
            ("gw-3", "chat", now - 10 * HOUR, "u3", "Cara", None, None),  # 10 h
            ("gw-4", "chat", now - 25 * HOUR, "u4", "Dora", None, None),  # 25 h
        ],
    )

    hour = _summary(client, summary_stream, window="hour")
    assert hour["total"] == 1
    assert hour["window"]["kind"] == "hour"
    assert hour["window"]["until"] - hour["window"]["since"] == pytest.approx(HOUR)

    session = _summary(client, summary_stream, window="session")
    assert session["total"] == 2
    assert session["window"]["until"] - session["window"]["since"] == pytest.approx(
        8 * HOUR
    )

    day = _summary(client, summary_stream, window="day")
    assert day["total"] == 3
    assert day["window"]["until"] - day["window"]["since"] == pytest.approx(24 * HOUR)
    assert day["last_event_at"] == pytest.approx(now - 60, abs=5)


def test_by_type_totals_equal_total_and_viewers_are_distinct(client, summary_stream):
    now = time.time()
    _seed(
        summary_stream,
        [
            ("gb-1", "like", now - 40, "u1", "Ables", None, None),
            ("gb-2", "like", now - 30, "u1", "Ables", None, None),
            ("gb-3", "chat", now - 20, "u2", "Bella", None, None),
            ("gb-4", "gift", now - 10, "u1", "Ables", "Rose", 1),
        ],
    )
    body = _summary(client, summary_stream)

    assert body["total"] == 4
    assert sum(body["by_type"].values()) == body["total"]
    assert body["by_type"] == {"like": 2, "chat": 1, "gift": 1}
    assert body["unique_viewers"] == 2
    assert body["top_chatters"] == [{"user": "Bella", "count": 1}]


def test_absent_stream_resolves_to_the_enabled_one(client, summary_stream):
    streams = client.get("/api/overlay/streams").json()
    first_enabled = next(row["id"] for row in streams if row["enabled"])

    now = time.time()
    _seed(
        first_enabled,
        [("gsd-1", "chat", now - 5, "u9", "Zed", None, None)],
    )
    try:
        response = client.get("/api/overlay/event-summary")
        assert response.status_code == 200, response.text
        body = response.json()
        assert body["stream_id"] == first_enabled
        assert body["total"] >= 1
        assert body["window"]["kind"] == "day"
    finally:
        with get_connection() as conn:
            conn.execute("DELETE FROM events WHERE id = 'gsd-1'")
            conn.commit()


def test_unknown_stream_is_404_with_the_existing_message(client):
    response = client.get(
        "/api/overlay/event-summary", params={"stream": "no-such-stream"}
    )
    assert response.status_code == 404
    assert response.json()["detail"] == (
        "stream 'no-such-stream' not found; create it first via /api/streams"
    )


def test_empty_window_returns_zeroes(client, summary_stream):
    _seed(summary_stream, [])
    body = _summary(client, summary_stream, window="hour")
    assert body["total"] == 0
    assert body["by_type"] == {}
    assert body["gifts"] == []
    assert body["top_chatters"] == []
    assert body["unique_viewers"] == 0
    assert body["last_event_at"] is None


def _seed_likes(stream_id: str, rows):
    """Insert like events: (id, timestamp, user, like_count, total_likes).

    ``total_likes`` is the cumulative room total proto v3 puts on
    ``WebcastLikeMessage.total``; ``None`` means the frame carried no total at
    all (every pre-fix row, and any frame without it).
    """
    with get_connection() as conn:
        _ensure_stream(conn, stream_id)
        for event_id, when, user_id, like_count, total_likes in rows:
            data = {"like_count": like_count}
            if total_likes is not None:
                data["total_likes"] = total_likes
            payload = {
                "id": event_id,
                "event_type": "like",
                "timestamp": when,
                "user_id": user_id,
                "username": user_id,
                "data": data,
            }
            conn.execute(
                "INSERT OR REPLACE INTO events "
                "(id, event_type, timestamp, user_id, username, display_name, "
                "raw_payload, processed, is_simulated, stream_id) "
                "VALUES (?, 'like', ?, ?, ?, ?, ?, 1, 0, ?)",
                (
                    event_id,
                    when,
                    user_id,
                    user_id,
                    user_id,
                    json.dumps(payload),
                    stream_id,
                ),
            )
        conn.commit()


def test_likes_total_is_the_max_cumulative_total_in_the_window(
    client, summary_stream
):
    now = time.time()
    _seed_likes(
        summary_stream,
        [
            ("lt-1", now - 30, "lu1", 7, 100),
            ("lt-2", now - 20, "lu2", 3, 250),
            ("lt-3", now - 20, "lu2", 3, None),
        ],
    )
    body = _summary(client, summary_stream)
    # total is monotonic per room, so the max in the window is the room total at
    # the end of it. ``by_type.like`` stays a FRAME count (3 rows, 13 likes).
    assert body["likes_total"] == 250
    assert body["by_type"]["like"] == 3


def test_likes_total_is_null_when_no_like_row_carries_a_total(
    client, summary_stream
):
    now = time.time()
    # Pre-fix shape: total_likes 0 on every row (and one row with none at all).
    # 0 would claim "this room had 0 likes", which is not what happened, so it
    # reads as unknown.
    _seed_likes(
        summary_stream,
        [
            ("lt-4", now - 30, "lu1", 1, 0),
            ("lt-5", now - 20, "lu2", 1, None),
        ],
    )
    body = _summary(client, summary_stream)
    assert body["likes_total"] is None


def test_likes_total_ignores_rows_outside_the_window(client, summary_stream):
    now = time.time()
    _seed_likes(
        summary_stream,
        [
            ("lt-6", now - 7200, "lu1", 4, 999),
            ("lt-7", now - 60, "lu1", 2, 5),
        ],
    )
    assert _summary(client, summary_stream, window="hour")["likes_total"] == 5
    assert _summary(client, summary_stream, window="day")["likes_total"] == 999


def test_empty_window_reports_no_likes_total(client, summary_stream):
    _seed(summary_stream, [])
    assert _summary(client, summary_stream, window="hour")["likes_total"] is None

def test_anonymous_read_is_401_when_the_log_switch_is_on(
    client, summary_stream, monkeypatch
):
    """The same rows, so the same gate: /api/events is 401, so are the counts.

    This is the leak the switch was meant to close -- an aggregate read of the
    log is still a read of the log. Mirrors the /api/events gate test in
    test_tenant_isolation.py, without the tenant scaffolding.
    """
    monkeypatch.setattr(config, "TIKBOX_REQUIRE_SCOPE", False, raising=False)
    monkeypatch.setattr(config, "TIKBOX_EVENTS_REQUIRE_SESSION", True, raising=False)
    response = client.get("/api/overlay/event-summary")
    assert response.status_code == 401
    assert response.json() == {"detail": "login required"}

def test_anonymous_read_stays_200_when_the_switch_is_off(
    client, summary_stream, monkeypatch
):
    monkeypatch.setattr(config, "TIKBOX_REQUIRE_SCOPE", False, raising=False)
    monkeypatch.setattr(config, "TIKBOX_EVENTS_REQUIRE_SESSION", False, raising=False)
    assert client.get("/api/overlay/event-summary").status_code == 200
