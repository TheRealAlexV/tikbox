"""Inferred Heart Me state: our own gift history, never TikTok's.

TikTok's wire has no "heart available today" field -- one captured room carried
``fansClub``/``fansClubInfo`` on 0 of 248 user slots -- so everything here is
derived from the Heart Me gift we did record (``gift_id 7934``) and every
payload says ``source: "inferred"``. The day boundary is UTC on purpose: the
platform's reset time is unknowable, and a stated UTC boundary is a smaller
error than a silently wrong local one.
"""

import json
import time
from datetime import datetime, timezone

import pytest
from fastapi.testclient import TestClient

from backend.app import config, streamaccess
from backend.app.db import get_connection
from backend.app.heart_me import (
    HEART_ME_GIFT_ID,
    backfill,
    heart_me_state,
)
from backend.app.main import app

INGEST_TOKEN = "heart-me-ingest-token-0123456789abcdef"
DAY = 86400.0

AUTH = {"Authorization": f"Bearer {INGEST_TOKEN}"}


@pytest.fixture(autouse=True)
def _isolate_heart_me_rows():
    """The suite shares one temp DB; a leftover enabled stream would become the
    "first enabled stream" for later modules' overlay reads."""
    yield
    with get_connection() as conn:
        conn.execute("DELETE FROM viewer_heart_me")
        conn.execute("DELETE FROM events WHERE stream_id LIKE 'hm-%'")
        conn.execute("DELETE FROM viewer_activity WHERE stream_id LIKE 'hm-%'")
        conn.execute("DELETE FROM streams WHERE id LIKE 'hm-%'")
        conn.commit()


@pytest.fixture
def client(monkeypatch, tmp_path):
    monkeypatch.setattr(config, "TIKBOX_INGEST_TOKEN", INGEST_TOKEN, raising=False)
    monkeypatch.setattr(config, "TIKBOX_REQUIRE_SCOPE", False, raising=False)
    monkeypatch.setattr(config, "STREAM_KEYS_DIR", str(tmp_path / "keys"), raising=False)
    monkeypatch.setattr(
        config, "TIKBOX_STREAMCODE_SECRET", "heart-me-streamcode-secret-0123456789", raising=False
    )
    with TestClient(app) as c:
        yield c


def _stream(stream_id):
    now = time.time()
    with get_connection() as conn:
        conn.execute(
            "INSERT OR IGNORE INTO streams "
            "(id, display_name, streamer_handle, enabled, sort_order, created_at, updated_at) "
            "VALUES (?, ?, ?, 1, 0, ?, ?)",
            (stream_id, stream_id, f"@{stream_id}", now, now),
        )
        conn.commit()


def _gift(stream_id, user_id, gift_id=HEART_ME_GIFT_ID, gift_name="Heart Me", at=None):
    return {
        "event_type": "gift",
        "timestamp": time.time() if at is None else at,
        "user_id": user_id,
        "username": f"{user_id}_name",
        "display_name": f"{user_id} display",
        "data": {
            "gift_id": gift_id,
            "gift_name": gift_name,
            "diamond_count": 1,
            "repeat_count": 1,
            "repeat_end": True,
        },
        "is_simulated": False,
        "stream_id": stream_id,
    }


def _send(client, frames):
    with client.websocket_connect("/ingest", headers=AUTH) as ws:
        for frame in frames:
            ws.send_text(json.dumps(frame))


def _heart_row(stream_id, user_id):
    with get_connection() as conn:
        return conn.execute(
            "SELECT last_heart_me_at, send_count FROM viewer_heart_me "
            "WHERE stream_id = ? AND user_id = ?",
            (stream_id, user_id),
        ).fetchone()


def _event_row(client, user_id, stream=None):
    params = {"user_id": user_id}
    if stream is not None:
        params["stream"] = stream
    response = client.get("/api/events", params=params)
    assert response.status_code == 200, response.text
    body = response.json()
    assert body, "expected the gift to be in the feed"
    return body[0]


# --------------------------------------------------------------------- states

def test_never_has_an_object_not_none():
    state = heart_me_state(None, now=1_700_000_000)
    assert state == {
        "state": "never",
        "last_heart_me_at": None,
        "days_since": None,
        "last_sent": None,
        "day_boundary": "UTC",
        "source": "inferred",
    }


def test_sent_today():
    now = datetime(2026, 12, 10, 20, 0, tzinfo=timezone.utc).timestamp()
    state = heart_me_state(datetime(2026, 12, 10, 9, 30, tzinfo=timezone.utc).timestamp(), now=now)
    assert state["state"] == "sent_today"
    assert state["days_since"] == 0
    assert state["last_sent"] == "2026-12-10"
    assert state["day_boundary"] == "UTC"
    assert state["source"] == "inferred"


