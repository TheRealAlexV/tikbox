"""Advanced filters on ``GET /api/events`` and ``GET /api/events/stats``.

The event log is the operator's one window into stored history, and the
frontend was built against a fixed contract: a bare array plus an
``X-Next-Cursor`` header, AND-combined filters, and a stats roll-up that shares
the exact same ``WHERE`` as the feed so the two can never disagree.

These tests pin that contract. They deliberately seed a scoped stream so the
session-wide temp database (which every other suite also writes to) cannot make
a count flaky.
"""

import json
import time

import pytest
from fastapi.testclient import TestClient

from backend.app.db import get_connection
from backend.app.main import app

STREAM = "filters-test"
CURSOR_STREAM = "filters-cursor-test"
BAD_STREAM = "filters-bad-payload-test"
OTHER_STREAM = "filters-other-stream"

# One frozen instant, so ranges and the default 24 h stats window are stable.
NOW = time.time()


@pytest.fixture(scope="module")
def client():
    with TestClient(app) as c:
        yield c


def _payload(event_id, event_type, when, user_id, username, display_name, data):
    return {
        "id": event_id,
        "event_type": event_type,
        "timestamp": when,
        "user_id": user_id,
        "username": username,
        "display_name": display_name,
        "data": data,
    }


def _insert(conn, stream_id, event_id, event_type, when, user_id, username,
            display_name, data, raw_override=None):
    raw = raw_override
    if raw is None:
        raw = json.dumps(_payload(event_id, event_type, when, user_id,
                                  username, display_name, data))
    conn.execute(
        "INSERT OR REPLACE INTO events "
        "(id, event_type, timestamp, user_id, username, display_name, "
        "raw_payload, processed, is_simulated, stream_id) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, 1, 0, ?)",
        (event_id, event_type, when, user_id, username, display_name, raw,
         stream_id),
    )


@pytest.fixture(scope="module", autouse=True)
def seeded(client):
    with get_connection() as conn:
        for sid in (STREAM, CURSOR_STREAM, BAD_STREAM, OTHER_STREAM):
            conn.execute("DELETE FROM events WHERE stream_id = ?", (sid,))

        rows = [
            # chat
            ("f1", "chat", NOW - 10, "u1", "alice", "Alice",
             {"comment": "hello world", "is_command": False}),
            ("f2", "chat", NOW - 20, "u2", "bob", "Bobby",
             {"comment": "100% pure"}),
            ("f3", "chat", NOW - 30, "u3", "carol", "Carol",
             {"comment": "a_b test"}),
            ("f4", "chat", NOW - 40, "u2", "bob", "Bobby",
             {"comment": "!help", "is_command": True}),
            # gift
            ("f5", "gift", NOW - 50, "u1", "alice", "Alice",
             {"gift_name": "Rose", "diamond_count": 1, "repeat_count": 1}),
            ("f6", "gift", NOW - 60, "u2", "bob", "Bobby",
             {"gift_name": "Galaxy", "diamond_count": 1000, "repeat_count": 3}),
            ("f7", "gift", NOW - 70, "u3", "carol", "Carol",
             {"gift_name": "Rose", "repeat_count": 2}),  # no diamond_count
            # like
            ("f8", "like", NOW - 80, "u1", "alice", "Alice",
             {"like_count": 5, "total_likes": 500}),
            ("f9", "like", NOW - 90, "u2", "bob", "Bobby",
             {"like_count": 10, "total_likes": 88410}),
            # follow
            ("f10", "follow", NOW - 100, "u4", "dave", "Dave", {}),
        ]
        for event_id, etype, when, uid, uname, dname, data in rows:
            _insert(conn, STREAM, event_id, etype, when, uid, uname, dname, data)

        # Duplicate timestamps for keyset paging.
        for n in range(1, 6):
            _insert(conn, CURSOR_STREAM, f"c{n}", "chat", NOW - 300,
                    f"cu{n}", f"cuser{n}", f"Cuser {n}", {"comment": f"m{n}"})

        # Payloads that are not valid JSON, or are JSON but hold no data.
        _insert(conn, BAD_STREAM, "b1", "chat", NOW - 10, "b", "b", "b", {},
                raw_override="")
        _insert(conn, BAD_STREAM, "b2", "gift", NOW - 20, "b", "b", "b", {},
                raw_override="{}")
        _insert(conn, BAD_STREAM, "b3", "gift", NOW - 30, "b", "b", "b", {},
                raw_override="not json")

        # A stream the stats scoped query must ignore.
        _insert(conn, OTHER_STREAM, "o1", "gift", NOW - 10, "o", "o", "O",
                {"gift_name": "Rose", "diamond_count": 5, "repeat_count": 1})
        conn.commit()
        yield
        for sid in (STREAM, CURSOR_STREAM, BAD_STREAM, OTHER_STREAM):
            conn.execute("DELETE FROM events WHERE stream_id = ?", (sid,))
        conn.commit()


