"""A gift that says zero units must never be rounded up to one.

``SimulateGiftRequest`` accepted ``combo_count=0`` (``ge=0``) and any integer
``repeat_count``, and the engine then ran ``int(payload.get("repeat_count", 1)
or 1)``: an explicit zero became a credited unit. The API now rejects an
explicit zero with a 422, and the engine skips the credit for a live frame that
carries one, so only a gift that says it happened at least once can pay.
"""

import asyncio

import pytest
from pydantic import ValidationError

from backend.app import actions_engine as ae
from backend.app.db import get_connection, init_db
from backend.app.gamification import PointsManager
from backend.app.models import SimulateGiftRequest


def test_combo_count_zero_is_rejected():
    with pytest.raises(ValidationError):
        SimulateGiftRequest(combo_count=0)


def test_repeat_count_zero_is_rejected():
    # Decided the same way as combo_count: a streak's running total counts
    # units, so 0 is a validation error rather than a silent promotion to 1.
    with pytest.raises(ValidationError):
        SimulateGiftRequest(repeat_count=0)


def test_one_unit_and_omitted_still_work():
    assert SimulateGiftRequest(combo_count=1).combo_count == 1
    assert SimulateGiftRequest(repeat_count=5).repeat_count == 5
    # Omitted repeat_count still means "derive it from combo_count/is_streak".
    assert SimulateGiftRequest().repeat_count is None


def _points(db_path, user_id):
    with get_connection(db_path) as conn:
        row = conn.execute(
            "SELECT points, total_diamonds_gifted FROM user_points WHERE user_id = ?",
            (user_id,),
        ).fetchone()
    return None if row is None else (row["points"], row["total_diamonds_gifted"])


def _engine(tmp_path, monkeypatch, name):
    path = str(tmp_path / name)
    init_db(path)
    monkeypatch.setattr(ae, "points_manager", PointsManager(db_path=path))
    engine = ae.ActionsEngine(db_path=path)
    engine.triggers = []
    return engine, path


def test_engine_credits_nothing_for_a_zero_unit_frame(tmp_path, monkeypatch):
    engine, path = _engine(tmp_path, monkeypatch, "zero_units.db")
    unpriced_before = engine.unpriced_gifts

    asyncio.run(engine.process_tiktok_event("gift", {
        "gift_id": 5655, "gift_name": "Rose", "diamond_count": 10,
        "repeat_count": 0, "user_id": "zero_unit_gifter",
        "username": "zero_unit_gifter", "stream_id": "default",
    }))

    assert _points(path, "zero_unit_gifter") is None
    # A zero-unit gift is priced, just empty: it is not an unpriced gift either.
    assert engine.unpriced_gifts == unpriced_before


def test_engine_still_credits_the_units_a_frame_reports(tmp_path, monkeypatch):
    engine, path = _engine(tmp_path, monkeypatch, "two_units.db")

    asyncio.run(engine.process_tiktok_event("gift", {
        "gift_id": 5655, "gift_name": "Rose", "diamond_count": 10,
        "repeat_count": 2, "user_id": "two_unit_gifter",
        "username": "two_unit_gifter", "stream_id": "default",
    }))

    # 2 units x 10 diamonds x the 10 points-per-diamond multiplier.
    assert _points(path, "two_unit_gifter") == (200, 20)
