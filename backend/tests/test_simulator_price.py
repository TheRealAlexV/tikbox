"""A simulated gift must never invent a price the live path would not credit.

Live ingest prices a gift only from the frame's ``diamond_count`` (or the old
``diamonds`` alias): absent, null or zero means "unpriced", credits nothing and
increments ``unpriced_gift_events``. The simulator may fill an absent price from
its catalog for a *known* gift name, but an unknown name must resolve to zero,
never to a fabricated minimum.
"""

import time

import pytest
from fastapi.testclient import TestClient
from pydantic import ValidationError

from backend.app.main import app
from backend.app.db import get_connection
from backend.app.models import SimulateGiftRequest


@pytest.fixture
def client():
    with TestClient(app) as c:
        yield c


def _balance(user_id):
    with get_connection() as conn:
        row = conn.execute(
            "SELECT points, total_diamonds_gifted FROM user_points "
            "WHERE stream_id = 'default' AND user_id = ?",
            (user_id,),
        ).fetchone()
    return (0, 0) if row is None else (row["points"], row["total_diamonds_gifted"])


def _unpriced_events(client):
    return client.get("/healthz").json()["unpriced_gift_events"]


def test_explicit_zero_credits_zero_and_counts_unpriced(client):
    user_id = f"sim_zero_{time.time_ns()}"
    before = _unpriced_events(client)
    resp = client.post("/api/simulator/gift", json={
        "username": "zero_gifter",
        "user_id": user_id,
        "gift_name": "Rose",
        "diamond_count": 0,
    })
    assert resp.status_code == 200
    assert resp.json()["data"]["diamond_count"] == 0
    assert _balance(user_id) == (0, 0)
    assert _unpriced_events(client) == before + 1


def test_unknown_gift_without_price_matches_live_unpriced_path(client):
    user_id = f"sim_unknown_{time.time_ns()}"
    before = _unpriced_events(client)
    resp = client.post("/api/simulator/gift", json={
        "username": "unknown_gifter",
        "user_id": user_id,
        "gift_name": "MysteryGiftNotInCatalog",
    })
    assert resp.status_code == 200
    assert resp.json()["data"]["diamond_count"] == 0
    assert _balance(user_id) == (0, 0)
    assert _unpriced_events(client) == before + 1


def test_named_gift_without_price_uses_catalog_price(client):
    user_id = f"sim_rose_{time.time_ns()}"
    before = _unpriced_events(client)
    resp = client.post("/api/simulator/gift", json={
        "username": "rose_gifter",
        "user_id": user_id,
        "gift_name": "Rose",
    })
    assert resp.status_code == 200
    assert resp.json()["data"]["diamond_count"] == 1
    assert _balance(user_id) == (10, 1)
    assert _unpriced_events(client) == before


def test_streak_of_five_credits_five_units_at_real_price(client):
    user_id = f"sim_streak5_{time.time_ns()}"
    group_id = f"group_streak5_{time.time_ns()}"
    resp = client.post("/api/simulator/gift", json={
        "username": "streaker",
        "user_id": user_id,
        "gift_name": "Lion",
        "diamond_count": 29999,
        "combo_count": 5,
        "repeat_count": 5,
        "repeat_end": True,
        "is_streak": True,
        "group_id": group_id,
        "msg_id": "msg_5",
    })
    assert resp.status_code == 200
    assert _balance(user_id) == (29999 * 5 * 10, 29999 * 5)


@pytest.mark.parametrize("diamond_count", [-1, 1_000_000])
def test_diamond_count_bounds_still_reject(diamond_count):
    with pytest.raises(ValidationError):
        SimulateGiftRequest(gift_name="Rose", diamond_count=diamond_count)
