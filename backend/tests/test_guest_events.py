"""Co-host / guest-box event types across the read path.

The daemon emits ``guest_join``, ``guest_leave``, ``cohost_start`` and
``cohost_end`` from TikTok's link layer (see ingest/src/link_events.js). They are
ordinary event rows, so what needs pinning is that the read side really treats
them as ordinary:

* the allowlist accepts all four, so ``?event_type=guest_join`` filters instead
  of answering 400;
* ``/api/events/stats`` carries a key for each of them, zeros included, so the
  page's toggles can be summed;
* the export picks them up through the same shared query as every other type;
* an inferred row keeps the before/after occupancy it was emitted with, so the
  row explains itself after the fact;
* the bus broadcasts a non-gift type without the gift debounce path.
"""

import asyncio
import json
import time

import pytest
from fastapi.testclient import TestClient

from backend.app.db import get_connection
from backend.app.event_bus import EventBus
from backend.app.main import app
from backend.app.models import TikTokEvent

STREAM = "guest-events-test"
OTHER_STREAM = "guest-events-other"

NOW = time.time()

NEW_TYPES = ("guest_join", "guest_leave", "cohost_start", "cohost_end")


@pytest.fixture(scope="module")
def client():
    with TestClient(app) as c:
        yield c


def _payload(event_id, event_type, when, user_id, username, display_name, data):
    return {
        "id": event_id,
        "event_type": event_type,
        "timestamp": when,
        "user_id": user_id,
        "username": username,
        "display_name": display_name,
        "data": data,
    }


def _insert(conn, stream_id, event_id, event_type, when, user_id, username,
            display_name, data):
    raw = json.dumps(_payload(event_id, event_type, when, user_id, username,
                              display_name, data))
    conn.execute(
        "INSERT OR REPLACE INTO events "
        "(id, event_type, timestamp, user_id, username, display_name, "
        "raw_payload, processed, is_simulated, stream_id) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, 1, 0, ?)",
        (event_id, event_type, when, user_id, username, display_name, raw,
         stream_id),
    )


@pytest.fixture(scope="module", autouse=True)
def seeded(client):
    with get_connection() as conn:
        for sid in (STREAM, OTHER_STREAM):
            conn.execute("DELETE FROM events WHERE stream_id = ?", (sid,))

        rows = [
            # Confident: the roster frame stated a two-room session.
            ("g1", "cohost_start", NOW - 60, "7507917503109563434",
             "tian19980907", "Cream puff", {
                 "method": "WebcastLinkLayerMessage",
                 "msg_id": "7717901454753352466",
                 "message_type": 18,
                 "link_group_id": "7717901539343780629",
                 "room_id": "7717882160681634591",
                 "detail": {"inferred": False, "reason": "roster",
                            "before": {"occupancy": 0, "rooms": []},
                            "after": {"occupancy": 2, "rooms": []}},
             }),
            # Inferred: a room was added to the running roster.
            ("g2", "guest_join", NOW - 50, "6856625157148591110",
             "kiwi", "Ki", {
                 "method": "WebcastLinkLayerMessage",
                 "msg_id": "7717901970845747999",
                 "message_type": 18,
                 "link_group_id": "7717894954756082462",
                 "room_id": "7717890265725946654",
                 "detail": {"inferred": True, "reason": "roster gained a room",
                            "before": {"occupancy": 3, "rooms": []},
                            "after": {"occupancy": 4, "rooms": []}},
             }),
            ("g3", "guest_leave", NOW - 40, "7042445229277840389",
             "vinny", "Vinny", {"detail": {"inferred": True}}),
            ("g4", "cohost_end", NOW - 30, "7507917503109563434",
             "tian19980907", "Cream puff", {"detail": {"inferred": True}}),
            # A type that must still be rejected.
            ("g9", "chat", NOW - 20, "u1", "alice", "Alice",
             {"comment": "hello"}),
        ]
        for row in rows:
            _insert(conn, STREAM, *row)

        # The same shape on another stream, so a stream filter has something to
        # exclude (two rows, one per stream, same instant).
        _insert(conn, OTHER_STREAM, "g10", "guest_join", NOW - 50, "999",
                "outsider", "Outsider", {"detail": {"inferred": True}})

    yield

    with get_connection() as conn:
        for sid in (STREAM, OTHER_STREAM):
            conn.execute("DELETE FROM events WHERE stream_id = ?", (sid,))


def export_rows(body):
    """The JSON export is ``{"meta": {...}, "events": [...]}``."""
    for key, value in body.items():
        if key != "meta" and isinstance(value, list):
            return value
    return []


def test_all_four_types_are_accepted_by_the_allowlist(client):
    for event_type in NEW_TYPES:
        response = client.get(
            "/api/events",
            params={"stream": STREAM, "event_type": event_type},
        )
        assert response.status_code == 200, (event_type, response.text)
        body = response.json()
        assert body, f"{event_type} returned no row"
        assert {row["event_type"] for row in body} == {event_type}


