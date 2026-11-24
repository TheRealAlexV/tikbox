"""Song ticker producer: mirror JockeyBox playback to the ``song_update`` frame.

``frontend/overlays/songticker.html`` registers ``client.on('song_update', ...)``
and reads ``title``, ``artist`` and ``requested_by``, but nothing ever sent that
frame. This module is the missing producer.

JockeyBox's loopback API cannot name the playing track: ``GET /cues`` returns
only ``{deck, trackId, slots:[{slot, positionMs, hasPosition}]}`` and
``GET /state`` (also pushed over ``/ws`` as ``{"type":"state","state":...}``)
carries ``{playing:[padId], master, anyDeckPlaying, transition}``. Neither has a
title or artist. So JockeyBox supplies the liveness bit and this backend's own
queue of record (``song_requests``, ``status='playing'``) supplies the title and
requester the widget renders. Nothing is invented: if JockeyBox is not there, or
no request is marked playing, the ticker reports no song.

Frames are broadcast only when the resolved song changes, so a steady track
costs one frame rather than one per poll.
"""

from __future__ import annotations

import asyncio
import logging
from typing import Any, Callable, Dict, Optional

from .. import db
from ..event_bus import event_bus
from .jockeybox_client import JockeyBoxClient, JockeyBoxError

logger = logging.getLogger("tikbox.livebox.songticker")

#: Seconds between polls while JockeyBox answers. A ticker does not need less.
POLL_INTERVAL: float = 5.0
#: Slower retry while JockeyBox is absent; a closed app is the normal case.
IDLE_INTERVAL: float = 15.0
#: Hard cap on every JockeyBox request, including port probing.
REQUEST_TIMEOUT: float = 2.0


def _any_deck_playing(state: Any) -> bool:
    """Read the liveness bit from ``GET /state`` (camelCase JSON)."""
    if not isinstance(state, dict):
        return False
    return bool(state.get("anyDeckPlaying", state.get("any_deck_playing", False)))


class SongTickerPoller:
    """Owns one background task that keeps the ticker frame in sync."""

    def __init__(
        self,
        client_factory: Callable[[], JockeyBoxClient] = JockeyBoxClient,
        connection_factory: Optional[Callable[[], Any]] = None,
        poll_interval: float = POLL_INTERVAL,
        idle_interval: float = IDLE_INTERVAL,
        request_timeout: float = REQUEST_TIMEOUT,
    ):
        self._client_factory = client_factory
        # Late-bound so a patched db.get_connection is honoured.
        self._connect = connection_factory or (lambda: db.get_connection())
        self._poll_interval = poll_interval
        self._idle_interval = idle_interval
        self._request_timeout = request_timeout
        self._task: Optional[asyncio.Task] = None
        self._stop = asyncio.Event()
        self._last: Optional[tuple] = None
        self._unavailable_logged = False

    # -- lifecycle ----------------------------------------------------------

    def start(self) -> None:
        if self._task is not None and not self._task.done():
            return
        self._stop = asyncio.Event()
        self._task = asyncio.create_task(self._run(), name="song-ticker")

    async def stop(self) -> None:
        """Cancel the loop and wait for it, so it cannot outlive shutdown."""
        self._stop.set()
        task, self._task = self._task, None
        if task is not None:
            task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                pass
            except Exception:  # nothing to surface during teardown
                logger.debug("song ticker exited with an error", exc_info=True)

    async def _run(self) -> None:
        try:
            while not self._stop.is_set():
                delay = await self._poll_once()
                try:
                    await asyncio.wait_for(self._stop.wait(), timeout=delay)
                except asyncio.TimeoutError:
                    pass
        except asyncio.CancelledError:
            raise
        except Exception:
            # Never die silently: one broken poll must not stop the ticker.
            logger.exception("song ticker loop failed")

    # -- one poll -----------------------------------------------------------

    async def _poll_once(self) -> float:
        client = self._client_factory()
        try:
            state = await asyncio.wait_for(
                client.get_state(), timeout=self._request_timeout
            )
        except (asyncio.TimeoutError, JockeyBoxError) as exc:
            await self._publish(None)
            if not self._unavailable_logged:
                logger.info("JockeyBox unavailable, song ticker idle: %s", exc)
                self._unavailable_logged = True
            return self._idle_interval
        finally:
            try:
                await client.close()
            except Exception:
                pass

        self._unavailable_logged = False
        song = await self._current_song() if _any_deck_playing(state) else None
        await self._publish(song)
        return self._poll_interval

    async def _current_song(self) -> Optional[Dict[str, Any]]:
        return await asyncio.to_thread(self._read_playing_row)

    def _read_playing_row(self) -> Optional[Dict[str, Any]]:
        """The queue of record's current song, or None. Never raises."""
        try:
            conn = self._connect()
        except Exception:
            logger.debug("song ticker could not open the database", exc_info=True)
            return None
        try:
            row = conn.execute(
                "SELECT title, query, username FROM song_requests "
                "WHERE status = 'playing' ORDER BY played_at DESC LIMIT 1"
            ).fetchone()
        except Exception:
            logger.debug("song ticker could not read song_requests", exc_info=True)
            return None
        finally:
            try:
                conn.close()
            except Exception:
                pass
        if row is None:
            return None
        title = row["title"] or row["query"]
        return {"title": title, "requested_by": row["username"] or None}

    # -- change detection ---------------------------------------------------

    async def _publish(self, song: Optional[Dict[str, Any]]) -> None:
        signature = None if song is None else (song["title"], song["requested_by"])
        if signature == self._last:
            return  # unchanged: no frame, no overlay noise
        self._last = signature
        await event_bus.broadcast(
            {
                "type": "song_update",
                "event_type": "song_update",
                "title": song["title"] if song else None,
                # JockeyBox exposes no artist for the playing deck; the widget
                # already falls back to "Unknown Artist" for a missing value.
                "artist": None,
                "requested_by": song["requested_by"] if song else None,
            }
        )
