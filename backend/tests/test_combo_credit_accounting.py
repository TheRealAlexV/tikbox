"""Accounting table for debounced gift streaks, on production-shaped frames.

``repeat_count`` is the streak's running total on *every* gift frame, so the
gift path is debounced on ``repeat_end`` alone, never on ``gift_type``: a live
v3 gift has no ``giftDetails``, so the connector sends ``gift_type: 1`` for
every real gift. Frames here therefore look like live ones -- no ``gift_type``
at all, or 1 -- and only the streak id differs.

The rule, in ``EventBus._pay_streak``: a gift frame carries its streak's running
total, so a frame whose count is above what the streak already paid for owes
only the difference. With a ``group_id`` the key names one streak exactly, so a
count at or below the record is a duplicate frame and owes nothing. Without one
the count is the only signal, and a count at or below the record is treated as a
new streak reusing the key, credited in full: an over-credit is visible in the
economy, a dropped gift is invisible to the streamer.

Both mistakes are silent, so every case asserts the total credited across every
stream and viewer, not the shape of the last dispatch.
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
STREAM = "alpha"
USER = "combo_user"
DEFAULT_NAMES = {"stream": STREAM, "user": USER, "gift": 5655}
GROUP_A = "7000000000000000001"
GROUP_B = "7000000000000000002"
NO_GIFT_TYPE = None  # a live v3 gift: the key is absent, not 2


def frame(repeat: int, repeat_end: bool, **overrides) -> dict:
    return {"repeat": repeat, "end": repeat_end, **overrides}


def _event(step: dict, gift_type=NO_GIFT_TYPE) -> TikTokEvent:
    values = {**DEFAULT_NAMES, **step}
    data = {
        "gift_id": values["gift"],
        "gift_name": "Rose",
        "diamond_count": DIAMONDS,
        "repeat_count": values["repeat"],
        "combo_count": values["repeat"],
        "repeat_end": values["end"],
    }
    if gift_type is not None:
        data["gift_type"] = gift_type
    if values.get("group") is not None:
        data["group_id"] = values["group"]
    return TikTokEvent(
        event_type="gift",
        user_id=values["user"],
        username=values["user"],
        stream_id=values["stream"],
        data=data,
    )


async def _credit(tmp_path, monkeypatch, steps, streams, *, debounce_ms=50, gift_type=NO_GIFT_TYPE):
    """Publish ``steps`` through a bus wired to the real engine; count what paid."""
    path = str(tmp_path / "combo.db")
    init_db(path)
    monkeypatch.setattr(ae, "points_manager", PointsManager(db_path=path))
    engine = ae.ActionsEngine(db_path=path)
    engine.triggers = []

    bus = EventBus(debounce_ms=debounce_ms)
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

    pause = max(0.2, debounce_ms / 1000.0 + 0.15)  # longer than the debounce
    for step in steps:
        if step == PAUSE:
            await asyncio.sleep(pause)
        else:
            await bus.publish(_event(step, gift_type=gift_type))
    await asyncio.sleep(pause)

    board = LeaderboardEngine(db_path=path)
    credited_points = sum(
        row["points"]
        for stream in streams
        for row in board.get_leaderboard(stream_id=stream)
    )
    return dispatched, credited_points, board


# name, steps, expected gifts credited, streams touched
CASES = [
    pytest.param("no pause", [frame(1, False), frame(2, False), frame(3, True)], 3, [STREAM], id="no-pause"),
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
    pytest.param("terminal frame with no prior flush", [frame(4, True)], 4, [STREAM], id="terminal-no-flush"),
    pytest.param(
        # No group id: a terminal frame reporting exactly the credited count is
        # read as a new streak, because a streak's own later frames are always
        # higher. Crediting it beats dropping it.
        "terminal count equals credited count",
        [frame(1, False), frame(2, False), PAUSE, frame(2, True)],
        4,
        [STREAM],
        id="terminal-equals-credited",
    ),
    pytest.param(
        # 2 flushed, then a single gift arrives as its own terminal frame with
        # repeat_count=1. It must credit 1 more, not vanish.
        "stale record then a single gift",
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
    pytest.param(
        # Production shape: no gift_type key at all.
        "live shape, no gift_type key",
        [frame(1, False), frame(2, False), frame(3, True)],
        3,
        [STREAM],
        id="live-no-gift-type",
    ),
    pytest.param(
        "live shape, pause before the terminal frame",
        [frame(1, False), frame(2, False), PAUSE, frame(3, True)],
        3,
        [STREAM],
        id="live-pause-before-terminal",
    ),
    pytest.param(
        # A duplicated terminal frame must find count == credited and pay 0.
        "duplicate terminal frame",
        [
            frame(1, False, group=GROUP_A),
            frame(2, False, group=GROUP_A),
            PAUSE,
            frame(3, True, group=GROUP_A),
            frame(3, True, group=GROUP_A),
        ],
        3,
        [STREAM],
        id="duplicate-terminal",
    ),
    pytest.param(
        # A duplicated mid frame must not reset the streak's record.
        "duplicate mid frame",
        [
            frame(1, False, group=GROUP_A),
            frame(2, False, group=GROUP_A),
            PAUSE,
            frame(2, False, group=GROUP_A),
            frame(3, True, group=GROUP_A),
        ],
        3,
        [STREAM],
        id="duplicate-mid",
    ),
    pytest.param(
        "two streaks with distinct group ids, back to back",
        [
            frame(1, False, group=GROUP_A),
            frame(2, False, group=GROUP_A),
            frame(3, True, group=GROUP_A),
            frame(1, False, group=GROUP_B),
            frame(2, False, group=GROUP_B),
            frame(3, True, group=GROUP_B),
        ],
        6,
        [STREAM],
        id="two-group-streaks",
    ),
    pytest.param(
        # No group id: the second streak lands inside the first one's window and
        # its lower counts must not overwrite the buffered ones.
        "second streak collapses into the first window",
        [frame(1, False), frame(2, False), frame(1, False), frame(2, False), frame(3, True)],
        5,
        [STREAM],
        id="collapsed-second-streak",
    ),
]


@pytest.mark.asyncio
@pytest.mark.parametrize("name,steps,expected,streams", CASES)
async def test_streak_credits_exactly_its_gifts(tmp_path, monkeypatch, name, steps, expected, streams):
    dispatched, credited_points, board = await _credit(tmp_path, monkeypatch, steps, streams)

    assert sum(dispatched) == expected, f"{name}: dispatched {dispatched}, expected {expected} gifts"
    assert credited_points == expected * POINTS_PER_GIFT, (
        f"{name}: credited {credited_points} points "
        f"({credited_points // POINTS_PER_GIFT} gifts), expected {expected} gifts"
    )
    # Nothing may leak onto the unscoped board either.
    assert board.get_leaderboard(stream_id="default") == []


@pytest.mark.asyncio
async def test_live_shape_streak_held_over_the_real_debounce(tmp_path, monkeypatch):
    """The same live payload against the production 2000 ms debounce."""
    steps = [frame(1, False), frame(2, False), PAUSE, frame(3, True)]
    dispatched, credited_points, _ = await _credit(
        tmp_path, monkeypatch, steps, [STREAM], debounce_ms=2000
    )

    assert sum(dispatched) == 3, f"dispatched {dispatched}, expected 3 gifts"
    assert credited_points == 3 * POINTS_PER_GIFT
