"""Tenant isolation at the read routes.

The subject is one rule, stated once in ``backend/app/scoping.py``: the stream
a request may read comes from server-side state (a cookie, or a query parameter
naming a key whose hash is in the database) and never from anything the caller
asserts. These tests drive the real app and send every request **twice**: once
with the correct credential and once with the same credential pointed at the
other stream. A refusal is only a refusal if the same route answers 200/OK for
the caller's own stream.

Two streams, on purpose: ``b`` sorts *before* ``a``, so "the first enabled
stream" is ``b``. Any answer that returns ``b`` to a credential scoped to ``a``
is a leak this suite can see, not a coincidence it can miss.

The two flag semantics are pinned separately:

* ``TIKBOX_REQUIRE_SCOPE=true``  -- no credential is refused: JSON reads answer
  401 ``{"detail": "login required"}`` and ``/events`` redirects to the login.
* ``TIKBOX_REQUIRE_SCOPE=false`` -- no NEW refusals for an anonymous caller.
  It never means "no filtering": a credential that names one stream is still
  narrowed, and still refused when it asks for another.
"""

from __future__ import annotations

import csv
import io
import json
import time

import pytest
from fastapi.testclient import TestClient

from backend.app import auth, config, streamaccess
from backend.app.db import get_connection
from backend.app.main import app
from backend.app.routers import streamaccess as streamaccess_routes
from backend.app.tts_engine import tts_engine_instance

SECRET = "e" * 64
OPERATOR_SECRET = "f" * 64
OWNER = "owner@example.com"
CODE_A = "the-code-for-stream-a"
CODE_DISABLED = "the-code-for-a-disabled-stream"

A_EVENT_ID = "evt-tenant-a"
B_EVENT_ID = "evt-tenant-b"


# ---------------------------------------------------------------------------
# Fixture: two streams, one row each, a code for `a`, keys for `a`
# ---------------------------------------------------------------------------

def _clean() -> None:
    with get_connection() as conn:
        for stream_id in ("a", "b", "c-disabled"):
            conn.execute("DELETE FROM events WHERE stream_id = ?", (stream_id,))
            conn.execute("DELETE FROM viewer_activity WHERE stream_id = ?", (stream_id,))
            conn.execute("DELETE FROM user_points WHERE stream_id = ?", (stream_id,))
            conn.execute("DELETE FROM stream_owners WHERE stream_id = ?", (stream_id,))
            conn.execute("DELETE FROM stream_viewers WHERE stream_id = ?", (stream_id,))
            conn.execute(
                "DELETE FROM stream_overlay_keys WHERE stream_id = ?", (stream_id,)
            )
            conn.execute("DELETE FROM streams WHERE id = ?", (stream_id,))
        conn.execute(
            "DELETE FROM events WHERE id IN (?, ?)", (A_EVENT_ID, B_EVENT_ID)
        )
        conn.execute(
            "DELETE FROM stream_access_failures WHERE scope = 'code' AND ident IN (?, ?)",
            ("a", "c-disabled"),
        )
        conn.commit()


def _insert_stream(
    conn,
    stream_id: str,
    handle: str,
    *,
    enabled: int = 1,
    sort_order: int = 0,
    code: str | None = None,
    code_version: int = 0,
) -> None:
    now = time.time()
    conn.execute(
        "INSERT INTO streams (id, display_name, streamer_handle, enabled, "
        "sort_order, created_at, updated_at, access_code_hash, code_version) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (
            stream_id,
            f"Stream {stream_id}",
            handle,
            enabled,
            sort_order,
            now,
            now,
            streamaccess.hash_code(code) if code else None,
            code_version,
        ),
    )


def _insert_event(conn, event_id: str, stream_id: str, username: str) -> None:
    conn.execute(
        "INSERT INTO events (id, event_type, timestamp, user_id, username, "
        "display_name, raw_payload, processed, stream_id) "
        "VALUES (?, 'chat', ?, ?, ?, ?, ?, 0, ?)",
        (
            event_id,
            time.time() - 60,
            f"uid_{username}",
            username,
            username,
            json.dumps({"data": {"comment": f"hi from {username}"}}),
            stream_id,
        ),
    )


