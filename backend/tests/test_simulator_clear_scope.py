"""Regression: clearing simulated data must not cross a stream boundary.

``POST /api/simulator/events/clear`` used to delete every simulated event
globally and then delete ``user_points`` rows with ``WHERE user_id = ?`` -- no
stream. After ``user_points`` became keyed ``(stream_id, user_id)`` that is a
cross-stream delete: a user id can be a simulated demo viewer on one stream and
a paying real viewer on another, so clearing the demo on ``alpha`` could erase
their ``beta`` balance.

The route is now scoped. The narrow scope is the default because deleting points
is destructive and a user id is only unique inside a stream:

  * no argument       -> the 'default' stream,
  * ``?stream=alpha`` -> that stream only,
  * ``?all=true``     -> every stream, still one (stream, user) pair at a time.

The event delete and the "does this viewer still have activity" check always
share one scope, so a row cannot be orphaned by a mismatch between them. The
response names the scope and the per-stream numbers.

Every test pins the unscoped default explicitly rather than relying on it.

Each test owns a throwaway database, so ``?all=true`` never sweeps rows another
suite is still using and the counts are exact instead of deltas.
"""

import json
import sqlite3
import time
from contextlib import closing

import pytest
from fastapi.testclient import TestClient

from backend.app.db import init_db
from backend.app.gamification import LeaderboardEngine
from backend.app.main import app
import backend.app.routers.points as points_router
import backend.app.routers.simulator as simulator_router


USER = "clear_scope_user"
OTHER = "clear_scope_other"


@pytest.fixture
def db(tmp_path, monkeypatch):
    """A private database for one test, wired into the clear route."""
    path = str(tmp_path / "clear.db")
    init_db(path)

    def _connect():
        conn = sqlite3.connect(path)
        conn.row_factory = sqlite3.Row
        return conn

    monkeypatch.setattr(simulator_router, "get_connection", _connect)
    return path


@pytest.fixture
def client(db, monkeypatch):
    """The clear route with its broadcast captured, never sent."""

    class _Bus:
        def __init__(self):
            self.sent = []

        async def broadcast(self, frame):
            self.sent.append(frame)

        async def publish(self, frame):  # unused here, kept for shape
            self.sent.append(frame)

    monkeypatch.setattr(simulator_router, "event_bus", _Bus())
    with TestClient(app) as c:
        yield c


def _event(db, event_id, user_id, stream_id, simulated, event_type="chat"):
    with closing(sqlite3.connect(db)) as conn:
        conn.execute(
            "INSERT INTO events "
            "(id, event_type, timestamp, user_id, username, display_name, "
            " raw_payload, processed, is_simulated, stream_id) "
            "VALUES (?, ?, 1.0, ?, ?, ?, ?, 1, ?, ?)",
            (
                event_id,
                event_type,
                user_id,
                user_id,
                user_id,
                json.dumps({"is_simulated": simulated}),
                1 if simulated else 0,
                stream_id,
            ),
        )
        conn.commit()


def _points(db, user_id, stream_id, points=500, source="real"):
    with closing(sqlite3.connect(db)) as conn:
        conn.execute(
            "INSERT INTO user_points "
            "(stream_id, user_id, username, display_name, points, "
            " total_diamonds_gifted, last_seen, source) "
            "VALUES (?, ?, ?, ?, ?, 0, 1.0, ?)",
            (stream_id, user_id, user_id, user_id, points, source),
        )
        conn.commit()


def _ledger(db, user_id, stream_id, deltas):
    with closing(sqlite3.connect(db)) as conn:
        conn.executemany(
            "INSERT INTO point_events (stream_id, user_id, delta, created_at) "
            "VALUES (?, ?, ?, ?)",
            [(stream_id, user_id, delta, time.time()) for delta in deltas],
        )
        conn.commit()


def _ledger_count(db, user_id, stream_id):
    with closing(sqlite3.connect(db)) as conn:
        return conn.execute(
            "SELECT COUNT(*) FROM point_events "
            "WHERE stream_id = ? AND user_id = ?",
            (stream_id, user_id),
        ).fetchone()[0]