def _events(client, params):
    r = client.get("/api/events", params=params)
    assert r.status_code == 200, r.text
    return r.json()


def _ids(rows):
    return [row["id"] for row in rows]


# ---------------------------------------------------------------- filters ---

def test_stream_filter_returns_only_that_stream(client):
    rows = _events(client, [("stream", STREAM), ("limit", 200)])
    assert rows, "seed returned nothing"
    assert all(row["stream_id"] == STREAM for row in rows)
    assert set(_ids(rows)) == {f"f{n}" for n in range(1, 11)}


def test_event_type_repeatable_and_comma(client):
    repeated = _events(client, [("stream", STREAM), ("limit", 200),
                                ("event_type", "chat"), ("event_type", "gift")])
    assert set(_ids(repeated)) == {f"f{n}" for n in range(1, 8)}

    comma = _events(client, [("stream", STREAM), ("limit", 200),
                             ("event_type", "chat,follow")])
    assert set(_ids(comma)) == {"f1", "f2", "f3", "f4", "f10"}


def test_q_is_case_insensitive_substring_and_implies_chat(client):
    rows = _events(client, [("stream", STREAM), ("limit", 200),
                            ("q", "HELLO")])
    assert _ids(rows) == ["f1"]


def test_q_treats_percent_as_a_literal_not_a_wildcard(client):
    rows = _events(client, [("stream", STREAM), ("limit", 200), ("q", "%")])
    assert _ids(rows) == ["f2"], "an unescaped % matches every row"


def test_q_treats_underscore_as_a_literal_not_a_wildcard(client):
    rows = _events(client, [("stream", STREAM), ("limit", 200), ("q", "_")])
    assert _ids(rows) == ["f3"], "an unescaped _ matches any single character"


def test_q_without_chat_in_event_type_is_a_400(client):
    r = client.get("/api/events", params=[("stream", STREAM),
                                          ("q", "hello"),
                                          ("event_type", "gift")])
    assert r.status_code == 400


def test_user_matches_username_display_name_or_id(client):
    rows = _events(client, [("stream", STREAM), ("limit", 200), ("user", "bobb")])
    assert set(_ids(rows)) == {"f2", "f4", "f6", "f9"}


def test_user_id_is_an_exact_match(client):
    rows = _events(client, [("stream", STREAM), ("limit", 200),
                            ("user_id", "u1"), ("event_type", "chat")])
    assert _ids(rows) == ["f1"]


def test_gift_filter_is_exact_name(client):
    rows = _events(client, [("stream", STREAM), ("limit", 200), ("gift", "Rose")])
    assert set(_ids(rows)) == {"f5", "f7"}


def test_min_diamonds_excludes_null_and_non_numeric(client):
    rows = _events(client, [("stream", STREAM), ("limit", 200),
                            ("min_diamonds", 100)])
    assert _ids(rows) == ["f6"], "f7 has no diamond_count and must not match"


def test_repeat_range(client):
    rows = _events(client, [("stream", STREAM), ("limit", 200),
                            ("min_repeat", 2)])
    assert set(_ids(rows)) == {"f6", "f7"}


def test_like_range(client):
    rows = _events(client, [("stream", STREAM), ("limit", 200),
                            ("min_like", 10)])
    assert _ids(rows) == ["f9"]


def test_is_command_true_and_false_are_null_safe(client):
    true_rows = _events(client, [("stream", STREAM), ("limit", 200),
                                 ("is_command", "true")])
    assert _ids(true_rows) == ["f4"]

    false_rows = _events(client, [("stream", STREAM), ("limit", 200),
                                  ("is_command", "false")])
    # Chat with no key (f2, f3) is "not 1", so it is included; f1 stores false.
    assert set(_ids(false_rows)) == {"f1", "f2", "f3"}


def test_malformed_payload_does_not_break_filters(client):
    rows = _events(client, [("stream", BAD_STREAM), ("limit", 200),
                            ("q", "x"), ("min_diamonds", 0), ("gift", "Rose")])
    assert isinstance(rows, list)  # no 500, no rows matched
    assert rows == []

    unfiltered = _events(client, [("stream", BAD_STREAM), ("limit", 200)])
    assert set(_ids(unfiltered)) == {"b1", "b2", "b3"}


def test_order_asc_is_oldest_first(client):
    rows = _events(client, [("stream", STREAM), ("limit", 200), ("order", "asc")])
    assert _ids(rows) == [f"f{n}" for n in range(10, 0, -1)]