class World:
    """Everything a test needs to send the same request twice."""

    def __init__(self, client: TestClient) -> None:
        self.client = client
        self.code_a = {streamaccess.COOKIE_NAME: streamaccess.mint_code_session("a", 1)}
        self.operator = {}
        value, _expiry = auth.mint_session(OPERATOR_SECRET, OWNER)
        self.operator = {auth.SESSION_COOKIE: value}
        # Order matters: revoking kills every live key on the stream, so the
        # dead key is minted first and the working one after.
        self.key_revoked = streamaccess.mint_overlay_key("a", created_by="test")
        streamaccess.revoke_overlay_key("a")
        self.key_a = streamaccess.mint_overlay_key("a", created_by="test")
        self.key_a_header = {"X-Overlay-Key": self.key_a}


def _seed() -> None:
    with get_connection() as conn:
        # The event table is session-wide (conftest points every module at one
        # temp SQLite file), so a suite that seeds events -- test_simulator does
        # -- leaves rows behind that make "the unfiltered log is exactly these
        # two rows" order-dependent. Clear it here: this fixture owns the whole
        # table for the duration of the test.
        conn.execute("DELETE FROM events")
        # b before a: the first enabled stream is b, so a scoped answer of b is
        # a leak and a scoped answer of a cannot be "first enabled" by accident.
        # sort_order -10 keeps it first even if another test leaves a stream
        # behind at the default 0.
        _insert_stream(conn, "b", "handle_b", sort_order=-10)
        _insert_stream(conn, "a", "handle_a", sort_order=1, code=CODE_A, code_version=1)
        _insert_stream(
            conn,
            "c-disabled",
            "handle_c",
            enabled=0,
            sort_order=2,
            code=CODE_DISABLED,
            code_version=1,
        )
        _insert_event(conn, A_EVENT_ID, "a", "viewer_alpha")
        _insert_event(conn, B_EVENT_ID, "b", "viewer_bravo")
        conn.execute(
            "INSERT INTO viewer_activity (stream_id, user_id, username, likes, comments) "
            "VALUES ('a', 'uid_alpha', 'alpha', 7, 1)"
        )
        conn.execute(
            "INSERT INTO viewer_activity (stream_id, user_id, username, likes, comments) "
            "VALUES ('b', 'uid_bravo', 'bravo', 3, 9)"
        )
        conn.execute(
            "INSERT INTO user_points (stream_id, user_id, username, points, last_seen) "
            "VALUES ('a', 'uid_alpha', 'alpha', 100, ?)",
            (time.time(),),
        )
        conn.execute(
            "INSERT INTO user_points (stream_id, user_id, username, points, last_seen) "
            "VALUES ('b', 'uid_bravo', 'bravo', 5, ?)",
            (time.time(),),
        )
        conn.commit()


@pytest.fixture
def tenant(monkeypatch):
    """Enforcement on: the production posture."""
    monkeypatch.setattr(config, "TIKBOX_STREAMCODE_SECRET", SECRET, raising=False)
    monkeypatch.setattr(config, "TIKBOX_SESSION_SECRET", OPERATOR_SECRET, raising=False)
    monkeypatch.setattr(config, "TIKBOX_OWNER_EMAIL", OWNER, raising=False)
    monkeypatch.setattr(config, "TIKBOX_STREAMER_SESSION_SECRET", SECRET, raising=False)
    monkeypatch.setattr(config, "TIKBOX_REQUIRE_SCOPE", True, raising=False)
    with TestClient(app) as client:
        _clean()
        _seed()
        try:
            yield World(client)
        finally:
            _clean()


