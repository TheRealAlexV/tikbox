"""The numeric live room id: reported by the daemon, stored once per change.

Euler's details endpoint is ``/webcast/anchors/me/rooms/{room_id}/details`` and
the room id is numeric. Until the connector reported one, the route had nothing
but ``@handle`` and passed it straight through, which Euler answers with 404.
These tests pin the whole repair:

* a status report carrying ``room_id`` persists it on ``streams.last_room_id``;
* the same value reported twice writes the row once (counted on the connection,
  not assumed from the code);
* ``GET /api/streams`` reports ``last_room_id`` and a ``room_id_fresh`` that
  flips across the 24 h line under an injected clock;
* the analytics route answers 409 with one exact message when no id exists and
  calls Euler with the recorded id (never the handle) when one does.
"""

import inspect
import time
import uuid

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from backend.app import config, euler_analytics, euler_oauth
from backend.app.db import get_connection, record_room_id_in_db
from backend.app.main import app as main_app
from backend.app.routers import euler as euler_router
from backend.app.routers import streams as streams_router
from backend.app.routers.ingest import stream_status

ADMIN = "test-admin-token-roomid-0123456789"
AUTH = {"Authorization": f"Bearer {ADMIN}"}

NO_ROOM_ID_DETAIL = (
    "no room id has been recorded for this stream yet — connect the stream "
    "once, then retry"
)


class _Response:
    def __init__(self, status_code=200, body=None, text=""):
        self.status_code = status_code
        self._body = body
        self.text = text

    def json(self):
        if self._body is None:
            raise ValueError("no json")
        return self._body


def _details_body():
    return {
        "data": {
            "traffic_conversion": {
                "unique_viewers": 10,
                "impression_viewers": 9,
                "gifters": 1,
            },
            "detailed_metrics": {"viewers": {"follower": 5, "non_follower": 4}},
            "traffic_info": {
                "total": {
                    "following": 1,
                    "live_recomm": 2,
                    "others": 3,
                    "share": 4,
                    "video_recomm": 5,
                }
            },
            "views_by_setion": [],
        }
    }


def _grant(now=None):
    now = time.time() if now is None else now
    return {
        "access_token": "access-token-AAA",
        "refresh_token": "refresh-token-RRR",
        "expires_at": now + 3600,
        "account": "Test Creator",
        "needs_reauth": False,
        "obtained_at": now,
        "refresh_expires_at": now + 30 * 24 * 3600,
    }


@pytest.fixture(autouse=True)
def _env(tmp_path, monkeypatch):
    monkeypatch.setattr(
        config, "STREAM_KEYS_DIR", str(tmp_path / "stream-keys"), raising=False
    )
    monkeypatch.setattr(config, "TIKBOX_ADMIN_TOKEN", ADMIN, raising=False)
    monkeypatch.setattr(euler_oauth, "CLIENT_ID", "test-client-id", raising=False)
    monkeypatch.setattr(euler_oauth, "CLIENT_SECRET", "", raising=False)
    monkeypatch.setattr(euler_oauth, "_states", {}, raising=False)
    euler_analytics.clear_cache()
    stream_status._reports.clear()

    sid = f"rid-{uuid.uuid4().hex[:10]}"
    with get_connection() as conn:
        conn.execute(
            "INSERT INTO streams "
            "(id, display_name, streamer_handle, enabled, sort_order, created_at, updated_at) "
            "VALUES (?, ?, ?, 1, 900, 0, 0)",
            (sid, sid, f"@{sid}"),
        )
        conn.commit()
    yield sid
    with get_connection() as conn:
        conn.execute("DELETE FROM streams WHERE id = ?", (sid,))
        conn.commit()
    stream_status._reports.clear()
    euler_analytics.clear_cache()


def _stored(sid):
    with get_connection() as conn:
        return conn.execute(
            "SELECT last_room_id, last_room_id_at FROM streams WHERE id = ?", (sid,)
        ).fetchone()


def _set_room(sid, room_id, at):
    with get_connection() as conn:
        conn.execute(
            "UPDATE streams SET last_room_id = ?, last_room_id_at = ? WHERE id = ?",
            (room_id, at, sid),
        )
        conn.commit()


def _mini_client():
    """A throwaway app with only the Euler router, keeping the real auth gate."""
    mini = FastAPI()
    mini.include_router(euler_router.router)
    return TestClient(mini)


