"""Phase 8: points and gamification are keyed per stream.

These tests treat the migration as the irreversible step it is: every one of
them runs on a throwaway file in ``tmp_path`` (or the suite's temp DB), never on
``data/tikbox.db``.

Covered here:
  * a legacy (global) database migrates with every row on 'default' and totals
    that are numerically identical to the pre-migration sums,
  * a second run is a no-op,
  * a failure inside the rebuild transaction leaves the original tables intact,
  * balances and leaderboards are isolated per stream while the unscoped board
    is the all-stream SUM,
  * an unscoped gift credits exactly the points it always did,
  * the simulator's ``ON CONFLICT(stream_id, user_id)`` upsert works.
"""

import sqlite3

import pytest

from backend.app.db import (
    get_connection,
    init_db,
    migrate_points_per_stream,
)
from backend.app.gamification import PointsManager, LeaderboardEngine

LEGACY_SCHEMA = """
CREATE TABLE user_points (
    user_id TEXT PRIMARY KEY,
    username TEXT NOT NULL,
    display_name TEXT,
    points INTEGER DEFAULT 0,
    total_diamonds_gifted INTEGER DEFAULT 0,
    last_seen REAL NOT NULL
);
CREATE TABLE gamification (
    user_id TEXT PRIMARY KEY,
    streak_count INTEGER DEFAULT 0,
    highest_combo INTEGER DEFAULT 0,
    badges TEXT DEFAULT '[]',
    level INTEGER DEFAULT 1,
    xp INTEGER DEFAULT 0
);
CREATE TABLE schema_meta (key TEXT PRIMARY KEY, value TEXT);
INSERT INTO schema_meta VALUES ('schema_version', '4');
"""

LEGACY_ROWS = (
    ("alice", "Alice", 500, 10, 1000.0),
    ("bob", "Bob", 250, 5, 2000.0),
    ("carol", "Carol", 900, 40, 3000.0),
    ("dave", "Dave", 75, 1, 4000.0),
    ("erin", "Erin", 1234, 77, 5000.0),
)


def _legacy_db(path):
    conn = sqlite3.connect(path)
    conn.executescript(LEGACY_SCHEMA)
    conn.executemany(
        "INSERT INTO user_points VALUES (?, ?, ?, ?, ?, ?)",
        [(uid, name, name, pts, dia, seen) for uid, name, pts, dia, seen in LEGACY_ROWS],
    )
    conn.execute(
        "INSERT INTO gamification VALUES ('alice', 4, 2, '[\"fan\"]', 7, 3600)"
    )
    conn.commit()
    conn.close()
    return path


def _columns(conn, table):
    return [row[1] for row in conn.execute(f"PRAGMA table_info({table})")]


def test_migration_attributes_every_row_to_default(tmp_path):
    path = _legacy_db(tmp_path / "legacy.db")

    init_db(str(path))

    conn = get_connection(str(path))
    try:
        assert _columns(conn, "user_points")[0] == "stream_id"
        assert _columns(conn, "gamification")[0] == "stream_id"

        rows = conn.execute(
            "SELECT stream_id, user_id, points, total_diamonds_gifted, last_seen "
            "FROM user_points ORDER BY user_id"
        ).fetchall()
        assert {row["stream_id"] for row in rows} == {"default"}
        assert [
            (row["user_id"], row["points"], row["total_diamonds_gifted"], row["last_seen"])
            for row in rows
        ] == [
            (uid, pts, dia, seen)
            for uid, _name, pts, dia, seen in sorted(LEGACY_ROWS, key=lambda r: r[0])
        ]

        gam = conn.execute("SELECT * FROM gamification").fetchone()
        assert (gam["stream_id"], gam["user_id"], gam["xp"], gam["streak_count"]) == (
            "default",
            "alice",
            3600,
            4,
        )

        assert conn.execute(
            "SELECT value FROM schema_meta WHERE key = 'points_per_stream'"
        ).fetchone()[0] == "1"
        assert conn.execute(
            "SELECT value FROM schema_meta WHERE key = 'schema_version'"
        ).fetchone()[0] == "6"
    finally:
        conn.close()