@pytest.fixture
def tenant_open(monkeypatch):
    """Enforcement off: today's behaviour, for an anonymous caller."""
    monkeypatch.setattr(config, "TIKBOX_STREAMCODE_SECRET", SECRET, raising=False)
    monkeypatch.setattr(config, "TIKBOX_SESSION_SECRET", OPERATOR_SECRET, raising=False)
    monkeypatch.setattr(config, "TIKBOX_OWNER_EMAIL", OWNER, raising=False)
    monkeypatch.setattr(config, "TIKBOX_STREAMER_SESSION_SECRET", SECRET, raising=False)
    monkeypatch.setattr(config, "TIKBOX_REQUIRE_SCOPE", False, raising=False)
    with TestClient(app) as client:
        _clean()
        _seed()
        try:
            yield World(client)
        finally:
            _clean()


def _usernames(rows) -> list[str]:
    return sorted(row["username"] for row in rows)


# ---------------------------------------------------------------------------
# 1-3. A code session: own stream only, page pinned, aggregates equal
# ---------------------------------------------------------------------------

def test_code_session_asking_for_another_stream_is_403(tenant):
    for path in (
        "/api/events",
        "/api/events/stats",
        "/api/events/gifts",
        "/api/events/arrivals",
    ):
        own = tenant.client.get(f"{path}?stream=a", cookies=tenant.code_a)
        assert own.status_code == 200, path
        other = tenant.client.get(f"{path}?stream=b", cookies=tenant.code_a)
        assert other.status_code == 403, path


def test_code_session_reads_only_its_own_rows(tenant):
    rows = tenant.client.get("/api/events", cookies=tenant.code_a).json()
    assert _usernames(rows) == ["viewer_alpha"]
    assert {row["stream_id"] for row in rows} == {"a"}

    # Every row the owner of stream a sees is a row the operator sees for a.
    operator = tenant.client.get("/api/events?stream=a", cookies=tenant.operator).json()
    assert rows == operator


def test_code_session_pins_the_event_log_page(tenant):
    page = tenant.client.get("/events", cookies=tenant.code_a)
    assert page.status_code == 200
    body = page.text
    # The switcher is hidden and the initial state is set to the scope's
    # stream, so the page can never render stream b for this caller.
    assert "#stream,label[for=\"stream\"]{display:none !important}" in body
    assert 'u.searchParams.set(\'stream\',id)' in body
    assert json.dumps("a") in body

    # An operator gets the file untouched: no pin, no hidden switcher.
    operator_page = tenant.client.get("/events", cookies=tenant.operator)
    assert operator_page.status_code == 200
    assert "searchParams.set('stream',id)" not in operator_page.text


def test_scoped_aggregates_match_the_operator_window(tenant):
    # Same window for both calls, so any difference is a forgotten WHERE.
    query = "?since=0&until=9999999999"
    scoped_stats = tenant.client.get(
        "/api/events/stats" + query, cookies=tenant.code_a
    ).json()
    operator_stats = tenant.client.get(
        "/api/events/stats" + query + "&stream=a", cookies=tenant.operator
    ).json()
    for key in ("total", "by_type", "by_gift", "like_increment_total", "like_room_max"):
        assert scoped_stats[key] == operator_stats[key], key
    assert scoped_stats["total"] == 1

    scoped_gifts = tenant.client.get(
        "/api/events/gifts" + query, cookies=tenant.code_a
    ).json()
    operator_gifts = tenant.client.get(
        "/api/events/gifts" + query + "&stream=a", cookies=tenant.operator
    ).json()
    for key in ("totals", "by_gift", "by_gifter", "by_gifter_total"):
        assert scoped_gifts[key] == operator_gifts[key], key

    scoped_arrivals = tenant.client.get(
        "/api/events/arrivals" + query, cookies=tenant.code_a
    ).json()
    operator_arrivals = tenant.client.get(
        "/api/events/arrivals" + query + "&stream=a", cookies=tenant.operator
    ).json()
    for key in ("total", "unique_users", "by_source", "hourly"):
        assert scoped_arrivals[key] == operator_arrivals[key], key
    assert scoped_arrivals["window"]["stream"] == "a"


# ---------------------------------------------------------------------------
# 4-5. An overlay key: sets the stream, and never reads the event log
# ---------------------------------------------------------------------------

