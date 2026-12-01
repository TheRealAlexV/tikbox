"""``GET /api/events`` names the stream it came from and can filter to one.

The events table has carried ``stream_id`` since the per-stream migration, but
the feed dropped it and offered no way to scope, so a client had no path from an
event to the overlay set it belongs to.
"""

import time

import pytest
from fastapi.testclient import TestClient

from backend.app.db import get_connection
from backend.app.main import app

EVENT_ALPHA = "evt-test-alpha"
EVENT_DEFAULT = "evt-test-default"


@pytest.fixture
def client():
    with TestClient(app) as c:
        yield c


@pytest.fixture
def seeded():
    now = time.time()
    with get_connection() as conn:
        for event_id, stream_id, when in (
            (EVENT_ALPHA, "alpha", now - 1),
            (EVENT_DEFAULT, "default", now - 2),
        ):
            conn.execute(
                "INSERT OR REPLACE INTO events "
                "(id, event_type, timestamp, user_id, username, display_name, "
                "raw_payload, processed, is_simulated, stream_id) "
                "VALUES (?, 'chat', ?, 'u1', 'someone', 'Someone', '{}', 1, 0, ?)",
                (event_id, when, stream_id),
            )
        conn.commit()
    yield
    with get_connection() as conn:
        conn.execute(
            "DELETE FROM events WHERE id IN (?, ?)", (EVENT_ALPHA, EVENT_DEFAULT)
        )
        conn.commit()


def test_each_event_reports_its_stream_id(client, seeded):
    rows = client.get("/api/events", params={"limit": 50}).json()
    by_id = {row["id"]: row for row in rows}
    assert by_id[EVENT_ALPHA]["stream_id"] == "alpha"
    assert by_id[EVENT_DEFAULT]["stream_id"] == "default"


def test_stream_filter_is_optional_and_scoped(client, seeded):
    unfiltered = client.get("/api/events", params={"limit": 50}).json()
    assert {EVENT_ALPHA, EVENT_DEFAULT} <= {row["id"] for row in unfiltered}

    filtered = client.get(
        "/api/events", params={"limit": 50, "stream": "alpha"}
    ).json()
    assert filtered, "filter returned nothing"
    assert all(row["stream_id"] == "alpha" for row in filtered)
    assert EVENT_ALPHA in {row["id"] for row in filtered}
    assert EVENT_DEFAULT not in {row["id"] for row in filtered}