def test_migration_totals_match_the_pre_migration_sums(tmp_path):
    """The all-stream aggregation must equal the old global totals exactly."""
    path = _legacy_db(tmp_path / "legacy.db")
    legacy = sqlite3.connect(path)
    before_points = {
        uid: pts
        for uid, pts in legacy.execute("SELECT user_id, points FROM user_points")
    }
    before_diamonds = {
        uid: dia
        for uid, dia in legacy.execute("SELECT user_id, total_diamonds_gifted FROM user_points")
    }
    before_total = legacy.execute("SELECT SUM(points) FROM user_points").fetchone()[0]
    legacy.close()

    init_db(str(path))

    board = LeaderboardEngine(db_path=str(path)).get_leaderboard(
        timeframe="all_time", metric="points", limit=50
    )
    after_points = {row["user_id"]: row["points"] for row in board}
    after_diamonds = {row["user_id"]: row["total_diamonds_gifted"] for row in board}

    assert after_points == before_points
    assert after_diamonds == before_diamonds
    assert sum(after_points.values()) == before_total == 2959
    # Ordering is unchanged: highest balance first.
    assert [row["user_id"] for row in board] == ["erin", "carol", "alice", "bob", "dave"]


def test_second_run_is_a_noop(tmp_path):
    path = _legacy_db(tmp_path / "legacy.db")
    init_db(str(path))

    conn = get_connection(str(path))
    try:
        before = conn.execute("SELECT * FROM user_points ORDER BY user_id").fetchall()
        assert migrate_points_per_stream(conn, str(path)) is False
        after = conn.execute("SELECT * FROM user_points ORDER BY user_id").fetchall()
        assert [dict(r) for r in before] == [dict(r) for r in after]
    finally:
        conn.close()


def test_failure_mid_migration_leaves_original_intact(tmp_path):
    path = _legacy_db(tmp_path / "legacy.db")
    conn = sqlite3.connect(path)
    conn.row_factory = sqlite3.Row
    try:
        with pytest.raises(RuntimeError, match="injected migration failure"):
            migrate_points_per_stream(conn, str(path), _fail_after="user_points")

        # Old shape and rows survive; nothing was renamed or half-copied.
        assert "stream_id" not in _columns(conn, "user_points")
        assert "stream_id" not in _columns(conn, "gamification")
        rows = conn.execute(
            "SELECT user_id, points FROM user_points ORDER BY user_id"
        ).fetchall()
        assert [(r["user_id"], r["points"]) for r in rows] == [
            (uid, pts) for uid, _n, pts, _d, _s in sorted(LEGACY_ROWS, key=lambda r: r[0])
        ]
        assert conn.execute(
            "SELECT value FROM schema_meta WHERE key = 'points_per_stream'"
        ).fetchone() is None
        assert conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name='user_points_v5'"
        ).fetchone() is None

        # And a clean retry still works.
        assert migrate_points_per_stream(conn, str(path)) is True
        assert "stream_id" in _columns(conn, "user_points")
    finally:
        conn.close()


def test_balances_are_isolated_per_stream(tmp_path):
    path = str(tmp_path / "streams.db")
    init_db(path)
    pm = PointsManager(db_path=path)
    lb = LeaderboardEngine(db_path=path)

    pm.record_activity("x", "Xena", activity_type="gift", diamonds=50, stream_id="default")
    pm.record_activity("x", "Xena", activity_type="gift", diamonds=30, stream_id="alpha")

    default_board = lb.get_leaderboard(stream_id="default")
    alpha_board = lb.get_leaderboard(stream_id="alpha")
    all_board = lb.get_leaderboard(stream_id=None)

    assert [(r["user_id"], r["points"]) for r in default_board] == [("x", 500)]
    assert [(r["user_id"], r["points"]) for r in alpha_board] == [("x", 300)]
    assert [(r["user_id"], r["points"]) for r in all_board] == [("x", 800)]


def test_redemption_only_spends_the_named_stream(tmp_path):
    path = str(tmp_path / "streams.db")
    init_db(path)
    pm = PointsManager(db_path=path)
    pm.record_activity("y", "Yuri", activity_type="gift", diamonds=10, stream_id="alpha")

    ok, bal, _msg = pm.redeem_reward("y", cost=60, reward_id="thing", stream_id="default")
    assert (ok, bal) == (False, 0)
    ok, bal, _msg = pm.redeem_reward("y", cost=60, reward_id="thing", stream_id="alpha")
    assert (ok, bal) == (True, 40)


