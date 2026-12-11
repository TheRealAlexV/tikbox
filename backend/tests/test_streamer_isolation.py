"""The streamer surface is read-only and scoped to one stream.

The weight here is isolation, not features. The stream id used by every
``/api/my`` read comes from the authenticated principal alone: these tests send
the *other* stream's id as a query parameter, a body field and a header and
assert the answer does not move. The last group pins the two authorities
streamer and operator as separate: neither cookie works on the other's routes,
and the served page holds no control that writes.

Fixture: two streams A and B, one owner row each, and one event per stream with
distinct usernames so a leak is visible by name, not by count.
"""

from __future__ import annotations

import json
import re
import time
import uuid

import pytest
from fastapi.testclient import TestClient

from backend.app import auth, authbotlive_oauth, config
from backend.app.db import get_connection
from backend.app.main import app
from backend.app.streamer_auth import COOKIE_NAME, mint_streamer_session

SECRET = "c" * 64
OPERATOR_SECRET = "d" * 64
OPEN_A = "openid_streamer_a"
OPEN_B = "openid_streamer_b"
SECRET_NEEDLES = ("euler_api_key", "TIKBOX_", "raw_payload", "api_key")
# A 32-byte hex value is the shape of every secret this backend mints or stores.
HEX_KEY = re.compile(r"\b[0-9a-fA-F]{64}\b")


def _insert_stream(conn, stream_id: str, handle: str) -> None:
    now = time.time()
    conn.execute(
        "INSERT INTO streams (id, display_name, streamer_handle, enabled, sort_order, "
        "created_at, updated_at) VALUES (?, ?, ?, 1, 0, ?, ?)",
        (stream_id, f"Room {stream_id.upper()}", handle, now, now),
    )


def _insert_event(conn, event_id: str, stream_id: str, username: str, ts: float,
                  event_type: str = "chat", payload: dict | None = None) -> None:
    conn.execute(
        "INSERT INTO events (id, event_type, timestamp, user_id, username, "
        "display_name, raw_payload, processed, stream_id) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, 0, ?)",
        (
            event_id,
            event_type,
            ts,
            f"uid_{username}",
            username,
            username,
            json.dumps(payload or {"data": {"comment": f"hi from {username}"}}),
            stream_id,
        ),
    )


def _clean() -> None:
    with get_connection() as conn:
        for stream_id in ("a", "b"):
            conn.execute("DELETE FROM stream_owners WHERE stream_id = ?", (stream_id,))
            conn.execute("DELETE FROM stream_viewers WHERE stream_id = ?", (stream_id,))
            conn.execute("DELETE FROM events WHERE stream_id = ?", (stream_id,))
            conn.execute("DELETE FROM streams WHERE id = ?", (stream_id,))
        conn.execute(
            "DELETE FROM stream_owners WHERE open_id IN (?, ?)", (OPEN_A, OPEN_B)
        )
        conn.commit()


@pytest.fixture
def isolate(monkeypatch):
    monkeypatch.setattr(config, "TIKBOX_STREAMER_SESSION_SECRET", SECRET)
    monkeypatch.setattr(config, "TIKBOX_OWNER_EMAIL", "owner@example.com", raising=False)
    monkeypatch.setattr(config, "TIKBOX_SESSION_SECRET", OPERATOR_SECRET, raising=False)
    with TestClient(app) as client:
        _clean()
        now = time.time()
        with get_connection() as conn:
            _insert_stream(conn, "a", "handle_a")
            _insert_stream(conn, "b", "handle_b")
            conn.execute(
                "INSERT INTO stream_owners (open_id, stream_id, granted_at, granted_by) "
                "VALUES (?, 'a', ?, 'operator')", (OPEN_A, now),
            )
            conn.execute(
                "INSERT INTO stream_owners (open_id, stream_id, granted_at, granted_by) "
                "VALUES (?, 'b', ?, 'operator')", (OPEN_B, now),
            )
            _insert_event(conn, str(uuid.uuid4()), "a", "only_in_A", now - 30)
            _insert_event(conn, str(uuid.uuid4()), "b", "only_in_B", now - 20)
            conn.commit()
        yield client
        _clean()


def _cookie(open_id: str) -> dict:
    return {COOKIE_NAME: mint_streamer_session(open_id)}


def _usernames(body) -> set:
    return {row["username"] for row in body}


# ---------------------------------------------------------------------------
# Scoping: the session decides the stream, nothing the caller can send
# ---------------------------------------------------------------------------