def test_overlay_key_asking_for_another_stream_is_403(tenant):
    for path in ("/api/overlay/leaderboard", "/api/overlay/event-summary"):
        own = tenant.client.get(f"{path}?stream=a", headers=tenant.key_a_header)
        assert own.status_code == 200, path
        other = tenant.client.get(f"{path}?stream=b", headers=tenant.key_a_header)
        assert other.status_code == 403, path


def test_overlay_key_without_stream_reads_its_own_stream(tenant):
    # No ?stream= at all: the key's stream, never the first enabled one (b).
    board = tenant.client.get(
        "/api/overlay/leaderboard", headers=tenant.key_a_header
    ).json()
    assert board["stream_id"] == "a"
    assert [entry["user_id"] for entry in board["entries"]] == ["uid_alpha"]

    # The same request without a credential still follows the first enabled
    # stream, which is b -- so the assertion above is not vacuously true.
    anonymous = tenant.client.get("/api/overlay/leaderboard", cookies=tenant.operator).json()
    assert anonymous["stream_id"] == "b"

    summary = tenant.client.get(
        "/api/overlay/event-summary", headers=tenant.key_a_header
    ).json()
    assert summary["stream_id"] == "a"


def test_overlay_key_sees_exactly_one_stream_in_the_list(tenant):
    listed = tenant.client.get(
        "/api/overlay/streams", headers=tenant.key_a_header
    ).json()
    assert listed == [{"id": "a", "enabled": True}]


def test_overlay_key_cannot_read_the_event_log(tenant):
    for path in ("/api/events", "/api/events/export?format=csv"):
        response = tenant.client.get(path, headers=tenant.key_a_header)
        assert response.status_code == 403, path


# ---------------------------------------------------------------------------
# 5b. Bulk exports are behind the same boundary, and tighter for overlay keys
# ---------------------------------------------------------------------------

EXPORT_FORMATS = ("csv", "json", "xlsx", "pdf")


@pytest.mark.parametrize("fmt", EXPORT_FORMATS)
def test_overlay_key_cannot_export_the_event_log(tenant, fmt):
    # Even naming the key's own stream: the key is minted for overlays, and a
    # bulk export of chat text is not an overlay surface.
    response = tenant.client.get(
        f"/api/events/export?format={fmt}&stream=a", headers=tenant.key_a_header
    )
    assert response.status_code == 403, fmt
    assert response.json()["detail"] == "overlay keys cannot read the event log"


@pytest.mark.parametrize("fmt", EXPORT_FORMATS)
def test_overlay_key_cannot_export_even_with_the_flag_off(tenant_open, fmt):
    response = tenant_open.client.get(
        f"/api/events/export?format={fmt}&stream=a",
        headers=tenant_open.key_a_header,
    )
    assert response.status_code == 403, fmt
    assert response.json()["detail"] == "overlay keys cannot read the event log"


def test_overlay_key_cannot_read_the_revenue(tenant):
    response = tenant.client.get("/api/revenue?stream=a", headers=tenant.key_a_header)
    assert response.status_code == 403
    assert response.json()["detail"] == "overlay keys cannot read the event log"


@pytest.mark.parametrize("fmt", EXPORT_FORMATS)
def test_overlay_key_cannot_export_the_revenue(tenant, fmt):
    response = tenant.client.get(
        f"/api/revenue/export?format={fmt}&stream=a", headers=tenant.key_a_header
    )
    assert response.status_code == 403, fmt
    assert response.json()["detail"] == "overlay keys cannot read the event log"


def test_overlay_key_cannot_use_the_query_key_parameter(tenant):
    """The key travels in ``?key=`` too, and is refused the same way."""
    response = tenant.client.get(f"/api/events/export?format=csv&key={tenant.key_a}")
    assert response.status_code == 403
    assert response.json()["detail"] == "overlay keys cannot read the event log"