def test_unscoped_gift_credits_exactly_as_before(tmp_path):
    """No stream argument: same rows, same numbers, on 'default'."""
    path = str(tmp_path / "unscoped.db")
    init_db(path)
    pm = PointsManager(db_path=path)

    chat = pm.record_activity("u123", "cool_viewer", activity_type="chat")
    gift = pm.record_activity("u123", "cool_viewer", activity_type="gift", diamonds=10)
    ok, bal, _msg = pm.redeem_reward("u123", cost=50, reward_id="vip_badge")

    assert (chat.points, gift.points, gift.total_diamonds_gifted) == (5, 105, 10)
    assert (ok, bal) == (True, 55)

    conn = get_connection(path)
    try:
        rows = conn.execute("SELECT stream_id, points FROM user_points").fetchall()
        assert [(r["stream_id"], r["points"]) for r in rows] == [("default", 55)]
        xp = conn.execute("SELECT xp FROM gamification").fetchone()["xp"]
        assert xp == 105
    finally:
        conn.close()


def test_actions_engine_unscoped_event_lands_on_default(tmp_path, monkeypatch):
    import backend.app.actions_engine as ae

    path = str(tmp_path / "engine.db")
    init_db(path)
    pm = PointsManager(db_path=path)
    monkeypatch.setattr(ae, "points_manager", pm)

    engine = ae.ActionsEngine(db_path=path)
    engine.process_tiktok_event  # the attribute exists; run it below
    import asyncio

    asyncio.run(
        engine.process_tiktok_event(
            "gift",
            {"user_id": "g1", "username": "gifter", "diamond_count": 7, "repeat_count": 2},
        )
    )

    board = LeaderboardEngine(db_path=path).get_leaderboard(stream_id="default")
    assert [(r["user_id"], r["points"]) for r in board] == [("g1", 140)]
    assert LeaderboardEngine(db_path=path).get_leaderboard(stream_id="alpha") == []


def test_leaderboard_route_is_public_and_filters_by_stream(tmp_path, monkeypatch):
    from fastapi.testclient import TestClient

    from backend.app.main import app
    from backend.app.routers import points as points_router

    path = str(tmp_path / "route.db")
    init_db(path)
    pm = PointsManager(db_path=path)
    pm.record_activity("z", "Zed", activity_type="gift", diamonds=50, stream_id="default")
    pm.record_activity("z", "Zed", activity_type="gift", diamonds=30, stream_id="alpha")
    monkeypatch.setattr(points_router, "get_connection", lambda: get_connection(path))
    monkeypatch.setattr(points_router, "leaderboard_engine", LeaderboardEngine(db_path=path))

    with TestClient(app) as client:
        # No Authorization header: the board is deliberately public.
        all_board = client.get("/api/points/leaderboard")
        alpha = client.get("/api/points/leaderboard", params={"stream": "alpha"})

    assert all_board.status_code == 200
    assert [(row["user_id"], row["points"]) for row in all_board.json()] == [("z", 800)]
    assert alpha.status_code == 200
    assert [(row["user_id"], row["points"]) for row in alpha.json()] == [("z", 300)]


def test_simulator_upsert_matches_composite_key(tmp_path):
    """routers/simulator.py upserts with ON CONFLICT(stream_id, user_id)."""
    path = str(tmp_path / "sim.db")
    init_db(path)
    sql = """
        INSERT INTO user_points (stream_id, user_id, username, display_name, points, total_diamonds_gifted, last_seen)
        VALUES (?, ?, ?, ?, 0, 0, ?)
        ON CONFLICT(stream_id, user_id) DO UPDATE SET
            username=excluded.username,
            display_name=excluded.display_name,
            last_seen=excluded.last_seen
    """
    conn = get_connection(path)
    try:
        conn.execute(sql, ("alpha", "sim_u", "sim_user", "Sim User", 1.0))
        conn.execute(sql, ("alpha", "sim_u", "sim_user2", "Sim User 2", 2.0))
        conn.commit()
        rows = conn.execute("SELECT stream_id, user_id, username FROM user_points").fetchall()
        assert [(r["stream_id"], r["user_id"], r["username"]) for r in rows] == [
            ("alpha", "sim_u", "sim_user2")
        ]
    finally:
        conn.close()