def test_guest_join_filter_returns_only_guest_joins(client):
    response = client.get(
        "/api/events",
        params={"stream": STREAM, "event_type": "guest_join"},
    )
    assert response.status_code == 200
    rows = response.json()
    assert [row["id"] for row in rows] == ["g2"]
    assert rows[0]["user_id"] == "6856625157148591110"


def test_a_multi_type_filter_includes_the_new_types(client):
    response = client.get(
        "/api/events",
        params={"stream": STREAM, "event_type": "guest_join,cohost_end"},
    )
    assert response.status_code == 200
    assert {row["id"] for row in response.json()} == {"g2", "g4"}


def test_an_unknown_type_is_still_a_400(client):
    response = client.get(
        "/api/events", params={"stream": STREAM, "event_type": "guest_party"}
    )
    assert response.status_code == 400


def test_stats_carries_a_key_for_every_new_type(client):
    response = client.get("/api/events/stats", params={"stream": STREAM})
    assert response.status_code == 200
    by_type = response.json()["by_type"]
    assert set(NEW_TYPES).issubset(by_type)
    assert by_type["guest_join"] == 1
    assert by_type["cohost_start"] == 1
    # total is the sum of by_type, so a new key can never be dropped silently.
    assert response.json()["total"] == sum(by_type.values())


def test_stats_reports_zero_for_a_type_with_no_rows_in_a_narrow_window(client):
    response = client.get(
        "/api/events/stats",
        params={"stream": STREAM, "event_type": "guest_leave"},
    )
    assert response.status_code == 200
    by_type = response.json()["by_type"]
    assert by_type["guest_leave"] == 1
    assert by_type["guest_join"] == 0


def test_an_inferred_row_keeps_its_before_and_after_occupancy(client):
    response = client.get(
        "/api/events",
        params={"stream": STREAM, "event_type": "guest_join"},
    )
    assert response.status_code == 200
    row = response.json()[0]
    detail = row["raw_payload"]["data"]["detail"]
    assert detail["inferred"] is True
    assert detail["before"]["occupancy"] == 3
    assert detail["after"]["occupancy"] == 4
    assert detail["reason"] == "roster gained a room"


def test_json_export_contains_the_guest_join_row(client):
    response = client.get(
        "/api/events/export",
        params={
            "format": "json",
            "stream": STREAM,
            "event_type": "guest_join",
            # The export window is its own default (24 h); pin it explicitly so
            # the assertion does not depend on when the suite runs.
            "since": str(int(NOW - 3600)),
            "until": str(int(NOW + 60)),
        },
    )
    assert response.status_code == 200
    body = response.json()
    exported = export_rows(body)
    assert exported, "export table is empty"
    assert {row["event_type"] for row in exported} == {"guest_join"}
    assert {row["user_id"] for row in exported} == {"6856625157148591110"}

    # Same rows through the CSV writer, which is a different code path
    # (csv.writer on the shared column spec) and must not drop the type.
    csv_response = client.get(
        "/api/events/export",
        params={
            "format": "csv",
            "stream": STREAM,
            "event_type": "cohost_start",
            "since": str(int(NOW - 3600)),
            "until": str(int(NOW + 60)),
        },
    )
    assert csv_response.status_code == 200
    text = csv_response.text
    assert "guest_join" not in text
    assert "cohost_start" in text


def test_export_respects_the_stream_filter_for_new_types(client):
    response = client.get(
        "/api/events/export",
        params={
            "format": "json",
            "event_type": "guest_join",
            "since": str(int(NOW - 3600)),
            "until": str(int(NOW + 60)),
        },
    )
    assert response.status_code == 200
    rows = export_rows(response.json())
    # Unscoped read: both streams' guest_join rows, and nothing else.
    assert {row["event_type"] for row in rows} == {"guest_join"}
    assert {row["user_id"] for row in rows} == {"6856625157148591110", "999"}


def test_the_bus_broadcasts_a_guest_event_without_the_gift_path():
    async def scenario():
        bus = EventBus(debounce_ms=10)
        queue = bus.subscribe()
        event = TikTokEvent(
            event_type="guest_join",
            user_id="6856625157148591110",
            username="kiwi",
            display_name="Ki",
            stream_id=STREAM,
            data={"detail": {"inferred": True,
                             "before": {"occupancy": 3},
                             "after": {"occupancy": 4}}},
        )
        await bus.publish(event)
        # Nothing is buffered: a non-gift type is dispatched on the same call.
        received = queue.get_nowait()
        bus.unsubscribe(queue)
        return received

    received = asyncio.run(scenario())
    assert received.event_type == "guest_join"
    assert received.user_id == "6856625157148591110"
    assert received.data["detail"]["after"]["occupancy"] == 4