def test_sent_earlier_exposes_days_since_and_the_date():
    now = datetime(2026, 12, 10, 0, 30, tzinfo=timezone.utc).timestamp()
    last = datetime(2026, 12, 7, 23, 50, tzinfo=timezone.utc).timestamp()
    state = heart_me_state(last, now=now)
    assert state["state"] == "sent_earlier"
    assert state["days_since"] == 3
    assert state["last_sent"] == "2026-12-07"
    assert state["last_heart_me_at"] == pytest.approx(last)


def test_day_boundary_is_utc_even_near_local_midnight():
    """23:50 UTC yesterday is "earlier" even where local time says today."""
    now = datetime(2026, 12, 10, 0, 10, tzinfo=timezone.utc).timestamp()
    last = datetime(2026, 12, 9, 23, 50, tzinfo=timezone.utc).timestamp()
    assert heart_me_state(last, now=now)["state"] == "sent_earlier"


# ---------------------------------------------------------------------- ingest

def test_heart_me_gift_upserts_one_row(client):
    _stream("hm-ingest")
    _send(client, [_gift("hm-ingest", "hm_sender")])
    row = _heart_row("hm-ingest", "hm_sender")
    assert row is not None and int(row["send_count"]) == 1
    assert float(row["last_heart_me_at"]) > 0


def test_multiple_sends_in_one_day_stay_sent_today(client):
    _stream("hm-multi")
    now = time.time()
    _send(
        client,
        [
            _gift("hm-multi", "hm_multi", at=now - 300),
            _gift("hm-multi", "hm_multi", at=now - 120),
        ],
    )
    state = _event_row(client, "hm_multi", stream="hm-multi")["heart_me"]
    assert state["state"] == "sent_today"
    assert state["days_since"] == 0
    row = _heart_row("hm-multi", "hm_multi")
    assert int(row["send_count"]) == 2


def test_sent_earlier_through_the_events_api(client):
    _stream("hm-earlier")
    _send(client, [_gift("hm-earlier", "hm_earlier", at=time.time() - 3 * DAY)])
    state = _event_row(client, "hm_earlier", stream="hm-earlier")["heart_me"]
    assert state["state"] == "sent_earlier"
    assert state["days_since"] == 3
    assert state["last_sent"] is not None


def test_right_name_with_a_different_id_is_not_counted(client):
    _stream("hm-wrongid")
    _send(client, [_gift("hm-wrongid", "hm_lookalike", gift_id=111, gift_name="Heart Me")])
    assert _heart_row("hm-wrongid", "hm_lookalike") is None
    assert _event_row(client, "hm_lookalike", stream="hm-wrongid")["heart_me"]["state"] == "never"


def test_the_id_wins_when_the_name_is_localised(client):
    _stream("hm-renamed")
    _send(client, [_gift("hm-renamed", "hm_renamed", gift_name="Herz für mich")])
    row = _heart_row("hm-renamed", "hm_renamed")
    assert row is not None and int(row["send_count"]) == 1


def test_a_frame_without_an_id_still_counts_by_name(client):
    _stream("hm-noid")
    frame = _gift("hm-noid", "hm_noid")
    del frame["data"]["gift_id"]
    _send(client, [frame])
    assert _heart_row("hm-noid", "hm_noid") is not None


# --------------------------------------------------------------------- streams

def test_two_streams_do_not_bleed(client):
    _stream("hm-left")
    _stream("hm-right")
    _send(
        client,
        [
            _gift("hm-left", "hm_cross"),
            # Same viewer on the other stream, no Heart Me send there: the row
            # exists on both feeds so both have something to attach the state to.
            {
                "event_type": "chat",
                "timestamp": time.time(),
                "user_id": "hm_cross",
                "username": "hm_cross_name",
                "data": {"comment": "hi"},
                "stream_id": "hm-right",
            },
        ],
    )
    left = _event_row(client, "hm_cross", stream="hm-left")["heart_me"]
    right = _event_row(client, "hm_cross", stream="hm-right")["heart_me"]
    assert left["state"] == "sent_today"
    assert right["state"] == "never"


