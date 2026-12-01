"""Regression: a trigger action ran on the wrong stream.

``process_tiktok_event`` derives ``stream_id`` from the payload and uses it for
points, goals and chat commands, but the trigger loop called
``execute_action(trigger.action_type, trigger.parameters)`` -- the stored
parameters, which never carry a stream. ``goal_progress``, ``extend_timer`` and
``wheel_spin`` all fall back to ``"default"`` when it is missing, so a gift on
stream B grew stream A's goal and extended stream A's timer.

The same three actions also broadcast frames with no ``stream_id``, so every
overlay accepted them as its own: stream B's goal bar animated with stream A's
numbers.
"""

import pytest

from backend.app import actions_engine as ae
from backend.app.db import init_db
from backend.app.gamification import PointsManager, get_goal_manager

STREAM = "trigger-scope"
USER = "trigger_gifter"
GOAL_KEY = "regression_goal_trigger_scope"


def _gift_payload(stream_id: str = STREAM) -> dict:
    return {
        "user_id": USER,
        "username": USER,
        "stream_id": stream_id,
        "gift_id": 5655,
        "gift_name": "Rose",
        "diamond_count": 10,
        "repeat_count": 1,
        "combo_count": 1,
        "repeat_end": True,
        "gift_type": 1,
    }


def _goal_current(stream_id: str) -> int:
    goal = get_goal_manager(stream_id).goals.get(GOAL_KEY)
    return goal["current"] if goal else 0


@pytest.fixture
def engine(tmp_path, monkeypatch):
    path = str(tmp_path / "trigger.db")
    init_db(path)
    monkeypatch.setattr(ae, "points_manager", PointsManager(db_path=path))
    eng = ae.ActionsEngine(db_path=path)
    eng.triggers = [
        ae.ActionTrigger(
            id="goal-on-gift",
            event_type="gift",
            min_diamonds=0,
            action_type="goal_progress",
            parameters={"goal_key": GOAL_KEY, "increment": 5},
        )
    ]
    return eng


@pytest.mark.asyncio
async def test_gift_trigger_advances_the_sending_stream(engine, monkeypatch):
    frames = []

    async def _capture(data):
        frames.append(data)

    monkeypatch.setattr(ae.event_bus, "broadcast", _capture)

    before_stream = _goal_current(STREAM)
    before_default = _goal_current("default")

    results = await engine.process_tiktok_event("gift", _gift_payload())

    assert [r.get("action") for r in results] == ["goal_progress"]
    assert _goal_current(STREAM) == before_stream + 5
    assert _goal_current("default") == before_default, "gift on a stream grew default's goal"

    goal_frames = [f for f in frames if f.get("type") == "goal_updated"]
    assert goal_frames, f"no goal_updated frame broadcast, got {frames}"
    assert goal_frames[0]["stream_id"] == STREAM


@pytest.mark.asyncio
async def test_stored_trigger_parameters_are_not_mutated(engine):
    await engine.process_tiktok_event("gift", _gift_payload())

    stored = engine.triggers[0].parameters
    assert stored == {"goal_key": GOAL_KEY, "increment": 5}
    assert "stream_id" not in stored
