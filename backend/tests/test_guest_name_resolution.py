"""Read-time name resolution for link events: one query per page, auditable.

A guest frame can carry a ``user_id`` with no name. The daemon resolves what the
frame offers; when that fails, ``resolve_page_names`` fills the name from our own
history -- an earlier event or a ``viewer_activity`` row for the same uid -- in a
single ``IN (...)`` statement for the whole page. A row that is still nameless is
returned as-is with ``name_source: "none"``: a nameless join is never dropped.
"""

import sqlite3
import json
import time

import pytest
from fastapi.testclient import TestClient

from backend.app.db import get_connection
from backend.app.main import app
from backend.app.names import resolve_page_names


class CountingConnection:
    """Wraps a sqlite3 connection and counts executed statements."""

    def __init__(self, conn):
        self._conn = conn
        self.queries = []

    def execute(self, sql, params=()):
        self.queries.append(sql)
        return self._conn.execute(sql, params)

    def __getattr__(self, name):
        return getattr(self._conn, name)


def make_db():
    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    conn.execute(
        """
        CREATE TABLE events (
            id TEXT PRIMARY KEY,
            event_type TEXT NOT NULL,
            timestamp REAL NOT NULL,
            user_id TEXT,
            username TEXT,
            display_name TEXT,
            raw_payload TEXT
        )
        """
    )
    conn.execute(
        """
        CREATE TABLE viewer_activity (
            stream_id TEXT NOT NULL DEFAULT 'default',
            user_id TEXT NOT NULL,
            username TEXT,
            display_name TEXT,
            PRIMARY KEY (stream_id, user_id)
        )
        """
    )
    return conn


def test_history_fills_an_empty_name_with_one_query_for_a_50_row_page():
    conn = make_db()
    conn.execute(
        "INSERT INTO events (id, event_type, timestamp, user_id, username, display_name)"
        " VALUES ('seed', 'chat', 10, '111', 'known_name', 'Known Name')"
    )
    conn.commit()

    # 50 guest rows: only one uid has history behind it, the rest are unknown.
    page = []
    for index in range(50):
        uid = "111" if index == 7 else f"900{index:04d}"
        page.append(
            {
                "id": f"e{index}",
                "event_type": "guest_join",
                "user_id": uid,
                "username": "",
                "display_name": None,
                "name_source": "none",
            }
        )

    counting = CountingConnection(conn)
    filled = resolve_page_names(counting, page)

    assert filled == 1
    # One statement for the whole page, not 50.
    assert len(counting.queries) == 1
    named = page[7]
    assert named["username"] == "known_name"
    assert named["display_name"] == "Known Name"
    assert named["name_source"] == "history"
    # The 49 genuinely unknown uids are still emitted, visibly nameless.
    assert len(page) == 50
    assert page[0]["username"] == ""
    assert page[0]["name_source"] == "none"


def test_viewer_activity_is_a_name_source_too():
    conn = make_db()
    conn.execute(
        "INSERT INTO viewer_activity (stream_id, user_id, username, display_name)"
        " VALUES ('default', '222', 'activity_name', 'Activity Name')"
    )
    conn.commit()

    page = [
        {
            "event_type": "guest_leave",
            "user_id": "222",
            "username": "",
            "display_name": None,
            "name_source": "none",
        }
    ]
    counting = CountingConnection(conn)
    assert resolve_page_names(counting, page) == 1
    assert page[0]["username"] == "activity_name"
    assert page[0]["name_source"] == "history"
    assert len(counting.queries) == 1


def test_a_page_with_no_missing_names_runs_no_query():
    conn = make_db()
    page = [
        {
            "event_type": "guest_join",
            "user_id": "333",
            "username": "already_named",
            "display_name": None,
            "name_source": "roster",
        }
    ]
    counting = CountingConnection(conn)
    assert resolve_page_names(counting, page) == 0
    assert counting.queries == []
    # The stored provenance is preserved, not overwritten.
    assert page[0]["name_source"] == "roster"


def test_a_named_row_without_provenance_defaults_to_frame():
    conn = make_db()
    page = [
        {
            "event_type": "chat",
            "user_id": "444",
            "username": "from_wire",
            "display_name": None,
            "name_source": None,
        }
    ]
    counting = CountingConnection(conn)
    assert resolve_page_names(counting, page) == 0
    assert counting.queries == []
    assert page[0]["name_source"] == "frame"


# --- the read path end to end ------------------------------------------------

STREAM = "guest-name-resolution"


@pytest.fixture(scope="module")
def client():
    with TestClient(app) as c:
        yield c


def _write(conn, event_id, event_type, when, user_id, username, display_name, data):
    payload = {
        "id": event_id,
        "event_type": event_type,
        "timestamp": when,
        "user_id": user_id,
        "username": username,
        "display_name": display_name,
        "data": data,
    }
    conn.execute(
        "INSERT OR REPLACE INTO events "
        "(id, event_type, timestamp, user_id, username, display_name, "
        "raw_payload, processed, is_simulated, stream_id) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, 1, 0, ?)",
        (event_id, event_type, when, user_id, username, display_name,
         json.dumps(payload), STREAM),
    )


def test_api_fills_history_name_and_exposes_name_source(client):
    now = time.time()
    try:
        with get_connection() as conn:
            conn.execute("DELETE FROM events WHERE stream_id = ?", (STREAM,))
            # An earlier event names uid 555; the guest row below did not.
            _write(conn, "name-seed", "chat", now - 10, "555",
                   "history_name", "History Name", {"comment": "hi"})
            _write(conn, "name-history", "guest_join", now, "555", "",
                   None, {"name_source": "none"})
            _write(conn, "name-roster", "guest_join", now, "666",
                   "roster_name", "Roster Name", {"name_source": "roster"})
            _write(conn, "name-none", "guest_join", now, "777", "",
                   None, {"name_source": "none"})
            conn.commit()

        response = client.get(
            "/api/events",
            params={"stream": STREAM, "event_type": "guest_join"},
        )
        assert response.status_code == 200, response.text
        rows = {row["id"]: row for row in response.json()}

        # Filled from our own history, provenance visible.
        assert rows["name-history"]["username"] == "history_name"
        assert rows["name-history"]["name_source"] == "history"
        # Ingest's own provenance is preserved.
        assert rows["name-roster"]["name_source"] == "roster"
        # A genuinely unknown uid is still emitted, not dropped.
        assert rows["name-none"]["username"] == ""
        assert rows["name-none"]["name_source"] == "none"
        assert len(rows) == 3
    finally:
        with get_connection() as conn:
            conn.execute("DELETE FROM events WHERE stream_id = ?", (STREAM,))

