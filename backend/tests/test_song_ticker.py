"""Unit tests for the JockeyBox song ticker poller."""

import asyncio
import sqlite3
import pytest

from backend.app.db import init_db
from backend.app.event_bus import event_bus
from backend.app.livebox.jockeybox_client import JockeyBoxUnavailable
from backend.app.livebox.song_ticker import SongTickerPoller, _any_deck_playing


class _FakeJockeyBoxClient:
    def __init__(self, state_sequence=None, error=None):
        self._seq = list(state_sequence or [])
        self._error = error
        self.closed = False

    async def get_state(self):
        if self._error:
            raise self._error
        if self._seq:
            return self._seq.pop(0)
        return {"anyDeckPlaying": True}

    async def close(self):
        self.closed = True


@pytest.fixture
def tmp_db(tmp_path):
    db_file = tmp_path / "ticker.db"
    init_db(str(db_file))
    with sqlite3.connect(str(db_file)) as conn:
        conn.execute(
            "INSERT INTO song_requests (id, user_id, username, query, title, status, created_at, played_at) "
            "VALUES ('s1', 'u1', 'viewer_dan', 'never gonna give you up', 'Never Gonna Give You Up - Rick Astley', 'playing', 100.0, 105.0)"
        )
    return db_file


@pytest.mark.asyncio
async def test_poller_broadcasts_on_first_active_song(tmp_db):
    frames = []

    async def rec(p):
        frames.append(p)

    orig = event_bus.broadcast
    event_bus.broadcast = rec
    try:
        def connect():
            conn = sqlite3.connect(str(tmp_db))
            conn.row_factory = sqlite3.Row
            return conn

        poller = SongTickerPoller(
            client_factory=lambda: _FakeJockeyBoxClient(state_sequence=[{"anyDeckPlaying": True}]),
            connection_factory=connect,
            poll_interval=1.0,
        )

        delay = await poller._poll_once()
        assert delay == 1.0
        assert len(frames) == 1
        assert frames[0]["type"] == "song_update"
        assert frames[0]["title"] == "Never Gonna Give You Up - Rick Astley"
        assert frames[0]["requested_by"] == "viewer_dan"

        # Identical poll: no duplicate broadcast
        await poller._poll_once()
        assert len(frames) == 1, "Frame must not repeat when song hasn't changed"
    finally:
        event_bus.broadcast = orig


@pytest.mark.asyncio
async def test_poller_handles_jockeybox_unavailable_gracefully(tmp_db):
    frames = []

    async def rec(p):
        frames.append(p)

    behaviours = [
        {"anyDeckPlaying": True},
        JockeyBoxUnavailable("connection refused"),
        JockeyBoxUnavailable("connection refused"),
    ]

    def factory():
        item = behaviours.pop(0)
        if isinstance(item, Exception):
            return _FakeJockeyBoxClient(error=item)
        return _FakeJockeyBoxClient(state_sequence=[item])

    def connect():
        conn = sqlite3.connect(str(tmp_db))
        conn.row_factory = sqlite3.Row
        return conn

    orig = event_bus.broadcast
    event_bus.broadcast = rec
    try:
        poller = SongTickerPoller(
            client_factory=factory,
            connection_factory=connect,
            idle_interval=15.0,
        )

        # One playing song goes out.
        assert await poller._poll_once() == 5.0
        assert len(frames) == 1
        assert frames[0]["title"] == "Never Gonna Give You Up - Rick Astley"

        # JockeyBox closes: one clear frame, and it backs off.
        assert await poller._poll_once() == 15.0
        assert len(frames) == 2
        assert frames[1]["title"] is None and frames[1]["requested_by"] is None

        # Still down: the clear frame is not repeated.
        assert await poller._poll_once() == 15.0
        assert len(frames) == 2
    finally:
        event_bus.broadcast = orig