def test_a_scoped_credential_cannot_read_the_other_stream(client):
    _stream("hm-owned")
    _stream("hm-other")
    _send(client, [_gift("hm-owned", "hm_scoped")])
    with get_connection() as conn:
        version = int(
            conn.execute(
                "SELECT code_version FROM streams WHERE id = 'hm-owned'"
            ).fetchone()[0]
            or 0
        )
    client.cookies.set(
        streamaccess.COOKIE_NAME,
        streamaccess.mint_code_session("hm-owned", version),
    )

    own = client.get("/api/events", params={"stream": "hm-owned"})
    assert own.status_code == 200, own.text
    assert own.json()[0]["heart_me"]["state"] == "sent_today"

    refused = client.get("/api/events", params={"stream": "hm-other"})
    assert refused.status_code == 403


# ---------------------------------------------------------------------- batching

def test_a_50_row_page_issues_one_heart_me_query(client, monkeypatch):
    from backend.app.routers import events as events_router

    _stream("hm-batch")
    now = time.time()
    with get_connection() as conn:
        for index in range(50):
            conn.execute(
                "INSERT INTO events (id, event_type, timestamp, user_id, username, "
                "raw_payload, processed, stream_id) "
                "VALUES (?, 'chat', ?, ?, ?, ?, 1, ?)",
                (
                    f"hm-batch-{index}",
                    now - index,
                    f"hm_batch_{index % 50}",
                    f"hm_batch_{index % 50}",
                    json.dumps({"data": {"comment": f"m{index}"}}),
                    "hm-batch",
                ),
            )
        conn.execute(
            "INSERT INTO viewer_heart_me (stream_id, user_id, last_heart_me_at, send_count) "
            "VALUES ('hm-batch', 'hm_batch_1', ?, 1)",
            (now,),
        )
        conn.commit()

    statements = []
    real_get_connection = events_router.get_connection

    def traced_connection(*args, **kwargs):
        conn = real_get_connection(*args, **kwargs)
        conn.set_trace_callback(statements.append)
        return conn

    monkeypatch.setattr(events_router, "get_connection", traced_connection)

    response = client.get("/api/events", params={"stream": "hm-batch", "limit": "50"})
    assert response.status_code == 200, response.text
    body = response.json()
    assert len(body) == 50
    heart_queries = [sql for sql in statements if "viewer_heart_me" in sql]
    assert len(heart_queries) == 1, heart_queries
    # The chip data is on every row; the highlighted viewer shows the send.
    assert all("heart_me" in row for row in body)
    flagged = [row for row in body if row["user_id"] == "hm_batch_1"]
    assert flagged and flagged[0]["heart_me"]["state"] == "sent_today"


# ---------------------------------------------------------------------- backfill

def test_backfill_seeds_from_events_and_is_rerunnable(client):
    _stream("hm-back")
    now = time.time()
    with get_connection() as conn:
        conn.execute(
            "INSERT INTO events (id, event_type, timestamp, user_id, username, "
            "raw_payload, processed, stream_id) VALUES (?, 'gift', ?, ?, ?, ?, 1, ?)",
            (
                "hm-back-1",
                now - 2 * DAY,
                "hm_back_user",
                "hm_back_user",
                json.dumps({"data": {"gift_id": HEART_ME_GIFT_ID, "gift_name": "Heart Me"}}),
                "hm-back",
            ),
        )
        conn.execute(
            "INSERT INTO events (id, event_type, timestamp, user_id, username, "
            "raw_payload, processed, stream_id) VALUES (?, 'gift', ?, ?, ?, ?, 1, ?)",
            (
                "hm-back-2",
                now - DAY,
                "hm_back_user",
                "hm_back_user",
                json.dumps({"data": {"gift_name": "heart me"}}),  # old row: no id
                "hm-back",
            ),
        )
        conn.commit()
        first = backfill(conn)
        conn.commit()
        second = backfill(conn)
        conn.commit()

    row = _heart_row("hm-back", "hm_back_user")
    assert row is not None and int(row["send_count"]) == 2
    assert first["touched_rows"] >= 1
    assert second["touched_rows"] == first["touched_rows"]
    assert second["after_rows"] == first["after_rows"]


def test_backfill_skips_a_heart_me_name_under_another_id(client):
    _stream("hm-back-id")
    with get_connection() as conn:
        conn.execute(
            "INSERT INTO events (id, event_type, timestamp, user_id, username, "
            "raw_payload, processed, stream_id) VALUES (?, 'gift', ?, ?, ?, ?, 1, ?)",
            (
                "hm-back-wrong",
                time.time(),
                "hm_back_wrong",
                "hm_back_wrong",
                json.dumps({"data": {"gift_id": 42, "gift_name": "Heart Me"}}),
                "hm-back-id",
            ),
        )
        conn.commit()
        backfill(conn)
        conn.commit()
    assert _heart_row("hm-back-id", "hm_back_wrong") is None