def test_export_meta_reports_the_narrowed_stream(tenant):
    """The file describes what it actually contains, not what was asked for."""
    scoped = tenant.client.get(
        "/api/events/export?format=json&stream=a", cookies=tenant.code_a
    )
    assert scoped.status_code == 200
    document = scoped.json()
    assert document["meta"]["stream"] == "a"
    assert document["meta"]["filters_applied"]["stream"] == "a"
    assert {row["stream_id"] for row in document["events"]} == {"a"}

    # No ?stream= at all: narrowed to the session's stream, and the meta says
    # "a" rather than "every stream".
    unscoped = tenant.client.get(
        "/api/events/export?format=json", cookies=tenant.code_a
    )
    assert unscoped.status_code == 200
    meta = unscoped.json()["meta"]
    assert meta["stream"] == "a"
    assert meta["filters_applied"]["stream"] == "a"
    assert meta["total"] == len(scoped.json()["events"])


def test_code_session_can_export_only_its_own_stream(tenant):
    def usernames(response):
        text = response.content.decode("utf-8-sig")
        rows = list(csv.reader(io.StringIO(text, newline="")))
        column = rows[0].index("username")
        return sorted(row[column] for row in rows[1:])

    own = tenant.client.get(
        "/api/events/export?format=csv&stream=a", cookies=tenant.code_a
    )
    assert own.status_code == 200
    assert usernames(own) == ["viewer_alpha"]

    # No ?stream= at all: narrowed to the session's stream, not "everything".
    unscoped = tenant.client.get(
        "/api/events/export?format=csv", cookies=tenant.code_a
    )
    assert unscoped.status_code == 200
    assert usernames(unscoped) == ["viewer_alpha"]

    other = tenant.client.get(
        "/api/events/export?format=csv&stream=b", cookies=tenant.code_a
    )
    assert other.status_code == 403


def test_code_session_revenue_is_own_stream_only(tenant):
    own = tenant.client.get("/api/revenue?stream=a", cookies=tenant.code_a)
    assert own.status_code == 200
    assert own.json()["stream"] == "a"
    other = tenant.client.get("/api/revenue?stream=b", cookies=tenant.code_a)
    assert other.status_code == 403


def test_anonymous_export_is_unchanged_when_the_flag_is_off(tenant_open):
    first = tenant_open.client.get("/api/events/export?format=csv")
    second = tenant_open.client.get("/api/events/export?format=csv")
    assert first.status_code == 200
    assert first.content == second.content
    assert first.headers["content-type"] == second.headers["content-type"]
    assert first.headers["x-total-count"] == second.headers["x-total-count"]

    # No credential, no narrowing: both seeded streams are in the file, exactly
    # as before scoping existed.
    text = first.content.decode("utf-8-sig")
    assert "viewer_alpha" in text and "viewer_bravo" in text

    # ?stream= still selects, and is not refused without a credential.
    scoped = tenant_open.client.get("/api/events/export?format=csv&stream=a")
    assert scoped.status_code == 200
    body = scoped.content.decode("utf-8-sig")
    assert "viewer_alpha" in body and "viewer_bravo" not in body


def test_anonymous_revenue_is_unchanged_when_the_flag_is_off(tenant_open):
    response = tenant_open.client.get("/api/revenue")
    assert response.status_code == 200
    assert response.json()["schema_version"] >= 1


def test_revoked_key_is_refused_on_the_next_request(tenant):
    world = tenant
    revoked_header = {"X-Overlay-Key": world.key_revoked}
    assert world.client.get(
        "/api/overlay/leaderboard", headers=revoked_header
    ).status_code in (401, 403)

    # A live key still works, so the refusal is the revocation, not the route.
    assert world.client.get(
        "/api/overlay/leaderboard", headers=world.key_a_header
    ).status_code == 200


# ---------------------------------------------------------------------------
# 6. A disabled stream: refused at login and on every later request
# ---------------------------------------------------------------------------