def test_response_is_a_bare_array(client):
    r = client.get("/api/events", params={"stream": STREAM, "limit": 5})
    assert r.status_code == 200
    assert isinstance(r.json(), list)


# ---------------------------------------------------------------- paging ---

def _page_all(client, stream_id, order, limit):
    seen = []
    cursor = None
    for _ in range(20):
        params = [("stream", stream_id), ("limit", limit), ("order", order)]
        if cursor:
            params.append(("cursor", cursor))
        r = client.get("/api/events", params=params)
        assert r.status_code == 200, r.text
        seen.extend(_ids(r.json()))
        cursor = r.headers.get("X-Next-Cursor")
        if not cursor:
            break
    return seen


def test_cursor_paging_with_duplicate_timestamps_has_no_gap_or_dup_desc(client):
    seen = _page_all(client, CURSOR_STREAM, "desc", 2)
    assert seen == ["c5", "c4", "c3", "c2", "c1"]


def test_cursor_paging_with_duplicate_timestamps_asc(client):
    seen = _page_all(client, CURSOR_STREAM, "asc", 2)
    assert seen == ["c1", "c2", "c3", "c4", "c5"]


# ------------------------------------------------------------- validation ---

@pytest.mark.parametrize("params", [
    [("event_type", "bogus")],
    [("min_diamonds", "abc")],
    [("min_diamonds", "1.5")],
    [("min_diamonds", 10), ("max_diamonds", 5)],
    [("since", 100), ("until", 100)],
    [("since", 200), ("until", 100)],
    [("cursor", "not-base64!!")],
    [("order", "up")],
    [("limit", 201)],
    [("limit", 0)],
    [("is_command", "maybe")],
    [("last", "0m")],
    [("last", "8d")],
    [("last", "3x")],
    [("last", "5m"), ("since", 123)],
])
def test_invalid_parameters_are_400(client, params):
    r = client.get("/api/events", params=params)
    assert r.status_code == 400, (params, r.status_code, r.text)


def test_last_window_returns_recent_rows(client):
    rows = _events(client, [("stream", STREAM), ("limit", 200), ("last", "1h")])
    assert set(_ids(rows)) == {f"f{n}" for n in range(1, 11)}


# ----------------------------------------------------------------- stats ---

def _stats(client, params):
    r = client.get("/api/events/stats", params=params)
    assert r.status_code == 200, r.text
    return r.json()


def test_stats_by_type_sums_to_total(client):
    stats = _stats(client, [("stream", STREAM)])
    assert set(stats["by_type"]) == {
        "chat", "gift", "like", "follow", "subscribe", "share", "join",
        # Co-host / guest-box types travel with the same contract: always
        # present, zero when the window holds none.
        "guest_join", "guest_leave", "cohost_start", "cohost_end"}
    assert stats["by_type"]["chat"] == 4
    assert stats["by_type"]["gift"] == 3
    assert stats["by_type"]["like"] == 2
    assert stats["by_type"]["follow"] == 1
    assert stats["by_type"]["subscribe"] == 0
    assert sum(stats["by_type"].values()) == stats["total"] == 10


def test_stats_ignores_other_streams(client):
    stats = _stats(client, [("stream", STREAM)])
    assert stats["by_type"]["gift"] == 3, "other stream's gift leaked in"


def test_stats_by_gift_and_likes(client):
    stats = _stats(client, [("stream", STREAM)])
    gifts = {g["gift_name"]: g for g in stats["by_gift"]}
    assert gifts["Rose"]["frames"] == 2
    assert gifts["Rose"]["diamonds"] == 1, "a NULL diamond_count adds nothing"
    assert gifts["Rose"]["repeat_sum"] == 3
    assert gifts["Galaxy"]["diamonds"] == 1000
    assert stats["like_increment_total"] == 15
    assert stats["like_room_max"] == 88410


def test_stats_has_range_and_is_not_capped_by_default(client):
    stats = _stats(client, [("stream", STREAM)])
    assert stats["capped"] is False
    assert stats["range"]["until"] > stats["range"]["since"]


def test_stats_marks_a_window_over_seven_days_as_capped(client):
    stats = _stats(client, [("stream", STREAM),
                            ("since", NOW - 8 * 86400), ("until", NOW)])
    assert stats["capped"] is True


def test_stats_respects_filters(client):
    stats = _stats(client, [("stream", STREAM), ("event_type", "gift")])
    assert stats["by_type"]["gift"] == 3
    assert stats["by_type"]["chat"] == 0
    assert sum(stats["by_type"].values()) == stats["total"] == 3