def test_my_events_returns_only_session_stream_rows(isolate):
    body = isolate.get("/api/my/events?limit=200", cookies=_cookie(OPEN_A)).json()
    usernames = _usernames(body)
    assert "only_in_A" in usernames
    assert "only_in_B" not in usernames
    assert {row["stream_id"] for row in body} == {"a"}


def test_my_events_ignores_stream_query_param(isolate):
    plain = isolate.get("/api/my/events?limit=200", cookies=_cookie(OPEN_A)).json()
    lied = isolate.get(
        "/api/my/events?limit=200&stream=B&stream_id=b", cookies=_cookie(OPEN_A)
    ).json()
    assert lied == plain
    assert "only_in_B" not in _usernames(lied)


def test_my_events_ignores_stream_id_body_and_header(isolate):
    plain = isolate.get("/api/my/events?limit=200", cookies=_cookie(OPEN_A)).json()
    lied = isolate.request(
        "GET",
        "/api/my/events?limit=200",
        cookies=_cookie(OPEN_A),
        headers={"X-Stream-Id": "b"},
        json={"stream_id": "b", "stream": "b"},
    ).json()
    assert lied == plain
    assert "only_in_B" not in _usernames(lied)


def test_my_stats_never_aggregates_other_stream(isolate):
    with get_connection() as conn:
        now = time.time()
        _insert_event(conn, "a-extra-1", "a", "only_in_A", now - 25)
        _insert_event(conn, "a-extra-2", "a", "only_in_A", now - 15)
        for i in range(997):
            _insert_event(conn, f"b-bulk-{i}", "b", "only_in_B", now - 5)
        conn.commit()
    stats = isolate.get("/api/my/stats", cookies=_cookie(OPEN_A)).json()
    assert stats["total"] == 3
    assert stats["by_type"]["chat"] == 3
    assert isolate.get("/api/my/summary", cookies=_cookie(OPEN_A)).json()["stats"]["total"] == 3
    assert OPEN_B not in json.dumps(stats)


def test_my_summary_scoped_to_session_stream(isolate):
    with get_connection() as conn:
        conn.execute(
            "INSERT OR REPLACE INTO stream_viewers (stream_id, viewers, peak, "
            "total_users, anonymous, updated_at) VALUES ('a', 12, 40, 9, 3, ?)",
            (time.time(),),
        )
        conn.execute(
            "INSERT OR REPLACE INTO stream_viewers (stream_id, viewers, peak, "
            "total_users, anonymous, updated_at) VALUES ('b', 999, 999, 999, 999, ?)",
            (time.time(),),
        )
        conn.commit()
    summary = isolate.get("/api/my/summary", cookies=_cookie(OPEN_A)).json()
    assert summary["stream"]["id"] == "a"
    assert summary["stream"]["streamer_handle"] == "handle_a"
    assert summary["live"] is True
    assert summary["viewers"]["count"] == 12
    assert summary["viewers"]["peak"] == 40
    assert abs(summary["viewers"]["updated_at"] - time.time()) < 5
    assert summary["stats"]["total"] == 1


# ---------------------------------------------------------------------------
# Refusals
# ---------------------------------------------------------------------------


def test_my_routes_403_without_streamer_cookie(isolate):
    for path in ("/api/my/summary", "/api/my/events", "/api/my/stats"):
        assert isolate.get(path).status_code == 403, path


def test_my_routes_403_when_ownership_revoked(isolate):
    cookie = _cookie(OPEN_A)
    assert isolate.get("/api/my/summary", cookies=cookie).status_code == 200
    with get_connection() as conn:
        conn.execute("DELETE FROM stream_owners WHERE open_id = ?", (OPEN_A,))
        conn.commit()
    for path in ("/api/my/summary", "/api/my/events", "/api/my/stats"):
        assert isolate.get(path, cookies=cookie).status_code == 403, path


def test_my_routes_403_when_open_id_never_claimed(isolate):
    never = "openid_never_claimed_" + uuid.uuid4().hex
    cookie = _cookie(never)
    for path in ("/api/my/summary", "/api/my/events", "/api/my/stats"):
        assert isolate.get(path, cookies=cookie).status_code == 403, path