def _gamification(db, user_id, stream_id, xp=100):
    with closing(sqlite3.connect(db)) as conn:
        conn.execute(
            "INSERT INTO gamification "
            "(stream_id, user_id, streak_count, highest_combo, badges, level, xp) "
            "VALUES (?, ?, 1, 1, '[]', 2, ?)",
            (stream_id, user_id, xp),
        )
        conn.commit()


def _gamification_count(db, user_id, stream_id):
    with closing(sqlite3.connect(db)) as conn:
        return conn.execute(
            "SELECT COUNT(*) FROM gamification "
            "WHERE stream_id = ? AND user_id = ?",
            (stream_id, user_id),
        ).fetchone()[0]


def _has_points(db, user_id, stream_id):
    with closing(sqlite3.connect(db)) as conn:
        row = conn.execute(
            "SELECT points FROM user_points WHERE stream_id = ? AND user_id = ?",
            (stream_id, user_id),
        ).fetchone()
    return row is not None


def _events(db, stream_id):
    with closing(sqlite3.connect(db)) as conn:
        return [
            r[0]
            for r in conn.execute(
                "SELECT id FROM events WHERE stream_id = ? ORDER BY id", (stream_id,)
            ).fetchall()
        ]

def _activity(db, stream_id, user_id, likes=0, comments=0):
    with closing(sqlite3.connect(db)) as conn:
        conn.execute(
            "INSERT INTO viewer_activity "
            "(stream_id, user_id, username, likes, comments) VALUES (?, ?, ?, ?, ?)",
            (stream_id, user_id, user_id, likes, comments),
        )
        conn.commit()

def _activity_counts(db, stream_id, user_id):
    with closing(sqlite3.connect(db)) as conn:
        row = conn.execute(
            "SELECT likes, comments FROM viewer_activity "
            "WHERE stream_id = ? AND user_id = ?",
            (stream_id, user_id),
        ).fetchone()
    return tuple(row) if row else None


def test_clearing_one_stream_keeps_a_real_balance_on_another(db, client):
    """The brief's case: a real balance on beta, only simulated events on alpha.

    The beta balance has no event rows of its own (they aged out), which is
    exactly what the old code saw as "this user has no activity" before deleting
    ``user_points`` for that user id on every stream.
    """
    _event(db, "a1", USER, "alpha", True)  # their only events, and simulated
    _points(db, USER, "alpha")             # debris from the demo
    _points(db, USER, "beta", 900)         # a real balance, no event rows left

    body = client.post("/api/simulator/events/clear", params={"stream": "alpha"}).json()

    # Data first: this is the defect, not the response shape.
    assert _has_points(db, USER, "beta"), "a real balance on beta was erased"
    assert not _has_points(db, USER, "alpha"), "the simulated viewer's row is debris"
    assert _events(db, "alpha") == []
    assert body["scope"] == "stream"
    assert body["stream"] == "alpha"
    assert body["events_deleted"] == 1


def test_clearing_one_stream_leaves_the_other_streams_simulations_alone(db, client):
    """Simulated on both streams: clearing one leaves the other's rows intact."""
    _event(db, "a1", USER, "alpha", True)
    _event(db, "b1", USER, "beta", True)
    _points(db, USER, "alpha")
    _points(db, USER, "beta")

    body = client.post("/api/simulator/events/clear", params={"stream": "alpha"}).json()

    assert _events(db, "alpha") == []
    assert _events(db, "beta") == ["b1"]
    assert _has_points(db, USER, "beta"), "beta's simulation was cleared with alpha's"
    assert body["events_deleted"] == 1
    assert body["user_points_deleted"] == 1
    assert body["streams"] == [
        {"stream": "alpha", "events_deleted": 1, "user_points_deleted": 1}
    ]


def test_a_simulated_only_viewer_leaves_no_points_row_behind(db, client):
    """Debris must not accumulate: no activity left in scope, no row left."""
    _event(db, "a1", OTHER, "alpha", True)
    _points(db, OTHER, "alpha")

    body = client.post("/api/simulator/events/clear", params={"stream": "alpha"}).json()

    assert body["simulated_viewers"] == 1
    assert body["user_points_deleted"] == 1
    assert not _has_points(db, OTHER, "alpha")
    assert _events(db, "alpha") == []


