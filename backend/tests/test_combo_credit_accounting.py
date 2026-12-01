"""Accounting table for debounced gift streaks.

``repeat_count`` on a gift frame is the streak's own running total, and a
``repeat_end`` frame is the streak's last gift, so its count is *strictly
higher* than any frame the debounce already flushed for that streak. That gives
one rule, applied in ``EventBus.publish``:

    a terminal frame continues the flushed streak only when its repeat_count is
    greater than the flushed count, and then only the difference is new credit;
    a count at or below it cannot continue that streak, so the frame is a new
    streak that reused the key and is credited in full.

Both mistakes this file guards are silent: too much credit inflates the economy,
too little drops a gift the streamer never sees. So every case asserts the total
credited across all streams and viewers equals the expected number of gifts, not
just the shape of the last dispatch.
"""

import asyncio

import pytest

from backend.app import actions_engine as ae
from backend.app.db import init_db
from backend.app.event_bus import EventBus
from backend.app.gamification import LeaderboardEngine, PointsManager
from backend.app.models import TikTokEvent

DIAMONDS = 10
POINTS_PER_GIFT = DIAMONDS * 10  # PointsManager pays 10 points per diamond
PAUSE = "pause"
DRAIN = 0.2  # > debounce_ms, so every pending timer has fired

STREAM = "alpha"
USER = "combo_user"
DEFAULT_NAMES = {"stream": STREAM, "user": USER, "gift": 5655}


def frame(repeat: int, repeat_end: bool, **overrides) -> dict:
    return {"repeat": repeat, "end": repeat_end, **overrides}


def _event(step: dict) -> TikTokEvent:
    values = {**DEFAULT_NAMES, **step}
    return TikTokEvent(
        event_type="gift",
        user_id=values["user"],
        username=values["user"],
        stream_id=values["stream"],
        data={
            "gift_id": values["gift"],
            "gift_name": "Rose",
            "diamond_count": DIAMONDS,
            "repeat_count": values["repeat"],
            "combo_count": values["repeat"],
            "repeat_end": values["end"],
            "gift_type": 2,
        },
    )


# name, steps, expected gifts credited, streams the case touches
CASES = [
    pytest.param(
        "no pause",
        [frame(1, False), frame(2, False), frame(3, True)],
        3,
        [STREAM],
        id="no-pause",
    ),
    pytest.param(
        "one pause mid-streak",
        [frame(1, False), frame(2, False), PAUSE, frame(3, False), frame(4, False), frame(5, True)],
        5,
        [STREAM],
        id="one-pause",
    ),
    pytest.param(
        "two pauses in one streak",
        [frame(1, False), frame(2, False), PAUSE, frame(3, False), PAUSE, frame(4, False), frame(5, True)],
        5,
        [STREAM],
        id="two-pauses",
    ),
    pytest.param(
        "pause then terminal frame",
        [frame(1, False), frame(2, False), PAUSE, frame(4, True)],
        4,
        [STREAM],
        id="pause-then-terminal",
    ),
    pytest.param(
        "terminal frame with no prior flush",
        [frame(4, True)],
        4,
        [STREAM],
        id="terminal-no-flush",
    ),
    pytest.param(
        # A streak's own terminal frame always reports more than it flushed, so
        # a terminal frame reporting exactly the flushed count is a different
        # streak that reused the key: 2 flushed + a new 2-gift streak.
        "terminal count equals flushed count",
        [frame(1, False), frame(2, False), PAUSE, frame(2, True)],
        4,
        [STREAM],
        id="terminal-equals-flushed",
    ),
    pytest.param(
        # The reported regression: 2 flushed, then a single gift arrives as a
        # terminal frame of its own with repeat_count=1. It must credit 1 more.
        "stale flush record then a single gift",
        [frame(1, False), frame(2, False), PAUSE, frame(1, True)],
        3,
        [STREAM],
        id="stale-record-single-gift",
    ),
    pytest.param(
        "new streak starts non-terminal after a stale record",
        [frame(1, False), frame(2, False), PAUSE, frame(1, False), frame(2, False), frame(3, True)],
        5,
        [STREAM],
        id="new-streak-non-terminal",
    ),
    pytest.param(
        "two viewers, same gift, same stream, interleaved",
        [
            frame(1, False, user="viewer_a"),
            frame(1, False, user="viewer_b"),
            frame(2, False, user="viewer_a"),
            frame(2, False, user="viewer_b"),
            PAUSE,
        ],
        4,
        [STREAM],
        id="two-viewers-interleaved",
    ),
    pytest.param(
        "same viewer, same gift, two streams, interleaved",
        [
            frame(1, False, stream="room_a"),
            frame(1, False, stream="room_b"),
            frame(2, False, stream="room_a"),
            frame(2, False, stream="room_b"),
            PAUSE,
        ],
        4,
        ["room_a", "room_b"],
        id="two-streams-interleaved",
    ),
    pytest.param(
        "streak interrupted by a different gift",
        [frame(1, False), frame(2, False), PAUSE, frame(3, True, gift=7777)],
        5,
        [STREAM],
        id="different-gift-interrupts",
    ),
]


@pytest.mark.asyncio
@pytest.mark.parametrize("name,steps,expected,streams", CASES)
async def test_streak_credits_exactly_its_gifts(tmp_path, monkeypatch, name, steps, expected, streams):
    path = str(tmp_path / "combo.db")
    init_db(path)
    monkeypatch.setattr(ae, "points_manager", PointsManager(db_path=path))
    engine = ae.ActionsEngine(db_path=path)
    engine.triggers = []

    bus = EventBus(debounce_ms=50)  # DRAIN is far longer than this
    dispatched = []

    async def _to_engine(event: TikTokEvent) -> None:
        dispatched.append(int(event.data.get("repeat_count", 1) or 1))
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

    for step in steps:
        if step == PAUSE:
            await asyncio.sleep(DRAIN)
        else:
            await bus.publish(_event(step))
    await asyncio.sleep(DRAIN)

    board = LeaderboardEngine(db_path=path)
    credited_points = sum(
        row["points"]
        for stream in streams
        for row in board.get_leaderboard(stream_id=stream)
    )

    assert sum(dispatched) == expected, f"{name}: dispatched {dispatched}, expected {expected} gifts"
    assert credited_points == expected * POINTS_PER_GIFT, (
        f"{name}: credited {credited_points} points "
        f"({credited_points // POINTS_PER_GIFT} gifts), expected {expected} gifts"
    )
    # Nothing may leak onto the unscoped board either.
    assert board.get_leaderboard(stream_id="default") == []