def test_my_routes_never_return_secrets(isolate):
    with get_connection() as conn:
        conn.execute(
            "UPDATE streams SET euler_api_key = ? WHERE id = 'a'",
            ("e" * 64,),
        )
        conn.execute(
            "INSERT OR REPLACE INTO stream_viewers (stream_id, viewers, peak, "
            "total_users, anonymous, updated_at) VALUES ('a', 5, 8, 4, 1, ?)",
            (time.time(),),
        )
        conn.commit()
    cookie = _cookie(OPEN_A)
    summary = isolate.get("/api/my/summary", cookies=cookie).json()
    stats = isolate.get("/api/my/stats", cookies=cookie).json()
    events = isolate.get("/api/my/events", cookies=cookie).json()

    assert set(summary) == {"stream", "live", "viewers", "stats"}
    assert set(summary["stream"]) == {"id", "display_name", "streamer_handle"}
    assert set(summary["viewers"]) == {"count", "peak", "updated_at"}
    assert set(stats) == {
        "total", "by_type", "like_increment_total", "like_room_max",
        "by_gift", "range", "capped", "since", "until", "unique_viewers",
    }
    for gift in stats["by_gift"]:
        assert set(gift) == {"gift_name", "frames", "diamonds", "repeat_sum"}

    # The event rows are the stream's own log, in the same shape /api/events
    # serves; whitelisting them keeps the storage internals (a key column, a
    # future column) from riding along into a page.
    for row in events:
        assert set(row) <= {
            "id", "event_type", "timestamp", "user_id", "username",
            "display_name", "raw_payload", "processed", "stream_id",
            # Where the row's username came from (roster/frame/history/none):
            # a viewer-facing field, deliberately whitelisted.
            "name_source",
            # Inferred Heart Me state (source: "inferred"); a viewer-facing
            # field, not a storage internal, so it is whitelisted on purpose.
            "heart_me",
        }

    for body in (summary, stats):
        text = json.dumps(body)
        for needle in SECRET_NEEDLES:
            assert needle not in text, f"{needle!r} leaked into {type(body)}"
        assert not HEX_KEY.search(text)
    text = json.dumps(events)
    for needle in ("euler_api_key", "TIKBOX_", "api_key"):
        assert needle not in text
    assert "e" * 64 not in text


def test_streamer_cookie_cannot_reach_operator_routes(isolate):
    cookie = _cookie(OPEN_A)
    assert isolate.get("/api/streams", cookies=cookie).status_code == 403
    assert isolate.get("/settings/data", cookies=cookie).status_code == 403
    assert (
        isolate.post(
            "/api/streams",
            cookies=cookie,
            json={"id": "evil", "streamer_handle": "evil"},
        ).status_code
        == 403
    )
    assert isolate.delete("/api/streams/a", cookies=cookie).status_code == 403


def test_operator_cookie_not_accepted_as_streamer(isolate):
    session_value, _ = auth.mint_session(OPERATOR_SECRET, "owner@example.com")
    # Presented as the operator cookie, it opens no /api/my route.
    for path in ("/api/my/summary", "/api/my/events", "/api/my/stats"):
        assert (
            isolate.get(path, cookies={auth.SESSION_COOKIE: session_value}).status_code
            == 403
        ), path
    # Presented *as* the streamer cookie, the operator MAC must not verify: the
    # two families are domain-separated and signed with different secrets.
    for path in ("/api/my/summary", "/api/my/events", "/api/my/stats"):
        assert (
            isolate.get(path, cookies={COOKIE_NAME: session_value}).status_code == 403
        ), path


# ---------------------------------------------------------------------------
# Login and the page
# ---------------------------------------------------------------------------


def test_callback_rejects_replayed_state(isolate, monkeypatch):
    async def fake_login(code):
        return {"open_id": OPEN_A, "display_name": "A", "avatar_url": ""}

    monkeypatch.setattr(authbotlive_oauth, "complete_login", fake_login)
    state = authbotlive_oauth.issue_state()

    first = isolate.get(
        f"/stream/callback?code=one&state={state}", follow_redirects=False
    )
    assert first.status_code == 302
    assert first.headers["location"] == "/stream"
    assert COOKIE_NAME in first.headers.get("set-cookie", "")

    replayed = isolate.get(
        f"/stream/callback?code=one&state={state}", follow_redirects=False
    )
    assert replayed.status_code == 400
    assert COOKIE_NAME not in replayed.headers.get("set-cookie", "")


def test_streamer_page_has_no_mutating_controls(isolate):
    response = isolate.get("/stream", cookies=_cookie(OPEN_A))
    assert response.status_code == 200
    body = response.text
    lowered = body.lower()
    assert "<form" not in lowered
    assert "method=post" not in lowered.replace('"', "").replace("'", "")
    assert "method=\"post\"" not in lowered