def test_status_report_persists_the_room_id(_env):
    sid = _env
    assert _stored(sid)["last_room_id"] is None

    stream_status.apply_report(
        [{"id": sid, "state": "connected", "room_id": "7300000000000000123"}]
    )

    row = _stored(sid)
    assert row["last_room_id"] == "7300000000000000123"
    assert row["last_room_id_at"] is not None and row["last_room_id_at"] > 0


def test_same_room_id_twice_writes_the_row_once(_env, monkeypatch):
    sid = _env
    db_module = inspect.getmodule(record_room_id_in_db)
    held = db_module.get_connection()
    monkeypatch.setattr(db_module, "get_connection", lambda *a, **k: held)
    try:
        before = held.total_changes
        assert record_room_id_in_db(sid, "7300000000000000456") is True
        assert record_room_id_in_db(sid, "7300000000000000456") is False
        # Two status frames, two CALLS, one written row: the WHERE clause makes
        # the repeat a zero-row statement, so the daemon's 10 s heartbeat never
        # touches the table.
        assert held.total_changes - before == 1
        assert record_room_id_in_db(sid, "7300000000000000457") is True
        assert held.total_changes - before == 2
    finally:
        monkeypatch.undo()
        held.close()


def test_blank_room_id_is_not_recorded(_env):
    sid = _env
    assert record_room_id_in_db(sid, "") is False
    assert record_room_id_in_db(sid, None) is False
    stream_status.apply_report([{"id": sid, "state": "connecting", "room_id": None}])
    assert _stored(sid)["last_room_id"] is None


def _status_row(client, sid):
    rows = client.get("/api/ingest/status", headers=AUTH).json()["streams"]
    return next(row for row in rows if row["id"] == sid)


def test_status_route_returns_the_reported_room_id(_env):
    """The status endpoint must not drop a field the daemon reported.

    It is operator visibility only (Euler reads ``streams.last_room_id``), but a
    status payload that silently omits a reported field is how the next
    investigation loses an hour.
    """
    sid = _env
    with TestClient(main_app) as client:
        stream_status.apply_report(
            [{"id": sid, "state": "connected", "room_id": "7300000000000000987"}]
        )
        assert _status_row(client, sid)["room_id"] == "7300000000000000987"

        # A later frame without the key (the daemon has not reconnected) keeps
        # the last reported value, in the report and in the stored row.
        stream_status.apply_report([{"id": sid, "state": "offline"}])
        assert _status_row(client, sid)["room_id"] == "7300000000000000987"
        assert _stored(sid)["last_room_id"] == "7300000000000000987"


def test_status_route_room_id_is_null_for_a_never_reported_stream(_env):
    """JSON null, never a missing key, so the field is safe to index."""
    sid = _env
    with TestClient(main_app) as client:
        row = _status_row(client, sid)
        assert "room_id" in row
        assert row["room_id"] is None


def test_room_id_fresh_flips_at_24_hours(_env, monkeypatch):
    sid = _env
    now = 1_800_000_000.0
    _set_room(sid, "7300000000000000789", now - 3600)  # one hour old

    with TestClient(main_app) as client:
        monkeypatch.setattr(streams_router, "_now", lambda: now)
        row = next(
            r
            for r in client.get("/api/streams", headers=AUTH).json()["streams"]
            if r["id"] == sid
        )
        assert row["last_room_id"] == "7300000000000000789"
        assert row["room_id_fresh"] is True

        monkeypatch.setattr(streams_router, "_now", lambda: now + 25 * 3600)
        row = next(
            r
            for r in client.get("/api/streams", headers=AUTH).json()["streams"]
            if r["id"] == sid
        )
        assert row["last_room_id"] == "7300000000000000789"
        assert row["room_id_fresh"] is False


def test_analytics_409_when_no_room_id(_env):
    sid = _env
    with _mini_client() as client:
        response = client.get(f"/api/euler/analytics?stream={sid}", headers=AUTH)
    assert response.status_code == 409
    assert response.json() == {"detail": NO_ROOM_ID_DETAIL}


def test_analytics_calls_euler_with_the_recorded_room_id(_env, monkeypatch):
    sid = _env
    _set_room(sid, "7300000000000000999", time.time())
    euler_oauth.save(_grant())
    calls = []

    async def fake_request(method, url, **kwargs):
        calls.append(url)
        return _Response(200, _details_body())

    monkeypatch.setattr(euler_analytics, "_request", fake_request)

    with _mini_client() as client:
        response = client.get(f"/api/euler/analytics?stream={sid}", headers=AUTH)

    assert response.status_code == 200
    assert calls == [
        "https://api.eulerstream.com/webcast/anchors/me/rooms/"
        "7300000000000000999/details"
    ]
