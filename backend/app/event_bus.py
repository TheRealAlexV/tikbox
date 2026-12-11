import asyncio
import json
import logging
import time
from typing import Dict, Any, List, Set, Optional, Callable
import websockets
from .models import TikTokEvent
from .config import COMBO_DEBOUNCE_MS
from .scoping import ALL, Scope

logger = logging.getLogger("tikbox.event_bus")

class EventBus:
    def __init__(self, debounce_ms: int = COMBO_DEBOUNCE_MS):
        self.debounce_ms = debounce_ms
        self.subscribers: Set[asyncio.Queue] = set()
        self.ws_clients: Set[Any] = set()
        # Tenancy scope per socket. Absent means ALL (register_ws default), so a
        # socket added directly to ``ws_clients`` keeps today's behaviour.
        self.ws_scopes: Dict[Any, Scope] = {}
        self.callbacks: List[Callable[[TikTokEvent], Any]] = []
        
        # Debounce tracking for gift streaks: key = stream + viewer + gift, and
        # the streak's group id when the daemon sends one.
        self._pending_combos: Dict[str, TikTokEvent] = {}
        self._combo_timers: Dict[str, asyncio.TimerHandle] = {}
        # Credit accounting per streak key:
        #   {"count": gifts already credited, "seen": last frame, "closed": bool}
        # ``repeat_count`` is the streak's running total, so a streak that pauses
        # longer than the debounce is flushed part way and every later frame for
        # it may only dispatch what this record has not paid yet.
        self._credited: Dict[str, Dict[str, Any]] = {}
        self._lock = asyncio.Lock()

    # Duplicate detection only needs recent streaks, so the record map is
    # bounded: closed streaks are forgotten after CREDITED_TTL_S and, whatever
    # their age, the oldest entries are dropped above CREDITED_MAX. A
    # long-lived daemon sees hundreds of thousands of gifts; an unbounded map
    # here is a memory leak.
    CREDITED_MAX = 512
    CREDITED_TTL_S = 300.0

    @staticmethod
    def _repeat_count(event: TikTokEvent) -> int:
        return int(event.data.get("repeat_count", 1) or 1)

    @staticmethod
    def _group_id(event: TikTokEvent) -> Optional[str]:
        # v3 ``WebcastGiftMessage.groupId`` is unique per streak. The ingest
        # lane forwards it as ``data.group_id``; until it does, this is None and
        # the fallback below applies.
        group = event.data.get("group_id")
        return str(group) if group else None

    def _combo_key(self, event: TikTokEvent) -> str:
        # The stream belongs in the key: the same viewer sending the same gift
        # into two rooms inside one window is two streaks, and merging them
        # credits the wrong stream and drops the other's buffer.
        user = event.user_id or event.username
        gift = event.data.get("gift_id", 0)
        stream = event.stream_id or "default"
        group = self._group_id(event)
        if group is not None:
            # Exact streak identity: two streaks of the same gift by the same
            # viewer never share a record, so no count heuristic is needed.
            return f"g:{stream}:{user}:{gift}:{group}"
        # No group id (the simulator, older daemons): key on viewer + gift and
        # tell consecutive streaks apart by their counts.
        return f"s:{stream}:{user}:{gift}"

    @staticmethod
    def _with_repeat(event: TikTokEvent, repeat_count: int) -> TikTokEvent:
        adjusted = event.model_copy(deep=True)
        adjusted.data["repeat_count"] = repeat_count
        return adjusted

    def _pay_streak(
        self, event: TikTokEvent, credited: int, authoritative: bool
    ) -> tuple[Optional[TikTokEvent], int]:
        """What ``event`` still owes for its streak, and the streak's new total.

        Returns ``(event to dispatch or None, gifts credited so far)``.

        With a ``group_id`` the key names one streak exactly, so a count that is
        not above ``credited`` is a duplicate frame of a gift already paid and
        owes nothing.

        Without one the count is the only signal: above ``credited`` means the
        same streak advanced and the difference is new credit; at or below it
        cannot continue that streak (its own later frames are higher), so it is
        a new streak that reused the key and is credited in full rather than
        dropped. That trade is deliberate: an over-credit is visible in the
        economy, a dropped gift is invisible to the streamer.
        """
        total = self._repeat_count(event)
        if total > credited:
            return self._with_repeat(event, total - credited), total
        if authoritative:
            return None, credited
        return event, total

    def register_callback(self, cb: Callable[[TikTokEvent], Any]) -> None:
        self.callbacks.append(cb)

    async def register_ws(self, ws: Any, scope: Optional[Scope] = None) -> None:
        """Register a socket, optionally with a tenancy scope.

        ``scope=None`` means ALL, which is exactly today's behaviour: every
        event reached every socket. Passing a ``Scope.STREAM(id)`` is what makes
        ``_dispatch_event`` skip this socket for other streams.
        """
        self.ws_clients.add(ws)
        self.ws_scopes[ws] = scope if scope is not None else ALL
        logger.info(f"WebSocket client connected. Total clients: {len(self.ws_clients)}")

    async def unregister_ws(self, ws: Any) -> None:
        self.ws_clients.discard(ws)
        self.ws_scopes.pop(ws, None)
        logger.info(f"WebSocket client disconnected. Total clients: {len(self.ws_clients)}")

    def scope_of(self, ws: Any) -> Scope:
        """The scope a socket is registered under (ALL for unknown sockets)."""
        return self.ws_scopes.get(ws, ALL)

    def subscribe(self) -> asyncio.Queue:
        q = asyncio.Queue()
        self.subscribers.add(q)
        return q

    def unsubscribe(self, q: asyncio.Queue) -> None:
        self.subscribers.discard(q)

    async def publish(self, event: TikTokEvent) -> None:
        if event.event_type == "gift":
            await self._publish_gift(event)
            return
        await self._dispatch_event(event)

    async def _publish_gift(self, event: TikTokEvent) -> None:
        # Every gift frame carries repeat_count as its streak's running total,
        # so the whole gift path is debounced -- never gated on gift_type. Live
        # v3 gifts have no giftDetails and so arrive as gift_type 1, and a gate
        # on 2 meant no live streak was ever buffered: each frame escaped with
        # its raw running total and a 3-gift streak credited 6.
        if not event.data.get("repeat_end", True):
            await self._buffer_gift_combo(event)
            return
        # Terminal frame: it supersedes whatever was buffered for the streak, so
        # the streak credits once (on this frame), not again on the timer.
        combo_key = self._combo_key(event)
        authoritative = self._group_id(event) is not None
        now = time.time()
        async with self._lock:
            self._prune_credited(now)
            handle = self._combo_timers.pop(combo_key, None)
            if handle:
                handle.cancel()
            self._pending_combos.pop(combo_key, None)
            entry = self._credited.get(combo_key)
            payload, credited = self._pay_streak(
                event, entry["count"] if entry else 0, authoritative
            )
            if authoritative:
                # Keep the record, marked closed: a duplicated terminal frame
                # must find count == credited and pay nothing, and only the age
                # and cap pruning below may forget it.
                self._credited[combo_key] = {
                    "count": credited,
                    "seen": now,
                    "closed": True,
                }
            else:
                # Without a group id a low count may be a new streak, so the
                # record must not outlive the streak it belongs to.
                self._credited.pop(combo_key, None)
        if payload is not None:
            await self._dispatch_event(payload)

    async def _buffer_gift_combo(self, event: TikTokEvent, combo_key: Optional[str] = None) -> None:
        flush_payload = None
        async with self._lock:
            combo_key = combo_key or self._combo_key(event)
            now = time.time()
            self._prune_credited(now)
            total = self._repeat_count(event)

            buffered = self._pending_combos.get(combo_key)
            if buffered is not None and total <= self._repeat_count(buffered):
                # A streak's count only goes up, so this frame belongs to a new
                # streak that landed inside the same window. Flush the old one
                # now: merging would overwrite its count downward and the
                # second streak's gifts would never be counted.
                flush_payload = self._flush_locked(combo_key)
                buffered = None

            # Only a key without a group id needs the count heuristic: there a
            # count at or below what the key already credited cannot continue
            # that streak, so it is a new streak reusing the key and the stale
            # record must not shrink it.
            if self._group_id(event) is None:
                entry = self._credited.get(combo_key)
                if entry and total <= entry["count"]:
                    self._credited.pop(combo_key, None)

            if combo_key in self._combo_timers:
                self._combo_timers[combo_key].cancel()

            if buffered is not None:
                buffered.data["combo_count"] = event.data.get("combo_count", buffered.data.get("combo_count", 1) + 1)
                buffered.data["repeat_count"] = event.data.get("repeat_count", buffered.data.get("repeat_count", 1) + 1)
                buffered.timestamp = time.time()
            else:
                self._pending_combos[combo_key] = event

            # Set debounce timer to flush
            loop = asyncio.get_running_loop()
            handle = loop.call_later(
                self.debounce_ms / 1000.0,
                lambda k=combo_key: asyncio.create_task(self._flush_combo(k))
            )
            self._combo_timers[combo_key] = handle
        # The old streak's dispatch happens after the new frame is buffered and
        # the lock is released, so a callback can publish without blocking.
        if flush_payload is not None:
            await self._dispatch_event(flush_payload)

    def _prune_credited(self, now: float) -> None:
        """Keep the duplicate-detection records bounded. Caller holds the lock."""
        stale = [
            key
            for key, entry in self._credited.items()
            if entry["closed"] and now - entry["seen"] > self.CREDITED_TTL_S
        ]
        for key in stale:
            self._credited.pop(key, None)
        overflow = len(self._credited) - self.CREDITED_MAX
        if overflow > 0:
            # Never evict an open (mid-streak) record: its flush would then pay
            # the whole streak again. Closed records are safe to forget, so drop
            # the oldest of those; if there are too few, staying over the cap
            # until one closes is the lesser evil.
            closed = [
                (key, entry)
                for key, entry in self._credited.items()
                if entry["closed"]
            ]
            for key, _ in sorted(closed, key=lambda kv: kv[1]["seen"])[:overflow]:
                self._credited.pop(key, None)

    async def _flush_combo(self, combo_key: str) -> None:
        async with self._lock:
            payload = self._flush_locked(combo_key)
        # Dispatch only after releasing the lock: callbacks and sockets await,
        # and a callback that publishes a gift would deadlock on the
        # non-reentrant lock (_publish_gift has always had this shape).
        if payload is not None:
            await self._dispatch_event(payload)

    def _flush_locked(self, combo_key: str) -> Optional[TikTokEvent]:
        """Pay a pending buffer and return what to dispatch. Caller holds the lock."""
        event = self._pending_combos.pop(combo_key, None)
        self._combo_timers.pop(combo_key, None)
        if event is None:
            return None
        event.data["repeat_end"] = True
        authoritative = self._group_id(event) is not None
        entry = self._credited.get(combo_key)
        # A flush is a dispatch like any other: it pays only what this streak has
        # not paid yet, and records the running total for the frames to come.
        payload, credited = self._pay_streak(
            event, entry["count"] if entry else 0, authoritative
        )
        if payload is None:
            return None  # a duplicated frame of a gift this streak already paid
        self._credited[combo_key] = {"count": credited, "seen": time.time(), "closed": False}
        return payload

    async def _dispatch_event(self, event: TikTokEvent) -> None:
        # Push to internal queue subscribers
        for sub in list(self.subscribers):
            try:
                sub.put_nowait(event)
            except Exception as e:
                logger.error(f"Error publishing to internal queue: {e}")

        # Execute registered synchronous or asynchronous callbacks
        for cb in self.callbacks:
            try:
                if asyncio.iscoroutinefunction(cb):
                    await cb(event)
                else:
                    cb(event)
            except Exception as e:
                logger.error(f"Error executing callback {cb}: {e}")

        # Broadcast to connected WebSocket clients, but only those whose scope
        # may see this stream. This is the tenant boundary at the bus: a socket
        # registered for stream A never receives stream B's raw frame, so the
        # client-side filter is no longer the only thing holding the line.
        if self.ws_clients:
            event_payload = json.dumps(event.model_dump())
            await self._send_to(
                event_payload, lambda ws: self.scope_of(ws).allows(event.stream_id)
            )

    async def broadcast(self, data: Any) -> None:
        """
        Broadcasts arbitrary JSON-serializable payloads or TikTokEvent to connected WebSocket clients.

        This carries control frames (overlay visibility, settings changes) that
        are not tenant data, so it reaches every registered socket except one
        explicitly registered as NONE (which only the enforcement switch can
        create). Stream data added later must use :meth:`broadcast_scoped`.
        """
        if isinstance(data, TikTokEvent):
            payload_str = json.dumps(data.model_dump())
        elif isinstance(data, dict):
            payload_str = json.dumps(data)
        else:
            payload_str = json.dumps(str(data))

        await self._send_to(payload_str, lambda ws: not self.scope_of(ws).is_none())

    async def broadcast_scoped(
        self, data: Any, stream_id: Optional[str]
    ) -> None:
        """Send ``data`` only to ALL sockets and to the socket(s) for ``stream_id``."""
        if isinstance(data, TikTokEvent):
            payload_str = json.dumps(data.model_dump())
        elif isinstance(data, dict):
            payload_str = json.dumps(data)
        else:
            payload_str = json.dumps(str(data))

        await self._send_to(payload_str, lambda ws: self.scope_of(ws).allows(stream_id))

    async def _send_to(self, payload_str: str, predicate) -> None:
        """Send a pre-serialised frame to sockets whose scope passes ``predicate``.

        Dead sockets are collected and discarded once, so one failing client
        cannot stop delivery to the rest.
        """
        dead_ws = set()
        for ws in list(self.ws_clients):
            if not predicate(ws):
                continue
            try:
                await ws.send_text(payload_str)
            except Exception:
                dead_ws.add(ws)
        for ws in dead_ws:
            self.ws_clients.discard(ws)
            self.ws_scopes.pop(ws, None)

# Global event bus instance
event_bus = EventBus()
