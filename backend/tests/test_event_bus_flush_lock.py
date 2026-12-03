"""The gift flush paths must not await anything while holding the bus lock.

``_flush_combo`` (the debounce timer) and ``_buffer_gift_combo`` both used to
run ``await self._dispatch_event(payload)`` inside ``async with self._lock``.
Dispatch awaits every registered callback and every overlay socket, so a slow
callback stalled unrelated publishes, and a callback that publishes a gift
re-entered ``_publish_gift`` and blocked forever: ``asyncio.Lock`` is not
reentrant. ``_publish_gift`` already had the right shape -- mutate state under
the lock, dispatch after releasing it -- and the flush paths must match it.

The third case is eviction: ``_prune_credited`` used to drop the oldest record
above the cap whether or not it was closed. Dropping an open (mid-streak)
record lets the later flush pay the whole streak again.
"""

import asyncio
import time

import pytest

from backend.app.event_bus import EventBus
from backend.app.models import TikTokEvent

DIAMONDS = 10


def _gift(gift_id: int, group: str, repeat: int = 1, repeat_end: bool = True) -> TikTokEvent:
    return TikTokEvent(
        event_type="gift",
        user_id="flush_lock_user",
        username="flush_lock_user",
        stream_id="alpha",
        data={
            "gift_id": gift_id,
            "gift_name": "Rose",
            "diamond_count": DIAMONDS,
            "repeat_count": repeat,
            "combo_count": repeat,
            "repeat_end": repeat_end,
            "group_id": group,
            "gift_type": 1,
        },
    )


@pytest.mark.asyncio
async def test_callback_publishing_a_gift_does_not_deadlock():
    """A publish from inside a callback must not block on the flush's lock."""
    bus = EventBus(debounce_ms=10)
    seen = []

    async def callback(event):
        seen.append(event.data["gift_id"])
        if event.data["gift_id"] == 111:
            # The callback publishes a second gift, exactly as a trigger action
            # or an automation would. This re-enters the bus.
            await bus._publish_gift(_gift(222, group="g2"))

    bus.register_callback(callback)
    outer = _gift(111, group="g1")
    await bus._buffer_gift_combo(outer)
    key = bus._combo_key(outer)

    # Without a timeout the bug hangs the whole test session.
    await asyncio.wait_for(bus._flush_combo(key), timeout=2.0)

    assert sorted(seen) == [111, 222]


@pytest.mark.asyncio
async def test_slow_callback_does_not_delay_an_unrelated_publish():
    """A sleeping callback on one streak must not hold the lock across a publish."""
    bus = EventBus(debounce_ms=10)
    slow_seen = asyncio.Event()

    async def callback(event):
        if event.data["gift_id"] == 111:
            slow_seen.set()
            await asyncio.sleep(0.5)

    bus.register_callback(callback)
    slow = _gift(111, group="g1")
    await bus._buffer_gift_combo(slow)
    flush = asyncio.create_task(bus._flush_combo(bus._combo_key(slow)))
    await asyncio.wait_for(slow_seen.wait(), timeout=1.0)

    started = time.monotonic()
    await asyncio.wait_for(bus._publish_gift(_gift(222, group="g2")), timeout=1.0)
    elapsed = time.monotonic() - started

    # The 0.5 s that remains of the callback is the difference between the
    # locked and unlocked shapes; a healthy bus pays microseconds.
    assert elapsed < 0.05, f"unrelated publish delayed {elapsed:.3f}s"
    await asyncio.wait_for(flush, timeout=2.0)


def test_prune_never_evicts_an_open_record_while_closed_ones_exist():
    """Over cap, eviction must take closed records; open ones are mid-streak."""
    bus = EventBus()
    bus.CREDITED_MAX = 2
    now = time.time()
    bus._credited = {
        "open-oldest": {"count": 3, "seen": now - 100, "closed": False},
        "closed-a": {"count": 5, "seen": now - 50, "closed": True},
        "closed-b": {"count": 7, "seen": now - 10, "closed": True},
    }

    bus._prune_credited(now)

    assert "open-oldest" in bus._credited
    assert "closed-a" not in bus._credited


def test_prune_skips_eviction_when_every_record_is_open():
    """With no closed record to drop, going over the cap is the lesser evil."""
    bus = EventBus()
    bus.CREDITED_MAX = 1
    now = time.time()
    bus._credited = {
        "open-a": {"count": 3, "seen": now - 100, "closed": False},
        "open-b": {"count": 5, "seen": now - 50, "closed": False},
    }

    bus._prune_credited(now)

    assert set(bus._credited) == {"open-a", "open-b"}
