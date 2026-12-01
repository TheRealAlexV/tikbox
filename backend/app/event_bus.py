import asyncio
import json
import logging
import time
from typing import Dict, Any, List, Set, Optional, Callable
import websockets
from .models import TikTokEvent
from .config import COMBO_DEBOUNCE_MS

logger = logging.getLogger("tikbox.event_bus")

class EventBus:
    def __init__(self, debounce_ms: int = COMBO_DEBOUNCE_MS):
        self.debounce_ms = debounce_ms
        self.subscribers: Set[asyncio.Queue] = set()
        self.ws_clients: Set[Any] = set()
        self.callbacks: List[Callable[[TikTokEvent], Any]] = []
        
        # Debounce tracking for gift combos: key = f"{stream_id}:{user_id}:{gift_id}"
        self._pending_combos: Dict[str, Dict[str, Any]] = {}
        self._combo_timers: Dict[str, asyncio.TimerHandle] = {}
        # repeat_count already credited for the streak under a combo key. A
        # streak that pauses longer than the debounce flushes part of it, and
        # repeat_count is the streak's running total, so any later frame for the
        # same streak may only dispatch what that record has not already paid.
        self._credited_repeats: Dict[str, int] = {}
        self._lock = asyncio.Lock()

    def _combo_key(self, event: TikTokEvent) -> str:
        # The stream belongs in the key: the same viewer sending the same gift
        # into two rooms inside one window is two combos, and merging them
        # credits the wrong stream and drops the other's buffer.
        user = event.user_id or event.username
        return f"{event.stream_id or 'default'}:{user}:{event.data.get('gift_id', 0)}"

    @staticmethod
    def _credited_remainder(event: TikTokEvent, credited: int) -> TikTokEvent:
        """The part of ``event`` that is not already paid for.

        ``repeat_count`` is the streak's own running total, so a frame that
        continues a streak already credited up to ``credited`` gifts carries
        only ``repeat_count - credited`` new gifts. A count at or below
        ``credited`` cannot continue that streak -- its own later frames are
        always higher -- so it is a new streak that reused the key, and it is
        credited in full rather than dropped.
        """
        total = int(event.data.get("repeat_count", 1) or 1)
        if not credited or total <= credited:
            return event
        adjusted = event.model_copy(deep=True)
        adjusted.data["repeat_count"] = total - credited
        return adjusted

    def register_callback(self, cb: Callable[[TikTokEvent], Any]) -> None:
        self.callbacks.append(cb)

    async def register_ws(self, ws: Any) -> None:
        self.ws_clients.add(ws)
        logger.info(f"WebSocket client connected. Total clients: {len(self.ws_clients)}")

    async def unregister_ws(self, ws: Any) -> None:
        self.ws_clients.discard(ws)
        logger.info(f"WebSocket client disconnected. Total clients: {len(self.ws_clients)}")

    def subscribe(self) -> asyncio.Queue:
        q = asyncio.Queue()
        self.subscribers.add(q)
        return q

    def unsubscribe(self, q: asyncio.Queue) -> None:
        self.subscribers.discard(q)

    async def publish(self, event: TikTokEvent) -> None:
        # Check if event is a streak gift combo that should be debounced
        if event.event_type == "gift" and event.data.get("gift_type") == 2:
            combo_key = self._combo_key(event)
            if not event.data.get("repeat_end", True):
                await self._buffer_gift_combo(event, combo_key)
                return
            # Final frame of a combo: drop whatever was buffered for this streak
            # so the combo credits once (on this frame), not again when the
            # debounce timer would have flushed it.
            async with self._lock:
                handle = self._combo_timers.pop(combo_key, None)
                if handle:
                    handle.cancel()
                self._pending_combos.pop(combo_key, None)
                credited = self._credited_repeats.pop(combo_key, 0)
            event = self._credited_remainder(event, credited)
        await self._dispatch_event(event)

    async def _buffer_gift_combo(self, event: TikTokEvent, combo_key: Optional[str] = None) -> None:
        async with self._lock:
            combo_key = combo_key or self._combo_key(event)
            # repeat_count is the streak's running total, so a count at or below
            # what the key already credited cannot continue that streak: a new
            # combo reused the key. Drop the stale record so it cannot swallow
            # (or shrink) this combo's credit.
            credited = self._credited_repeats.get(combo_key, 0)
            if credited and int(event.data.get("repeat_count", 1) or 1) <= credited:
                self._credited_repeats.pop(combo_key, None)

            # Cancel existing timer if any
            if combo_key in self._combo_timers:
                self._combo_timers[combo_key].cancel()

            # Merge combo info
            if combo_key in self._pending_combos:
                buffered = self._pending_combos[combo_key]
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

    async def _flush_combo(self, combo_key: str) -> None:
        async with self._lock:
            event = self._pending_combos.pop(combo_key, None)
            self._combo_timers.pop(combo_key, None)
            if event:
                event.data["repeat_end"] = True
                total = int(event.data.get("repeat_count", 1) or 1)
                # A flush is a dispatch like any other: it pays only what this
                # streak has not paid yet, and records the running total.
                event = self._credited_remainder(event, self._credited_repeats.get(combo_key, 0))
                self._credited_repeats[combo_key] = total
                await self._dispatch_event(event)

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

        # Broadcast to all connected WebSocket clients
        if self.ws_clients:
            event_payload = json.dumps(event.model_dump())
            dead_ws = set()
            for ws in self.ws_clients:
                try:
                    await ws.send_text(event_payload)
                except Exception:
                    dead_ws.add(ws)
            for ws in dead_ws:
                self.ws_clients.discard(ws)

    async def broadcast(self, data: Any) -> None:
        """
        Broadcasts arbitrary JSON-serializable payloads or TikTokEvent to connected WebSocket clients.
        """
        if isinstance(data, TikTokEvent):
            payload_str = json.dumps(data.model_dump())
        elif isinstance(data, dict):
            payload_str = json.dumps(data)
        else:
            payload_str = json.dumps(str(data))

        dead_ws = set()
        for ws in self.ws_clients:
            try:
                await ws.send_text(payload_str)
            except Exception:
                dead_ws.add(ws)
        for ws in dead_ws:
            self.ws_clients.discard(ws)

# Global event bus instance
event_bus = EventBus()