def test_a_viewer_with_real_activity_in_scope_keeps_their_row(db, client):
    """The check and the delete agree: a real event in scope saves the row."""
    _event(db, "a1", USER, "alpha", True)
    _event(db, "a2", USER, "alpha", False)
    _points(db, USER, "alpha")

    body = client.post("/api/simulator/events/clear", params={"stream": "alpha"}).json()

    assert _events(db, "alpha") == ["a2"]
    assert _has_points(db, USER, "alpha"), "a real viewer still active here was wiped"
    assert body["events_deleted"] == 1
    assert body["user_points_deleted"] == 0


def test_unscoped_call_clears_only_the_default_stream(db, client):
    """Pinned: no argument means 'default', never every stream."""
    _event(db, "d1", USER, "default", True)
    _points(db, USER, "default")
    _event(db, "a1", USER, "alpha", True)
    _points(db, USER, "alpha")

    body = client.post("/api/simulator/events/clear").json()

    # alpha is untouched: the unscoped call must not be an implicit global clear.
    assert _events(db, "alpha") == ["a1"], "the unscoped call swept another stream"
    assert _has_points(db, USER, "alpha")
    assert body["scope"] == "stream"
    assert body["stream"] == "default"
    assert body["events_deleted"] == 1
    assert body["streams"] == [
        {"stream": "default", "events_deleted": 1, "user_points_deleted": 1}
    ]
    assert _events(db, "default") == []


def test_an_explicit_global_clear_sweeps_every_stream_but_stays_per_user_pair(db, client):
    """?all=true is the old reach, opt-in, and still never crosses a boundary."""
    _event(db, "d1", USER, "default", True)
    _points(db, USER, "default")
    _event(db, "a1", USER, "alpha", True)
    _event(db, "b1", USER, "beta", False)  # real activity on beta
    _points(db, USER, "beta", 900)

    body = client.post("/api/simulator/events/clear", params={"all": "true"}).json()

    assert body["scope"] == "all"
    assert body["stream"] is None
    assert body["events_deleted"] == 2
    by_stream = {row["stream"]: row for row in body["streams"]}
    assert by_stream["default"]["events_deleted"] == 1
    assert by_stream["alpha"]["events_deleted"] == 1
    # The beta pair still has a real event, so its balance survives even here.
    assert _has_points(db, USER, "beta")
    assert _events(db, "beta") == ["b1"]
    assert _events(db, "alpha") == []
    assert _events(db, "default") == []


def test_clear_removes_overlay_counters_only_for_simulated_viewers(db, client):
    chat_user = "clear_scope_chat"
    real_user = "clear_scope_real"
    _event(db, "a1", USER, "alpha", True)       # simulated likes source
    _event(db, "a2", chat_user, "alpha", True)  # simulated comments source
    _event(db, "a3", real_user, "alpha", False)  # real provenance
    _activity(db, "alpha", USER, likes=12)
    _activity(db, "alpha", chat_user, comments=3)
    _activity(db, "alpha", real_user, likes=99, comments=7)
    _activity(db, "beta", USER, likes=4)  # same id, other stream

    body = client.post(
        "/api/simulator/events/clear", params={"stream": "alpha"}
    ).json()

    assert body["events_deleted"] == 2
    # Both simulated viewers' counters go with their events ...
    assert _activity_counts(db, "alpha", USER) is None
    assert _activity_counts(db, "alpha", chat_user) is None
    # ... while a real-provenance viewer on the same stream survives,
    assert _activity_counts(db, "alpha", real_user) == (99, 7)
    # and the same user id's counter on another stream is out of scope.
    assert _activity_counts(db, "beta", USER) == (4, 0)
    assert _events(db, "alpha") == ["a3"]


def test_stream_and_all_together_are_refused(db, client):
    response = client.post(
        "/api/simulator/events/clear", params={"stream": "alpha", "all": "true"}
    )
    assert response.status_code == 400
    assert "not both" in response.json()["detail"]


