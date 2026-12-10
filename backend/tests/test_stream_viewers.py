"""``stream_viewers``: the live concurrent-viewer count.

The count arrives every ~3 s on the ingest socket as a ``viewers`` frame, never
as an event row. These tests pin the four things that make that safe:

* the frame is stored and ``events`` does not grow by one per tick;
* a frame without a usable viewer count is skipped, never stored as 0 or NaN;
* the upsert raises ``peak`` and never lowers it;
* the overlay summary exposes the object, and ``null`` before any frame.

The frame path lives on the same ``/ingest`` socket as events, so it inherits
the ingest-token gate exactly -- a request without that token is refused before
the socket is accepted.
"""

import json
import math
import time
import uuid

import pytest
from fastapi.testclient import TestClient

from backend.app import config
from backend.app.db import get_connection
from backend.app.event_bus import event_bus
from backend.app.main import app

INGEST_TOKEN = "viewers-ingest-token-1234567890"


@pytest.fixture
def client():
    with TestClient(app) as c:
        yield c


@pytest.fixture
def ingest_token(monkeypatch):
    monkeypatch.setattr(config, "TIKBOX_INGEST_TOKEN", INGEST_TOKEN, raising=False)
    return INGEST_TOKEN


@pytest.fixture
def stream_id():
    """A unique stream per test: stream_viewers is keyed by stream_id."""
    sid = f"vw-{uuid.uuid4().hex[:10]}"
    with get_connection() as conn:
        now = time.time()
        conn.execute(
            "INSERT OR IGNORE INTO streams "
            "(id, display_name, streamer_handle, enabled, sort_order, created_at, updated_at) "
            "VALUES (?, ?, ?, 1, 500, ?, ?)",
            (sid, sid, sid, now, now),
        )
    yield sid
    with get_connection() as conn:
        conn.execute("DELETE FROM stream_viewers WHERE stream_id = ?", (sid,))
        conn.execute("DELETE FROM events WHERE stream_id = ?", (sid,))
        conn.execute("DELETE FROM streams WHERE id = ?", (sid,))


def _frame(stream_id: str, **overrides):
    frame = {
        "type": "viewers",
        "stream_id": stream_id,
        "viewers": 1234,
        "total_users": 20000,
        "anonymous": 12,
        "timestamp": time.time(),
    }
    frame.update(overrides)
    return frame


def _send(client, token, frames):
    with client.websocket_connect(
        "/ingest", headers={"Authorization": f"Bearer {token}"}
    ) as ws:
        for frame in frames:
            ws.send_text(json.dumps(frame))


def _row(stream_id):
    with get_connection() as conn:
        row = conn.execute(
            "SELECT viewers, peak, total_users, anonymous, updated_at "
            "FROM stream_viewers WHERE stream_id = ?",
            (stream_id,),
        ).fetchone()
    return dict(row) if row else None


def _event_count(stream_id):
    with get_connection() as conn:
        return conn.execute(
            "SELECT COUNT(*) AS n FROM events WHERE stream_id = ?", (stream_id,)
        ).fetchone()["n"]


def test_viewers_frame_is_stored_and_writes_no_event_row(client, ingest_token, stream_id):
    before = _event_count(stream_id)
    _send(client, ingest_token, [_frame(stream_id)])

    row = _row(stream_id)
    assert row is not None, "the viewers frame must reach stream_viewers"
    assert row["viewers"] == 1234
    assert row["peak"] == 1234
    assert row["total_users"] == 20000
    assert row["anonymous"] == 12
    assert row["updated_at"] == pytest.approx(_frame(stream_id)["timestamp"], abs=5)
    # The whole point: no event row, so the events table cannot flood.
    assert _event_count(stream_id) == before


def test_garbage_viewer_count_is_skipped_not_stored_as_zero(client, ingest_token, stream_id):
    _send(
        client,
        ingest_token,
        [
            _frame(stream_id, viewers="not-a-number"),
            _frame(stream_id, viewers="NaN"),
            _frame(stream_id, viewers=None),
            _frame(stream_id, viewers=""),
        ],
    )
    assert _row(stream_id) is None


def test_upsert_raises_peak_and_never_lowers_it(client, ingest_token, stream_id):
    now = time.time()
    _send(client, ingest_token, [_frame(stream_id, viewers=1234, timestamp=now)])
    first = _row(stream_id)
    assert first["peak"] == 1234

    _send(client, ingest_token, [_frame(stream_id, viewers=900, timestamp=now + 1)])
    lower = _row(stream_id)
    assert lower["viewers"] == 900
    assert lower["peak"] == 1234, "peak must never fall to the current count"
    assert lower["updated_at"] > first["updated_at"], "updated_at must move on every upsert"

    _send(client, ingest_token, [_frame(stream_id, viewers=1500, timestamp=now + 2)])
    higher = _row(stream_id)
    assert higher["peak"] == 1500
    assert higher["updated_at"] > lower["updated_at"]


def test_summary_exposes_viewers_and_is_null_before_any_frame(client, ingest_token, stream_id):
    before = client.get(f"/api/overlay/event-summary?stream={stream_id}")
    assert before.status_code == 200
    assert before.json()["viewers"] is None
    # Not folded into the event totals.
    assert "viewers" not in before.json()["by_type"]

    _send(client, ingest_token, [_frame(stream_id)])

    after = client.get(f"/api/overlay/event-summary?stream={stream_id}")
    assert after.status_code == 200
    viewers = after.json()["viewers"]
    assert viewers["count"] == 1234
    assert viewers["peak"] == 1234
    assert viewers["total_users"] == 20000
    assert viewers["anonymous"] == 12
    assert math.isfinite(viewers["updated_at"])


def test_viewers_frame_is_broadcast_on_the_live_socket(client, ingest_token, stream_id):
    class FakeWs:
        def __init__(self):
            self.sent = []

        async def send_text(self, text):
            self.sent.append(json.loads(text))

    fake = FakeWs()
    event_bus.ws_clients.add(fake)
    try:
        _send(client, ingest_token, [_frame(stream_id)])
    finally:
        event_bus.ws_clients.discard(fake)

    viewers_frames = [f for f in fake.sent if f.get("type") == "viewers"]
    assert viewers_frames, f"no viewers frame broadcast; got {fake.sent}"
    assert viewers_frames[-1]["count"] == 1234
    assert viewers_frames[-1]["stream_id"] == stream_id


def test_viewers_path_rejects_a_request_without_the_ingest_token(client, ingest_token, stream_id):
    from starlette.websockets import WebSocketDisconnect

    # No header: the handshake is closed before the socket is accepted, so no
    # frame can be written.
    with pytest.raises(WebSocketDisconnect):
        with client.websocket_connect("/ingest") as ws:
            ws.send_text(json.dumps(_frame(stream_id)))

    with pytest.raises(WebSocketDisconnect):
        with client.websocket_connect(
            "/ingest", headers={"Authorization": "Bearer operator-token"}
        ) as ws:
            ws.send_text(json.dumps(_frame(stream_id)))

    assert _row(stream_id) is None
