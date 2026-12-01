"""Regression: a paused gift combo was credited twice.

``_flush_combo`` set the buffer's ``repeat_end`` and dispatched it, and then
``publish`` dispatched the combo's own terminal frame as well. Both frames reach
``process_tiktok_event``, which credits ``diamonds * repeat_count``, and
``repeat_count`` is cumulative inside a combo -- so a 5-gift streak that paused
longer than the debounce credited 3 (the flush) + 5 (the terminal frame) = 8
gifts' worth of points.

The fix dispatches only the difference: the flush records the repeat count it
credited and the terminal frame carries the remainder.
"""

import asyncio

import pytest

from backend.app import actions_engine as ae
from backend.app.db import init_db
from backend.app.event_bus import EventBus
from backend.app.gamification import LeaderboardEngine, PointsManager
from backend.app.models import TikTokEvent

STREAM = "alpha"
USER = "combo_pause_user"
GIFT_ID = 5655
DIAMONDS = 10
POINTS = DIAMONDS * 10  # 10 points per diamond; 5 gifts = 500


def _gift(repeat: int, repeat_end: bool) -> TikTokEvent:
    return TikTokEvent(
        event_type="gift",
        user_id=USER,
        username=USER,
        stream_id=STREAM,
        data={
            "gift_id": GIFT_ID,
            "gift_name": "Rose",
            "diamond_count": DIAMONDS,
            "repeat_count": repeat,
            "combo_count": repeat,
            "repeat_end": repeat_end,
            "gift_type": 2,
        },
    )


@pytest.mark.asyncio
async def test_paused_combo_credits_each_gift_exactly_once(tmp_path, monkeypatch):
    path = str(tmp_path / "combo.db")
    init_db(path)
    monkeypatch.setattr(ae, "points_manager", PointsManager(db_path=path))
    engine = ae.ActionsEngine(db_path=path)
    engine.triggers = []

    bus = EventBus(debounce_ms=50)
    dispatched = []

    async def _to_engine(event: TikTokEvent) -> None:
        repeat = int(event.data.get("repeat_count", 1) or 1)
        dispatched.append(repeat)
        payload = {
            **event.data,
            "user_id": event.user_id,
            "username": event.username,
            "stream_id": event.stream_id,
        }
        await engine.process_tiktok_event("gift", payload)

    bus.register_callback(_to_engine)

    # A 5-gift streak whose first 3 gifts land, then the viewer pauses past the
    # debounce, then the rest of the streak arrives as one terminal frame.
    for repeat in (1, 2, 3):
        await bus.publish(_gift(repeat, repeat_end=False))
    await asyncio.sleep(0.2)  # debounce timer flushes the 3 buffered repeats
    assert dispatched == [3]

    await bus.publish(_gift(5, repeat_end=True))

    # 3 credited by the flush + only the 2 missing gifts from the terminal frame.
    assert dispatched == [3, 2], f"double credit: dispatched repeat counts {dispatched}"
    board = LeaderboardEngine(db_path=path).get_leaderboard(stream_id=STREAM)
    assert [(r["user_id"], r["points"]) for r in board] == [(USER, 5 * POINTS)]
    assert LeaderboardEngine(db_path=path).get_leaderboard(stream_id="default") == []


@pytest.mark.asyncio
async def test_terminal_frame_with_no_prior_flush_is_untouched(tmp_path, monkeypatch):
    """The delta must not shrink a combo that never paused."""
    path = str(tmp_path / "combo-untouched.db")
    init_db(path)
    monkeypatch.setattr(ae, "points_manager", PointsManager(db_path=path))
    engine = ae.ActionsEngine(db_path=path)
    engine.triggers = []

    bus = EventBus(debounce_ms=50)
    dispatched = []

    async def _to_engine(event: TikTokEvent) -> None:
        repeat = int(event.data.get("repeat_count", 1) or 1)
        dispatched.append(repeat)
        await engine.process_tiktok_event(
            "gift",
            {
                **event.data,
                "user_id": event.user_id,
                "username": event.username,
                "stream_id": event.stream_id,
            },
        )

    bus.register_callback(_to_engine)

    await bus.publish(_gift(1, repeat_end=False))
    await bus.publish(_gift(4, repeat_end=True))

    assert dispatched == [4]
    board = LeaderboardEngine(db_path=path).get_leaderboard(stream_id=STREAM)
    assert [(r["user_id"], r["points"]) for r in board] == [(USER, 4 * POINTS)]