def test_clear_removes_ledger_and_gamification_for_simulated_pairs(db, client, monkeypatch):
    """The clear must take the ledger and gamification rows, not just counters.

    ``point_events`` is what the weekly and stream boards sum, so leaving it
    behind kept a test session's simulated earnings on the boards. The delete is
    per ``(stream_id, user_id)`` pair: another stream with the same user id and a
    real-provenance viewer elsewhere keep every row.
    """
    # One simulated event per type that writes a ledger row.
    for event_type, delta in (("like", 1), ("comment", 5), ("gift", 200)):
        _event(db, f"sim-{event_type}", USER, "alpha", True, event_type)
    _points(db, USER, "alpha", source="sim")
    _ledger(db, USER, "alpha", [1, 5, 200])
    _gamification(db, USER, "alpha")
    _activity(db, "alpha", USER, likes=7, comments=2)

    # The same user id on another stream is a different pair: out of scope.
    _event(db, "beta-sim", USER, "beta", True)
    _points(db, USER, "beta", source="sim")
    _ledger(db, USER, "beta", [11])
    _gamification(db, USER, "beta")
    _activity(db, "beta", USER, likes=3, comments=1)

    # A real-provenance viewer must survive in every table.
    _event(db, "real-event", OTHER, "gamma", False)
    _points(db, OTHER, "gamma", source="real")
    _ledger(db, OTHER, "gamma", [40])
    _gamification(db, OTHER, "gamma")
    _activity(db, "gamma", OTHER, likes=9, comments=4)

    # The simulated earnings are on the alpha board before the clear, so the
    # empty board afterwards measures the delete rather than an empty ledger.
    before = LeaderboardEngine(db_path=db).get_leaderboard(
        timeframe="weekly", stream_id="alpha"
    )
    assert [(row["user_id"], row["points"]) for row in before] == [(USER, 206)]

    response = client.post(
        "/api/simulator/events/clear", params={"stream": "alpha"}
    )
    assert response.status_code == 200

    # The cleared pair is gone from every table, ledger included.
    assert _events(db, "alpha") == []
    assert not _has_points(db, USER, "alpha")
    assert _activity_counts(db, "alpha", USER) is None
    assert (_ledger_count(db, USER, "alpha"), _gamification_count(db, USER, "alpha")) == (0, 0)

    # Another stream with the same user id is untouched.
    assert _events(db, "beta") == ["beta-sim"]
    assert _has_points(db, USER, "beta")
    assert _activity_counts(db, "beta", USER) == (3, 1)
    assert _ledger_count(db, USER, "beta") == 1
    assert _gamification_count(db, USER, "beta") == 1

    # The real viewer is untouched in every table.
    assert _events(db, "gamma") == ["real-event"]
    assert _has_points(db, OTHER, "gamma")
    assert _activity_counts(db, "gamma", OTHER) == (9, 4)
    assert _ledger_count(db, OTHER, "gamma") == 1
    assert _gamification_count(db, OTHER, "gamma") == 1

    # The boards sum the ledger: alpha is empty, beta and gamma still score.
    engine = LeaderboardEngine(db_path=db)
    engine.stream_start_time = 0.0
    engine._stream_start_times.update({"alpha": 0.0, "beta": 0.0, "gamma": 0.0})
    monkeypatch.setattr(points_router, "leaderboard_engine", engine)

    for timeframe in ("weekly", "stream"):
        board = client.get(
            "/api/points/leaderboard",
            params={"timeframe": timeframe, "stream": "alpha"},
        )
        assert board.status_code == 200
        assert board.json() == []

    beta = client.get(
        "/api/points/leaderboard", params={"timeframe": "weekly", "stream": "beta"}
    )
    gamma = client.get(
        "/api/points/leaderboard", params={"timeframe": "weekly", "stream": "gamma"}
    )
    assert [(row["user_id"], row["points"]) for row in beta.json()] == [(USER, 11)]
    assert [(row["user_id"], row["points"]) for row in gamma.json()] == [(OTHER, 40)]
