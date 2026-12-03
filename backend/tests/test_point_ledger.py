"""Weekly and stream leaderboards must be earned-in-window, not lifetime.

``weekly`` used to filter ``user_points`` by ``last_seen`` while summing the
whole balance, so one chat today reported a viewer's lifetime total as their
weekly score. These tests pin the ledger: every points change writes a
``point_events`` row and the two windowed boards sum deltas inside the window.
"""

import sqlite3
import time

import pytest

from backend.app.db import get_connection, init_db
from backend.app.gamification import LeaderboardEngine, PointsManager


@pytest.fixture
def db_path(tmp_path):
    path = str(tmp_path / "ledger.db")
    init_db(path)
    return path


def _age_ledger(db_path, user_id, seconds):
    with sqlite3.connect(db_path) as conn:
        conn.execute(
            "UPDATE point_events SET created_at = ? WHERE user_id = ?",
            (time.time() - seconds, user_id),
        )
        conn.commit()


def _board(db_path, timeframe, stream_id=None, engine=None):
    rows = (engine or LeaderboardEngine(db_path=db_path)).get_leaderboard(
        timeframe=timeframe, metric="points", limit=10, stream_id=stream_id
    )
    return {row["user_id"]: row["points"] for row in rows}


def test_weekly_excludes_points_earned_before_the_window(db_path):
    pm = PointsManager(db_path=db_path)
    pm.record_activity("alice", "alice", activity_type="gift", diamonds=50)
    _age_ledger(db_path, "alice", 8 * 86400)
    pm.record_activity("bob", "bob", activity_type="chat")

    weekly = _board(db_path, "weekly")
    assert weekly == {"bob": 5}
    # Lifetime still reports the full balance for alice.
    assert _board(db_path, "all_time")["alice"] == 500


def test_stream_window_reset_excludes_earlier_earnings(db_path):
    pm = PointsManager(db_path=db_path)
    lb = LeaderboardEngine(db_path=db_path)

    pm.record_activity("alice", "alice", activity_type="gift", diamonds=50, stream_id="alpha")
    _age_ledger(db_path, "alice", 10)
    lb.reset_stream_window("alpha")
    pm.record_activity("alice", "alice", activity_type="chat", stream_id="alpha")

    assert _board(db_path, "stream", stream_id="alpha", engine=lb) == {"alice": 5}
    assert _board(db_path, "all_time", stream_id="alpha") == {"alice": 505}


def test_ledger_records_credits_and_redemptions(db_path):
    pm = PointsManager(db_path=db_path)
    pm.record_activity("alice", "alice", activity_type="chat")
    pm.record_activity("alice", "alice", activity_type="bonus", points=500)
    ok, balance, _ = pm.redeem_reward("alice", cost=105, reward_id="test")
    assert ok is True
    assert balance == 400

    with get_connection(db_path) as conn:
        rows = conn.execute(
            "SELECT delta FROM point_events WHERE user_id = 'alice' ORDER BY id"
        ).fetchall()
    assert [row["delta"] for row in rows] == [5, 500, -105]
    assert sum(row["delta"] for row in rows) == balance


def test_migration_is_idempotent_and_keeps_existing_rows(tmp_path):
    path = str(tmp_path / "migrate.db")
    init_db(path)

    with sqlite3.connect(path) as conn:
        assert conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'point_events'"
        ).fetchone()
        conn.execute(
            "INSERT INTO user_points (stream_id, user_id, username, display_name, "
            "points, total_diamonds_gifted, last_seen, source) "
            "VALUES ('default', 'old', 'old', 'old', 250, 3, ?, 'real')",
            (time.time(),),
        )
        conn.commit()

    def snapshot():
        with sqlite3.connect(path) as conn:
            tables = conn.execute(
                "SELECT name, sql FROM sqlite_master WHERE type = 'table' ORDER BY name"
            ).fetchall()
            rows = conn.execute(
                "SELECT stream_id, user_id, points, total_diamonds_gifted FROM user_points"
            ).fetchall()
            version = conn.execute(
                "SELECT value FROM schema_meta WHERE key = 'schema_version'"
            ).fetchone()[0]
            return tables, rows, version

    first = snapshot()
    init_db(path)
    second = snapshot()

    assert second == first
    assert second[2] == "7"
    assert ("default", "old", 250, 3) in second[1]
