"""Gift triggers are priced on the same total the credit uses.

``repeat_count`` is the streak's running total, so a 5 x 10 streak is worth 50
diamonds and the points ledger credits 50. The trigger loop re-parsed the raw
per-gift ``diamond_count``, so ``min_diamonds: 50`` never fired on that streak.
Separately, a non-numeric ``diamond_count`` raised ``ValueError`` inside the
trigger loop, which the event bus swallowed, so points were credited while
every trigger for the event was silently skipped.
"""

import pytest

from backend.app import actions_engine as ae
from backend.app.db import init_db
from backend.app.gamification import PointsManager

STREAM = "trigger-total"
USER = "trigger_total_user"
GOAL_KEY = "regression_goal_trigger_total"


def _gift_payload(*, diamonds, repeat):
    return {
        "user_id": USER,
        "username": USER,
        "stream_id": STREAM,
        "gift_id": 5655,
        "gift_name": "Rose",
        "diamond_count": diamonds,
        "repeat_count": repeat,
        "combo_count": repeat,
        "repeat_end": True,
        "gift_type": 1,
    }


def _goal_current(stream: str) -> int:
    goal = ae.get_goal_manager(stream).goals.get(GOAL_KEY)
    return goal["current"] if goal else 0


@pytest.fixture
def engine(tmp_path, monkeypatch):
    path = str(tmp_path / "trigger_total.db")
    init_db(path)
    monkeypatch.setattr(ae, "points_manager", PointsManager(db_path=path))
    eng = ae.ActionsEngine(db_path=path)
    eng.triggers = [
        ae.ActionTrigger(
            id="threshold_50",
            event_type="gift",
            min_diamonds=50,
            action_type="goal_progress",
            parameters={"goal_key": GOAL_KEY, "amount": 1},
        )
    ]
    return eng


@pytest.mark.asyncio
async def test_streak_fires_a_trigger_at_its_total_value(engine):
    """5 gifts of 10 diamonds is 50 paid diamonds and must meet ``min 50``."""
    stream = f"{STREAM}_streak"
    results = await engine.process_tiktok_event(
        "gift", {**_gift_payload(diamonds=10, repeat=5), "stream_id": stream}
    )

    assert results, "a 5 x 10 streak paid 50 diamonds but no trigger fired"
    assert _goal_current(stream) == 1


@pytest.mark.asyncio
async def test_non_numeric_diamond_count_does_not_skip_triggers(engine):
    """An unparseable price is 0 diamonds, never a swallowed exception."""
    stream = f"{STREAM}_unparseable"
    engine.triggers = [
        ae.ActionTrigger(
            id="any_gift",
            event_type="gift",
            min_diamonds=0,
            action_type="goal_progress",
            parameters={"goal_key": GOAL_KEY, "amount": 1},
        )
    ]

    results = await engine.process_tiktok_event(
        "gift", {**_gift_payload(diamonds="not-a-number", repeat=1), "stream_id": stream}
    )

    assert results, "an unparseable price skipped every trigger for the gift"
    assert _goal_current(stream) == 1
