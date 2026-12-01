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
        # repeat_count a debounce flush already credited, per combo key. A combo
        # that pauses longer than the debounce flushes part of the streak and
        # then gets its terminal frame, whose repeat_count is cumulative, so the
        # terminal frame may only dispatch the difference.
        self._flushed_repeats: Dict[str, int] = {}
        self._lock = asyncio.Lock()

    def _combo_key(self, event: TikTokEvent) -> str:
        # The stream belongs in the key: the same viewer sending the same gift
        # into two rooms inside one window is two combos, and merging them
        # credits the wrong stream and drops the other's buffer.
        user = event.user_id or event.username
        return f"{event.stream_id or 'default'}:{user}:{event.data.get('gift_id', 0)}"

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
                flushed = self._flushed_repeats.pop(combo_key, 0)
            if flushed:
                # The flush already credited ``flushed`` repeats and this frame
                # carries the cumulative count, so dispatch only the remainder.
                terminal_repeat = int(event.data.get("repeat_count", 1) or 1)
                remainder = terminal_repeat - flushed
                if remainder <= 0:
                    return
                event = event.model_copy(deep=True)
                event.data["repeat_count"] = remainder
        await self._dispatch_event(event)

    async def _buffer_gift_combo(self, event: TikTokEvent, combo_key: Optional[str] = None) -> None:
        async with self._lock:
            combo_key = combo_key or self._combo_key(event)
            # repeat_count is cumulative inside one combo, so a count that went
            # backwards can only be a new combo reusing the key. Drop the stale
            # flush record instead of letting it swallow this combo's credit.
            flushed = self._flushed_repeats.get(combo_key, 0)
            if flushed and int(event.data.get("repeat_count", 1) or 1) < flushed:
                self._flushed_repeats.pop(combo_key, None)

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
                # Remember what this flush credited so the combo's terminal
                # frame, if one ever arrives, only dispatches the difference.
                self._flushed_repeats[combo_key] = int(
                    event.data.get("repeat_count", 1) or 1
                )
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
