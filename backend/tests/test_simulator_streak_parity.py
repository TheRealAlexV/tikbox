"""The simulator must be able to produce the events a live stream produces.

A fatal gift-credit bug shipped because the simulator could not reproduce the
shape that broke: a multi-frame streak, with an id a consumer could key off and
a repeat count it could trust. These tests pin the simulator to the live
``/ingest`` path rather than to its own idea of a gift, so the two cannot drift
apart again.

Credit rules being asserted are the live ones: ``repeat_count`` is the streak's
running total on *every* frame (so 1, 2, 3 is three gifts, not six), and the
debounced streak credits the terminal frame's total exactly once.
"""

import json
import os
import subprocess
import sys
import time
import uuid

import pytest
from fastapi.testclient import TestClient

from backend.app import config
from backend.app.actions_engine import ActionsEngine
from backend.app.db import get_connection
from backend.app.main import app

POINTS_PER_DIAMOND = 10  # PointsManager.diamond_multiplier, asserted below
INGEST_TOKEN = "simulator-parity-token-0123456789"
ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

# --- Red/green for a live streak vs a simulated one -------------------------


@pytest.fixture
def client(monkeypatch):
    monkeypatch.setattr(config, "TIKBOX_INGEST_TOKEN", INGEST_TOKEN, raising=False)

    # Seeded gift triggers reach for 127.0.0.1; the credit path is what these
    # tests assert, so dispatch is a no-op on both lanes.
    async def _skip(self, action_type, parameters):
        return {"status": "skipped", "action": action_type}

    monkeypatch.setattr(ActionsEngine, "execute_action", _skip)
    with TestClient(app) as c:
        yield c


def _points(user_id):
    with get_connection() as conn:
        row = conn.execute(
            "SELECT points, total_diamonds_gifted FROM user_points "
            "WHERE user_id = ? AND stream_id = 'default'",
            (user_id,),
        ).fetchone()
    return (row["points"], row["total_diamonds_gifted"]) if row else (0, 0)


def _live_frame(user_id, repeat_count, repeat_end, gift_id=5655, diamonds=1):
    return {
        "event_type": "gift",
        "timestamp": time.time(),
        "user_id": user_id,
        "username": f"{user_id}_name",
        "display_name": f"{user_id} display",
        "stream_id": "default",
        "data": {
            "gift_id": gift_id,
            "gift_name": "Rose",
            "diamond_count": diamonds,
            "repeat_count": repeat_count,
            "combo_count": repeat_count,
            "repeat_end": repeat_end,
        },
    }


def _send_live(client, frames):
    with client.websocket_connect(
        "/ingest", headers={"Authorization": f"Bearer {INGEST_TOKEN}"}
    ) as ws:
        for frame in frames:
            ws.send_text(json.dumps(frame))


def _send_simulated_streak(client, user_id, gift_id=5655):
    """Three frames of one streak through the simulator route."""
    for repeat, end in ((1, False), (2, False), (3, True)):
        resp = client.post(
            "/api/simulator/gift",
            json={
                "username": user_id,
                "user_id": user_id,
                "gift_name": "Rose",
                "diamond_count": 1,
                "combo_count": 3,
                "is_streak": True,
                "gift_id": gift_id,
                "repeat_count": repeat,
                "repeat_end": end,
            },
        )
        assert resp.status_code == 200, resp.text


def test_simulated_streak_credits_the_same_total_as_a_live_one(client):
    """3 frames of one streak = 3 gifts' worth of points, on both lanes.

    The regression this pins: crediting the buffered frames *and* the terminal
    frame again would pay 5 or 6 gifts' worth for a 3-frame streak.
    """
    live_user = f"parity_live_{uuid.uuid4().hex[:8]}"
    sim_user = f"parity_sim_{uuid.uuid4().hex[:8]}"

    _send_live(
        client,
        [
            _live_frame(live_user, 1, False),
            _live_frame(live_user, 2, False),
            _live_frame(live_user, 3, True),
        ],
    )
    _send_simulated_streak(client, sim_user)

    per_gift = 1 * POINTS_PER_DIAMOND
    assert _points(live_user) == (3 * per_gift, 3), "a live 3-frame streak pays 3 gifts"
    assert _points(sim_user) == _points(live_user), (
        "the simulator must reach the same credit total as the live path"
    )


