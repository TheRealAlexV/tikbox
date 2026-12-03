"""Points must move by SQL increments, never read-modify-write.

``record_activity`` and ``redeem_reward`` used to SELECT a balance into Python,
compute, and write an absolute value. One uvicorn worker hides the race; a
second worker or a threadpool route loses an update. The harness below makes
another writer land between the SELECT and the write, which is exactly the
interleaving the old code cannot survive.
"""

import sqlite3
import time
from pathlib import Path

import pytest

from backend.app import gamification as gam_module
from backend.app.db import init_db
from backend.app.gamification import PointsManager


@pytest.fixture
def db_path(tmp_path):
    path = str(tmp_path / "atomic.db")
    init_db(path)
    return path


def _seed(db_path, user_id, points, stream="default"):
    with sqlite3.connect(db_path) as conn:
        conn.execute(
            "INSERT INTO user_points (stream_id, user_id, username, display_name, "
            "points, total_diamonds_gifted, last_seen, source) "
            "VALUES (?, ?, ?, ?, ?, 0, ?, 'real')",
            (stream, user_id, user_id, user_id, points, time.time()),
        )
        conn.commit()


def _balance(db_path, user_id, stream="default"):
    with sqlite3.connect(db_path) as conn:
        row = conn.execute(
            "SELECT points FROM user_points WHERE stream_id = ? AND user_id = ?",
            (stream, user_id),
        ).fetchone()
        return row[0] if row else None


class _CursorProxy:
    def __init__(self, cursor, hook):
        self._cursor = cursor
        self._hook = hook
        self._sql = ""

    def execute(self, sql, params=()):
        self._sql = sql
        return self._cursor.execute(sql, params)

    def fetchone(self):
        row = self._cursor.fetchone()
        if "SELECT points, total_diamonds_gifted" in self._sql:
            self._hook()
        return row

    def __getattr__(self, name):
        return getattr(self._cursor, name)


class _ConnProxy:
    def __init__(self, conn, hook):
        self._conn = conn
        self._hook = hook

    def cursor(self):
        return _CursorProxy(self._conn.cursor(), self._hook)

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return self._conn.__exit__(*exc)

    def __getattr__(self, name):
        return getattr(self._conn, name)


def test_record_activity_does_not_lose_a_concurrent_credit(monkeypatch, db_path):
    _seed(db_path, "alice", 0)
    fired = []
    blocked = []

    def credit_100():
        with sqlite3.connect(db_path) as conn:
            conn.execute(
                "UPDATE user_points SET points = points + 100 "
                "WHERE stream_id = 'default' AND user_id = 'alice'"
            )
            conn.commit()

    def other_worker_credits():
        if fired:
            return
        fired.append(True)
        try:
            # Fail fast instead of waiting out the default 5 s busy timeout.
            with sqlite3.connect(db_path, timeout=0.1) as conn:
                conn.execute(
                    "UPDATE user_points SET points = points + 100 "
                    "WHERE stream_id = 'default' AND user_id = 'alice'"
                )
                conn.commit()
        except sqlite3.OperationalError:
            # The function's write transaction holds the lock. A real second
            # worker waits for it and applies its credit afterwards.
            blocked.append(True)

    def connection(_db_path=None):
        conn = sqlite3.connect(db_path)
        conn.row_factory = sqlite3.Row
        return _ConnProxy(conn, other_worker_credits)

    monkeypatch.setattr(gam_module, "get_connection", connection)
    PointsManager(db_path=db_path).record_activity("alice", "alice", activity_type="chat")

    assert blocked, "the credit was not inside a write transaction"
    credit_100()
    assert _balance(db_path, "alice") == 105, "the concurrent +100 was overwritten"


def test_redemption_never_overdraws(db_path):
    pm = PointsManager(db_path=db_path)
    _seed(db_path, "bob", 50)

    ok, balance, message = pm.redeem_reward("bob", cost=80, reward_id="too-much")
    assert ok is False
    assert balance == 50
    assert "Insufficient" in message
    assert _balance(db_path, "bob") == 50

    ok, balance, _ = pm.redeem_reward("bob", cost=50, reward_id="exact")
    assert ok is True
    assert balance == 0
    assert _balance(db_path, "bob") == 0


def test_points_sql_is_relative_and_the_debit_is_guarded():
    source = Path(gam_module.__file__).read_text()
    assert "SET points = ?" not in source, "absolute balance write reintroduced"
    assert (
        "points = points + ?" in source
        or "points = user_points.points + excluded.points" in source
    ), "credit is not an in-place increment"
    assert "points >= ?" in source, "debit has no balance guard"