def test_disabled_stream_code_is_refused_at_login(tenant):
    csrf = streamaccess_routes.mint_login_csrf("c-disabled")
    response = tenant.client.post(
        "/stream/login/code",
        data={"stream": "c-disabled", "code": CODE_DISABLED, "csrf": csrf, "next": "/events"},
        follow_redirects=False,
    )
    assert response.status_code == 401
    assert streamaccess.COOKIE_NAME not in response.cookies

    # And a cookie minted before the stream was disabled stops working too:
    # the scope re-reads the row on every call.
    stale = {streamaccess.COOKIE_NAME: streamaccess.mint_code_session("c-disabled", 1)}
    assert tenant.client.get("/api/events", cookies=stale).status_code in (401, 403)
    page = tenant.client.get("/events", cookies=stale, follow_redirects=False)
    assert page.status_code == 302


def test_operator_can_read_the_disabled_stream_so_the_fixture_is_honest(tenant):
    # The stream exists and holds a code; only the enable bit refuses. This
    # keeps the test above from passing for a typo'd stream id.
    streams = tenant.client.get("/api/overlay/streams", cookies=tenant.operator).json()
    assert {"id": "c-disabled", "enabled": False} in streams


# ---------------------------------------------------------------------------
# 7. Points and audio stay inside the scope
# ---------------------------------------------------------------------------

def test_code_session_cannot_read_another_streams_points(tenant):
    board = tenant.client.get("/api/points/leaderboard", cookies=tenant.code_a)
    assert board.status_code == 200
    assert [row["username"] for row in board.json()] == ["alpha"]

    other = tenant.client.get("/api/points/leaderboard?stream=b", cookies=tenant.code_a)
    assert other.status_code == 403

    # An unnamed stream means their own stream, not 'default' and not all.
    mine = tenant.client.get("/api/points/uid_alpha", cookies=tenant.code_a)
    assert mine.status_code == 200
    assert mine.json()["points"] == 100

    theirs = tenant.client.get("/api/points/uid_bravo", cookies=tenant.code_a)
    assert theirs.status_code == 404


def test_code_session_cannot_read_another_streams_audio(tenant):
    tts_engine_instance._cache_audio("tenant-audio-a", b"RIFF-a", "a")
    tts_engine_instance._cache_audio("tenant-audio-b", b"RIFF-b", "b")

    own = tenant.client.get("/api/v1/tts/audio/tenant-audio-a", cookies=tenant.code_a)
    assert own.status_code == 200
    assert own.content == b"RIFF-a"

    other = tenant.client.get("/api/v1/tts/audio/tenant-audio-b", cookies=tenant.code_a)
    assert other.status_code == 404  # the same answer an unknown id gets


# ---------------------------------------------------------------------------
# 8. /api/my/* keeps its own two authorities, unchanged
# ---------------------------------------------------------------------------

def test_my_routes_still_refuse_both_read_cookies(tenant):
    for cookies in (tenant.operator, tenant.code_a):
        for path in ("/api/my/summary", "/api/my/events", "/api/my/stats"):
            assert tenant.client.get(path, cookies=cookies).status_code == 403, path


# ---------------------------------------------------------------------------
# 9. Flag off: an anonymous caller gets today's answer, byte for byte
# ---------------------------------------------------------------------------

#: Captured from the behaviour this suite was written against: an anonymous
#: read follows the first enabled stream (b), and the stream list is unfiltered.
#: These are fixtures, not assumptions -- if the routes change shape, they fail.
ANONYMOUS_STREAMS_FIXTURE = [
    {"id": "b", "enabled": True},
    {"id": "a", "enabled": True},
    {"id": "c-disabled", "enabled": False},
]