def test_repeat_count_and_repeat_end_default_to_the_old_behaviour(client):
    """Omitted overrides stay exactly what the route did before."""
    user_id = f"default_repeat_{uuid.uuid4().hex[:8]}"
    resp = client.post(
        "/api/simulator/gift",
        json={
            "username": user_id,
            "user_id": user_id,
            "gift_name": "Rose",
            "diamond_count": 1,
            "combo_count": 4,
            "is_streak": False,
        },
    )
    assert resp.status_code == 200
    data = resp.json()["data"]
    assert data["repeat_count"] == 4  # combo_count, as before
    assert data["repeat_end"] is True  # not is_streak, as before


# --- A gift id a consumer can key off ---------------------------------------


def test_gift_id_is_the_same_for_the_same_name_across_requests(client):
    name = f"Parity Gift {uuid.uuid4().hex[:6]}"
    ids = []
    for _ in range(2):
        resp = client.post(
            "/api/simulator/gift",
            json={"username": "IdUser", "user_id": "id_user", "gift_name": name},
        )
        assert resp.status_code == 200
        ids.append(resp.json()["data"]["gift_id"])
    assert ids[0] == ids[1]


def test_gift_id_is_stable_across_interpreters(client):
    """A fresh process with a different PYTHONHASHSEED must agree.

    The builtin ``hash()`` this replaced was salted per process, so the same
    gift name got a different id after every restart.
    """
    script = (
        "from backend.app.routers.simulator import _stable_gift_id;"
        "print(_stable_gift_id('Rose'))"
    )

    def _in_subprocess(seed):
        env = dict(os.environ, PYTHONHASHSEED=str(seed), PYTHONPATH=ROOT)
        out = subprocess.run(
            [sys.executable, "-c", script],
            env=env,
            capture_output=True,
            text=True,
            timeout=120,
            check=True,
        )
        return int(out.stdout.strip())

    resp = client.post(
        "/api/simulator/gift",
        json={"username": "SeedUser", "user_id": "seed_user", "gift_name": "Rose"},
    )
    in_process = resp.json()["data"]["gift_id"]

    assert _in_subprocess(0) == _in_subprocess(424242) == in_process


def test_explicit_gift_id_is_honoured_verbatim(client):
    resp = client.post(
        "/api/simulator/gift",
        json={
            "username": "PinnedIdUser",
            "user_id": "pinned_id_user",
            "gift_name": "Rose",
            "gift_id": 424242,
        },
    )
    assert resp.status_code == 200
    assert resp.json()["data"]["gift_id"] == 424242


# --- follow badges, the same on every simulated event ------------------------


FOLLOW_ENDPOINTS = (
    ("/api/simulator/gift", {"gift_name": "Rose"}),
    ("/api/simulator/chat", {"comment": "hi"}),
    ("/api/simulator/like", {"like_count": 3}),
)


@pytest.mark.parametrize("path,extra", FOLLOW_ENDPOINTS)
def test_follow_status_defaults_to_zero(client, path, extra):
    resp = client.post(
        path, json={"username": "BadgeUser", "user_id": "badge_user", **extra}
    )
    assert resp.status_code == 200
    assert resp.json()["data"]["follow_status"] == 0
    assert resp.json()["data"]["follow_role"] == 0


@pytest.mark.parametrize("path,extra", FOLLOW_ENDPOINTS)
def test_follow_status_is_honoured_when_sent(client, path, extra):
    resp = client.post(
        path,
        json={
            "username": "BadgeUser",
            "user_id": "badge_user",
            "follow_role": 2,
            "follow_status": 1,
            **extra,
        },
    )
    assert resp.status_code == 200
    assert resp.json()["data"]["follow_status"] == 1
    assert resp.json()["data"]["follow_role"] == 2  # unchanged behaviour


def test_gift_display_name_defaults_to_the_username(client):
    resp = client.post(
        "/api/simulator/gift",
        json={"username": "PlainGifter", "user_id": "plain_gifter"},
    )
    assert resp.status_code == 200
    assert resp.json()["display_name"] == "PlainGifter"
