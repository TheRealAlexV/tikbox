"""Landing the wheel's "Bonus 500 Points" slice must actually pay it.

The default wheel advertises the slice with ``action_type="points_bonus"`` but
``execute_action`` had no handler, so the overlay named a prize and the balance
never moved. These tests force the wheel onto the bonus slice and read the
balance back from the real points path.
"""

import pytest

from backend.app import actions_engine as engine_module
from backend.app.actions_engine import ActionsEngine
from backend.app.event_bus import event_bus
from backend.app.gamification import WheelOfActions, WheelSlice, points_manager

STREAM = "bonus-stream"


@pytest.fixture
def engine():
    return ActionsEngine()


@pytest.fixture
def bonus_wheel(monkeypatch):
    wheel = WheelOfActions(
        slices=[
            WheelSlice(
                label="Bonus 500 Points",
                action_type="points_bonus",
                action_payload={"points": 500},
            )
        ]
    )

    def _wheel(stream_id="default"):
        return wheel

    monkeypatch.setattr(engine_module, "get_wheel_of_actions", _wheel)
    return wheel


@pytest.fixture(autouse=True)
def quiet_bus(monkeypatch):
    async def _noop(payload):
        return None

    monkeypatch.setattr(event_bus, "broadcast", _noop)


def _balance(user_id, stream=STREAM):
    from backend.app.db import get_connection

    with get_connection() as conn:
        row = conn.execute(
            "SELECT points, source FROM user_points WHERE stream_id = ? AND user_id = ?",
            (stream, user_id),
        ).fetchone()
        return (row["points"], row["source"]) if row else (None, None)


def _ledger(user_id):
    from backend.app.db import get_connection

    with get_connection() as conn:
        rows = conn.execute(
            "SELECT delta, stream_id FROM point_events WHERE user_id = ? ORDER BY id",
            (user_id,),
        ).fetchall()
    return [(row["delta"], row["stream_id"]) for row in rows]


def _seed(user_id, points, stream=STREAM):
    for _ in range(points // points_manager.points_per_chat):
        points_manager.record_activity(
            user_id, user_id, activity_type="chat", stream_id=stream
        )


@pytest.mark.asyncio
async def test_execute_action_credits_the_bonus_once(engine, bonus_wheel):
    res = await engine.execute_action(
        "wheel_spin",
        {"stream_id": STREAM, "user_id": "u-bonus", "username": "alice"},
    )
    assert res["result"]["selected_slice"]["action_type"] == "points_bonus"
    assert _balance("u-bonus")[0] == 500
    assert _ledger("u-bonus") == [(500, STREAM)]

    await engine.execute_action(
        "wheel_spin",
        {"stream_id": STREAM, "user_id": "u-bonus", "username": "alice"},
    )
    # Exactly one 500 credit per spin, not one per call inside a spin.
    assert _balance("u-bonus")[0] == 1000


@pytest.mark.asyncio
async def test_viewer_spin_command_pays_the_bonus(engine, bonus_wheel):
    # !spin costs 100 points, so seed exactly that, then land the bonus slice.
    _seed("u-viewer", 100)
    assert _balance("u-viewer")[0] == 100

    result = await engine._handle_chat_command(
        "u-viewer", "viewer", "!spin", stream_id=STREAM
    )
    assert result["status"] == "success"
    assert result["spin"]["selected_slice"]["action_type"] == "points_bonus"
    assert _balance("u-viewer")[0] == 500


@pytest.mark.asyncio
async def test_simulated_spin_does_not_credit_a_real_viewer(engine, bonus_wheel):
    await engine.execute_action(
        "wheel_spin",
        {
            "stream_id": STREAM,
            "user_id": "u-sim",
            "username": "simviewer",
            "is_simulated": True,
        },
    )
    points, source = _balance("u-sim")
    assert points == 500
    assert source == "sim"
    assert _ledger("u-sim") == [(500, STREAM)]

    from backend.app.db import get_connection

    with get_connection() as conn:
        real = conn.execute(
            "SELECT COUNT(*) AS n FROM user_points "
            "WHERE stream_id = ? AND user_id = ? AND source = 'real'",
            (STREAM, "u-sim"),
        ).fetchone()["n"]
    assert real == 0