def test_flag_off_keeps_todays_anonymous_answers(tenant_open):
    client = tenant_open.client

    listed = client.get("/api/overlay/streams").json()
    ours = [entry for entry in listed if entry["id"] in {"a", "b", "c-disabled"}]
    assert ours == ANONYMOUS_STREAMS_FIXTURE
    # Unfiltered: an anonymous caller sees every stream, exactly as today.
    assert listed == client.get(
        "/api/overlay/streams", cookies=tenant_open.operator
    ).json()

    visibility = client.get("/api/overlay/visibility").json()
    assert set(visibility) == {"visible", "stream_id"}
    assert visibility["stream_id"] == "b"  # first enabled, as today

    board = client.get("/api/overlay/leaderboard").json()
    assert board["stream_id"] == "b"
    assert [entry["user_id"] for entry in board["entries"]] == ["uid_bravo"]

    # The event log is unfiltered: both streams' rows, as today.
    rows = client.get("/api/events").json()
    assert _usernames(rows) == ["viewer_alpha", "viewer_bravo"]

    # Every other read answers exactly what an operator gets: ALL is today's
    # behaviour, so "identical to today" is checkable without a second process.
    for path in ("/api/events", "/api/overlay/streams", "/api/overlay/leaderboard"):
        anonymous = client.get(path)
        operator = client.get(path, cookies=tenant_open.operator)
        assert anonymous.status_code == operator.status_code, path
        assert anonymous.json() == operator.json(), path

    for path in ("/api/events/stats", "/api/events/gifts", "/api/events/arrivals"):
        anonymous = client.get(path).json()
        operator = client.get(path, cookies=tenant_open.operator).json()
        # The window is computed from two different `now` values; the data is not.
        for key in ("range", "window"):
            anonymous.pop(key, None)
            operator.pop(key, None)
        assert anonymous == operator, path


def test_flag_off_still_narrows_a_credential(tenant_open):
    # Off means "no new refusals for an anonymous caller", never "no filtering".
    rows = tenant_open.client.get("/api/events", cookies=tenant_open.code_a).json()
    assert _usernames(rows) == ["viewer_alpha"]

    board = tenant_open.client.get(
        "/api/overlay/leaderboard", headers=tenant_open.key_a_header
    ).json()
    assert board["stream_id"] == "a"

    assert tenant_open.client.get(
        "/api/events?stream=b", cookies=tenant_open.code_a
    ).status_code == 403

    # A key is not an event-log credential in either mode: this refuses a
    # credential, not an anonymous request, so it is not a "new refusal".
    assert tenant_open.client.get(
        "/api/events", headers=tenant_open.key_a_header
    ).status_code == 403


# ---------------------------------------------------------------------------
# 10. Flag on: no credential, no data
# ---------------------------------------------------------------------------

def test_flag_on_refuses_anonymous_reads(tenant):
    client = tenant.client
    for path in (
        "/api/events",
        "/api/events/stats",
        "/api/events/gifts",
        "/api/events/arrivals",
        "/api/overlay/leaderboard",
        "/api/overlay/event-summary",
        "/api/overlay/streams",
        "/api/overlay/visibility",
        "/api/overlay/settings",
        "/api/points/leaderboard",
        "/api/points/uid_alpha",
    ):
        response = client.get(path)
        assert response.status_code == 401, path
        assert response.json() == {"detail": "login required"}, path

    redirect = client.get("/events", follow_redirects=False)
    assert redirect.status_code == 302
    assert redirect.headers["location"] == "/stream/login?next=/events"

    # An operator is unaffected: ALL is a credential too.
    assert client.get("/api/events", cookies=tenant.operator).status_code == 200


# ---------------------------------------------------------------------------
# 11. The event log's narrow switch (TIKBOX_EVENTS_REQUIRE_SESSION)
#
# Why it exists: the edge may stop putting Google in front of /events for
# viewers who log in with the stream code or with AuthBotLive (TikTok). The log
# must then police itself, but *only* the log -- keyless overlays stay a
# supported posture, so the broad TIKBOX_REQUIRE_SCOPE switch is the wrong
# lever here.
# ---------------------------------------------------------------------------


