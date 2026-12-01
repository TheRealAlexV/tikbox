"""Regression: a live ``/ingest`` frame must reach the gamification engine.

Before the fix, ``websocket_ingest`` published the event onto ``event_bus``,
whose callback list was empty, so a 500-diamond gift from the real daemon moved
``points`` by zero while the simulator moved them through its own private
``UPDATE user_points``. These tests drive the real socket with the field names
the daemon actually sends.
"""

import json
import time

import pytest
from fastapi.testclient import TestClient

from backend.app import config
from backend.app.actions_engine import ActionsEngine
from backend.app.db import get_connection
from backend.app.main import app

INGEST_TOKEN = "live-ingest-regression-token-123456"


@pytest.fixture
def client(monkeypatch):
    monkeypatch.setattr(config, "TIKBOX_INGEST_TOKEN", INGEST_TOKEN, raising=False)

    # The seeded OBS/HA gift triggers would reach for 127.0.0.1; the wiring
    # under test is the points path, so dispatch is a no-op here.
    async def _skip(self, action_type, parameters):
        return {"status": "skipped", "action": action_type}

    monkeypatch.setattr(ActionsEngine, "execute_action", _skip)
    with TestClient(app) as c:
        yield c


def _send(client, frames):
    with client.websocket_connect(
        "/ingest", headers={"Authorization": f"Bearer {INGEST_TOKEN}"}
    ) as ws:
        for frame in frames:
            ws.send_text(json.dumps(frame))


def _gift_frame(user_id, **data):
    """A gift frame shaped exactly like the ingest daemon's."""
    return {
        "event_type": "gift",
        "timestamp": time.time(),
        "user_id": user_id,
        "username": f"{user_id}_name",
        "display_name": f"{user_id} display",
        "profile_picture_url": None,
        "data": {
            "gift_id": 5655,
            "gift_name": "Galaxy",
            "diamond_count": 500,
            "repeat_count": 1,
            "combo_count": 1,
            "repeat_end": True,
            "gift_type": 1,
            **data,
        },
        "is_simulated": False,
    }


def _row(user_id):
    with get_connection() as conn:
        row = conn.execute(
            "SELECT points, total_diamonds_gifted FROM user_points WHERE user_id = ?",
            (user_id,),
        ).fetchone()
    return (row["points"], row["total_diamonds_gifted"]) if row else (0, 0)


def _wait_points(user_id, expected, timeout=3.0):
    deadline = time.time() + timeout
    while time.time() < deadline:
        if _row(user_id) == expected:
            return True
        time.sleep(0.02)
    return _row(user_id) == expected


def test_live_gift_frame_credits_points(client):
    user_id = "live_gift_regression_user"
    _send(client, [_gift_frame(user_id)])
    assert _wait_points(user_id, (5000, 500)), _row(user_id)


def test_gift_combo_credits_once_on_final_frame(client):
    """A 5-repeat streak must credit one combo's worth, not five, not zero."""
    user_id = "live_combo_regression_user"
    frames = [
        _gift_frame(
            user_id,
            diamond_count=10,
            gift_type=2,
            repeat_end=False,
            repeat_count=i,
            combo_count=i,
        )
        for i in range(1, 6)
    ]
    frames.append(
        _gift_frame(
            user_id,
            diamond_count=10,
            gift_type=2,
            repeat_end=True,
            repeat_count=5,
            combo_count=5,
        )
    )
    _send(client, frames)
    # 10 diamonds x 5 repeats = 50 diamonds -> 500 points.
    assert _wait_points(user_id, (500, 50)), _row(user_id)
    # Past the 2000 ms debounce: a stale buffered frame must not credit twice.
    time.sleep(2.3)
    assert _row(user_id) == (500, 50)
