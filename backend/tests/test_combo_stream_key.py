"""Regression: the combo debounce key ignored the stream.

The buffer key was ``f"{user_id}:{gift_id}"``, so the same viewer sending the
same gift into two rooms inside one debounce window merged into a single buffer.
The merged buffer kept the first room's ``stream_id`` and the second room's
terminal frame dropped the first room's buffer, so one stream was credited twice
and the other never.
"""

import asyncio

import pytest

from backend.app import actions_engine as ae
from backend.app.db import init_db
from backend.app.event_bus import EventBus
from backend.app.gamification import LeaderboardEngine, PointsManager
from backend.app.models import TikTokEvent

USER = "two_room_gifter"
GIFT_ID = 5655
DIAMONDS = 10
ROOM_A = "room-two-a"
ROOM_B = "room-two-b"


def _gift(stream_id: str, repeat: int) -> TikTokEvent:
    return TikTokEvent(
        event_type="gift",
        user_id=USER,
        username=USER,
        stream_id=stream_id,
        data={
            "gift_id": GIFT_ID,
            "gift_name": "Rose",
            "diamond_count": DIAMONDS,
            "repeat_count": repeat,
            "combo_count": repeat,
            "repeat_end": False,
            # What the connector actually sends for a live v3 gift: the proto
            # has no giftDetails, so gift_type is 1 and the debounce must not
            # depend on it.
            "gift_type": 1,
        },
    )


@pytest.mark.asyncio
async def test_same_gift_in_two_rooms_credits_both_streams(tmp_path, monkeypatch):
    path = str(tmp_path / "two-rooms.db")
    init_db(path)
    monkeypatch.setattr(ae, "points_manager", PointsManager(db_path=path))
    engine = ae.ActionsEngine(db_path=path)
    engine.triggers = []

    bus = EventBus(debounce_ms=50)

    async def _to_engine(event: TikTokEvent) -> None:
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

    # The same viewer, the same gift, two rooms, interleaved inside one window.
    for repeat in (1, 2):
        await bus.publish(_gift(ROOM_A, repeat))
        await bus.publish(_gift(ROOM_B, repeat))
    await asyncio.sleep(0.2)  # both debounce timers fire

    board = LeaderboardEngine(db_path=path)
    expected = [(USER, 2 * DIAMONDS * 10)]
    assert [(r["user_id"], r["points"]) for r in board.get_leaderboard(stream_id=ROOM_A)] == expected
    assert [(r["user_id"], r["points"]) for r in board.get_leaderboard(stream_id=ROOM_B)] == expected
    assert board.get_leaderboard(stream_id="default") == []