@pytest.fixture
def tenant_events_only(monkeypatch):
    """The log gated by its own switch, with the broad switch left off."""
    monkeypatch.setattr(config, "TIKBOX_STREAMCODE_SECRET", SECRET, raising=False)
    monkeypatch.setattr(config, "TIKBOX_SESSION_SECRET", OPERATOR_SECRET, raising=False)
    monkeypatch.setattr(config, "TIKBOX_OWNER_EMAIL", OWNER, raising=False)
    monkeypatch.setattr(config, "TIKBOX_STREAMER_SESSION_SECRET", SECRET, raising=False)
    monkeypatch.setattr(config, "TIKBOX_REQUIRE_SCOPE", False, raising=False)
    monkeypatch.setattr(config, "TIKBOX_EVENTS_REQUIRE_SESSION", True, raising=False)
    with TestClient(app) as client:
        _clean()
        _seed()
        try:
            yield World(client)
        finally:
            _clean()


def test_events_switch_refuses_anonymous_log_reads(tenant_events_only):
    client = tenant_events_only.client
    for path in (
        "/api/events",
        "/api/events/stats",
        "/api/events/gifts",
        "/api/events/arrivals",
        "/api/events/export?format=csv",
        # The aggregate of the same rows. If the log is 401, the counts are
        # too: otherwise the policy leaks around itself.
        "/api/overlay/event-summary",
    ):
        response = client.get(path)
        assert response.status_code == 401, path
        assert response.json() == {"detail": "login required"}, path

    redirect = client.get("/events", follow_redirects=False)
    assert redirect.status_code == 302
    assert redirect.headers["location"] == "/stream/login?next=/events"


def test_events_switch_still_admits_every_real_session(tenant_events_only):
    client = tenant_events_only.client
    for path in (
        "/api/events",
        "/api/events/export?format=csv",
        # The log's aggregate follows the log: a real session still reads it.
        "/api/overlay/event-summary",
    ):
        assert client.get(path, cookies=tenant_events_only.code_a).status_code == 200, path
        assert client.get(path, cookies=tenant_events_only.operator).status_code == 200, path

    page = client.get("/events", cookies=tenant_events_only.code_a)
    assert page.status_code == 200
    assert page.headers["content-type"].startswith("text/html")


def test_events_switch_does_not_touch_keyless_overlay_reads(tenant_events_only):
    client = tenant_events_only.client
    # /ws and these reads are what a keyless OBS overlay depends on. The log
    # switch must not make them 401, which is exactly why it is not the broad one.
    assert client.get("/api/overlay/visibility").status_code == 200
    assert client.get("/api/overlay/streams").status_code == 200


def test_events_socket_refuses_anonymous_and_admits_a_code_session(tenant_events_only):
    from starlette.websockets import WebSocketDisconnect

    client = tenant_events_only.client
    with pytest.raises((WebSocketDisconnect, ConnectionError)):
        with client.websocket_connect("/events/ws") as ws:
            ws.receive_json()

    with client.websocket_connect(
        "/events/ws", cookies=tenant_events_only.code_a
    ) as ws:
        ws.send_text(json.dumps({"type": "ping"}))
        assert ws.receive_json() == {"type": "pong"}

    # The shared /ws stays open: keyless overlays and the Stream Deck use it.
    with client.websocket_connect("/ws") as ws:
        ws.send_text(json.dumps({"type": "ping"}))
        assert ws.receive_json() == {"type": "pong"}


def test_events_switch_admits_the_authbotlive_streamer_session(tenant_events_only):
    """The TikTok seam: a streamer cookie is a session for the log too.

    This is the AuthBotLive path as the app sees it -- Login Kit lands a
    ``tikbox_streamer`` cookie, and ``scoping.resolve_scope`` turns it into the
    stream named by ``stream_owners``. No Google, and no second gate to add.
    """
    from backend.app import streamer_auth

    with get_connection() as conn:
        conn.execute(
            "INSERT OR REPLACE INTO stream_owners (open_id, stream_id, granted_at, granted_by) "
            "VALUES ('open_events_seam', 'a', ?, 'test')",
            (time.time(),),
        )
        conn.commit()

    cookie = {streamer_auth.COOKIE_NAME: streamer_auth.mint_streamer_session("open_events_seam")}
    client = tenant_events_only.client
    assert client.get("/api/events", cookies=cookie).status_code == 200
    assert client.get("/events", cookies=cookie).status_code == 200
