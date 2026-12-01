"""Regression: a live gift must credit the stream that sent it.

``_dispatch_to_actions_engine`` rebuilt the payload from the event's top-level
fields plus its ``data`` body, and never carried ``stream_id`` across. The
engine reads ``payload["stream_id"]``, so it always fell back to "default" and
every live gift credited the wrong leaderboard, whatever the daemon sent. A
suite that only ever exercises one stream cannot see that, so this test asserts
the negative as well: nothing lands on "default".
"""

import json
import time
from contextlib import closing

import pytest
from fastapi.testclient import TestClient

from backend.app import config
from backend.app.actions_engine import ActionsEngine
from backend.app.db import get_connection
from backend.app.main import app

INGEST_TOKEN = "live-stream-scope-token-123456"
STREAM = "alpha"
USER = "stream_scope_user"


@pytest.fixture
def client(monkeypatch):
    monkeypatch.setattr(config, "TIKBOX_INGEST_TOKEN", INGEST_TOKEN, raising=False)

    # Seeded OBS/HA triggers would reach for 127.0.0.1; only the points path is
    # under test here.
    async def _skip(self, action_type, parameters):
        return {"status": "skipped", "action": action_type}

    monkeypatch.setattr(ActionsEngine, "execute_action", _skip)
    with TestClient(app) as c:
        yield c


def _points(stream_id, user_id=USER):
    with get_connection() as conn:
        row = conn.execute(
            "SELECT points FROM user_points WHERE stream_id = ? AND user_id = ?",
            (stream_id, user_id),
        ).fetchone()
    return row["points"] if row else 0


def _wait_for(expected, stream_id, timeout=5.0):
    deadline = time.time() + timeout
    while time.time() < deadline:
        if _points(stream_id) == expected:
            return True
        time.sleep(0.02)
    return _points(stream_id) == expected


def test_live_gift_credits_the_stream_it_came_from(client):
    frame = {
        "event_type": "gift",
        "timestamp": time.time(),
        "user_id": USER,
        "username": f"{USER}_name",
        "display_name": "stream scope",
        "stream_id": STREAM,
        "data": {
            "gift_id": 5655,
            "gift_name": "Galaxy",
            "diamond_count": 500,
            "repeat_count": 1,
            "combo_count": 1,
            "repeat_end": True,
            "gift_type": 1,
        },
    }
    with client.websocket_connect(
        "/ingest", headers={"Authorization": f"Bearer {INGEST_TOKEN}"}
    ) as ws:
        ws.send_text(json.dumps(frame))

    # 500 diamonds at the default multiplier of 10.
    assert _wait_for(5000, STREAM), _points(STREAM)
    assert _points("default") == 0


def test_live_chat_event_scoped_to_stream_updates_points_row_only_on_that_stream(client):
    """An event on 'alpha' creates/updates user_points on 'alpha', not 'default'."""
    user_id = f"stream_scope_chat_{time.time_ns()}"
    frame = {
        "event_type": "chat",
        "timestamp": time.time(),
        "user_id": user_id,
        "username": "chatter_alpha",
        "display_name": "Chatter Alpha",
        "stream_id": "alpha",
        "data": {"comment": "hello from alpha"},
    }
    with client.websocket_connect(
        "/ingest", headers={"Authorization": f"Bearer {INGEST_TOKEN}"}
    ) as ws:
        ws.send_text(json.dumps(frame))

    # Give websocket handler time to process record_event_in_db
    time.sleep(0.1)

    with closing(get_connection()) as conn:
        alpha_row = conn.execute(
            "SELECT user_id, username FROM user_points WHERE stream_id = 'alpha' AND user_id = ?",
            (user_id,),
        ).fetchone()
        default_row = conn.execute(
            "SELECT user_id FROM user_points WHERE stream_id = 'default' AND user_id = ?",
            (user_id,),
        ).fetchone()

    assert alpha_row is not None
    assert alpha_row["username"] == "chatter_alpha"
    assert default_row is None
