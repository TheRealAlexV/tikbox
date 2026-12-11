"""Forensic gift accounting on ``/api/gifts/*``.

The fixture is hand-built so every number below is arithmetic a reader can
repeat on paper: three calendar days, four gifters, three gift names, one real
multi-frame streak (``repeat_count`` 1→2→3) and one single-frame combo
(``repeat_count=100``). Nothing is read from the shared live DB.

The rules under test, in the order the module states them:

* ``gifts`` counts items: a 1,2,3 streak is three roses, not six;
* ``sends`` counts taps: the streak is one send;
* ``repeat_gifts`` counts sends that reached more than one unit;
* a gifter in two days counts once in ``unique_gifters`` but in both session
  rows;
* diamonds sum once per stored frame;
* missing recipient columns never remove a gift;
* one query for the whole summary, whatever the row count;
* the export renders the same numbers as the endpoint;
* the auth dependency is the event log's, not a weaker one.
"""

from __future__ import annotations

import csv
import io
import json
import time

import openpyxl
import pytest
from fastapi.testclient import TestClient

from backend.app import config
from backend.app.db import get_connection
from backend.app.main import app
from backend.app.routers import gifts as gifts_router

STREAM = "gifts-acc"
EMPTY_STREAM = "gifts-empty"
REPEAT_STREAM = "gifts-repeat"
BULK_STREAM = "gifts-bulk"
RECIPIENT_STREAM = "gifts-recipient"
NONAME_STREAM = "gifts-noname"
SESSION_STREAM = "gifts-session"
GROUP_STREAM = "gifts-group"
EDGE_STREAM = "gifts-edge"
INV_STREAM = "gifts-invariant"

DAY1 = "2026-01-05T10:00:00+00:00"
DAY2 = "2026-01-06T12:00:00+00:00"
DAY3 = "2026-01-07T14:00:00+00:00"
WINDOW = {"from": "2026-01-05T00:00:00Z", "to": "2026-01-08T00:00:00Z"}

ROSE = {"gift_id": 55447, "gift_name": "Rose"}
GALAXY = {"gift_id": 70001, "gift_name": "Galaxy"}
LION = {"gift_id": 21346, "gift_name": "Lion"}
PRICEY = {"gift_id": 90001, "gift_name": "Pricey"}


def _ts(iso: str) -> float:
    from datetime import datetime, timezone

    return datetime.fromisoformat(iso.replace("Z", "+00:00")).timestamp()


def _insert(conn, stream_id, event_id, when, user_id, username, display_name,
            gift, diamonds, repeat_count, *, to=None, group=None):
    raw = json.dumps({
        "id": event_id,
        "event_type": "gift",
        "timestamp": _ts(when),
        "user_id": user_id,
        "username": username,
        "display_name": display_name,
        "data": {
            **gift,
            "diamond_count": diamonds,
            "repeat_count": repeat_count,
            "repeat_end": True,
            **({"group_id": group} if group else {}),
        },
    })
    recipient = to or (None, None, None)
    conn.execute(
        "INSERT OR REPLACE INTO events "
        "(id, event_type, timestamp, user_id, username, display_name, "
        "to_user_id, to_username, to_display_name, raw_payload, processed, "
        "is_simulated, stream_id) "
        "VALUES (?, 'gift', ?, ?, ?, ?, ?, ?, ?, ?, 1, 0, ?)",
        (
            event_id, _ts(when), user_id, username, display_name,
            recipient[0], recipient[1], recipient[2], raw, stream_id,
        ),
    )


@pytest.fixture(scope="module")
def client():
    with TestClient(app) as c:
        yield c


@pytest.fixture(scope="module", autouse=True)
def seeded(client):
    streams = (STREAM, EMPTY_STREAM, REPEAT_STREAM, BULK_STREAM,
               RECIPIENT_STREAM, NONAME_STREAM, SESSION_STREAM, GROUP_STREAM,
               EDGE_STREAM, INV_STREAM)
    with get_connection() as conn:
        for sid in streams:
            conn.execute("DELETE FROM events WHERE stream_id = ?", (sid,))

        # --- day 1: a 3-tap streak, one single rose, one Lion -----------------
        _insert(conn, STREAM, "a1", DAY1, "u1", "alice", "Alice", ROSE, 1, 1)
        _insert(conn, STREAM, "a2", "2026-01-05T10:00:01+00:00",
                "u1", "alice", "Alice", ROSE, 1, 2)
        _insert(conn, STREAM, "a3", "2026-01-05T10:00:02+00:00",
                "u1", "alice", "Alice", ROSE, 1, 3)
        _insert(conn, STREAM, "a4", "2026-01-05T10:05:00+00:00",
                "u2", "bob", "Bob", ROSE, 1, 1)
        _insert(conn, STREAM, "a5", "2026-01-05T10:06:00+00:00",
                "u3", "carol", "Carol", LION, 29999, 1)

        # --- day 2: one single-frame 3x combo, one Galaxy ---------------------
        _insert(conn, STREAM, "a6", DAY2, "u1", "alice", "Alice", ROSE, 1, 3)
        _insert(conn, STREAM, "a7", "2026-01-06T12:10:00+00:00",
                "u2", "bob", "Bob", GALAXY, 100, 1)

        # --- day 3: one nameless id, one rose each ---------------------------
        _insert(conn, STREAM, "a8", DAY3, "u2", "bob", "Bob", ROSE, 1, 1)
        _insert(conn, STREAM, "a9", DAY3, None, "dave", "Dave", ROSE, 2, 1)
        _insert(conn, STREAM, "a10", "2026-01-07T14:10:00+00:00",
                "u1", "alice", "Alice", ROSE, 1, 1)

        # --- repeat semantics: one tap of 100 vs 100 taps of 1 ---------------
        _insert(conn, REPEAT_STREAM, "r1", "2026-02-01T00:00:00+00:00",
                "u9", "nine", "Nine", ROSE, 1, 100)
        for index in range(100):
            _insert(conn, REPEAT_STREAM, f"r1k{index}",
                    "2026-02-02T00:00:00+00:00", "u8", "eight", "Eight",
                    ROSE, 1, 1)

        # --- recipient present on one row, absent on the other ----------------
        _insert(conn, RECIPIENT_STREAM, "c1", DAY1, "u1", "alice", "Alice",
                ROSE, 1, 1, to=("host1", "host", "Host"))
        _insert(conn, RECIPIENT_STREAM, "c2", "2026-01-05T11:00:00+00:00",
                "u2", "bob", "Bob", ROSE, 1, 1)

        # --- nameless gifter whose name lives in history ----------------------
        conn.execute(
            "INSERT OR REPLACE INTO events "
            "(id, event_type, timestamp, user_id, username, display_name, "
            "raw_payload, processed, is_simulated, stream_id) "
            "VALUES ('n0', 'chat', ?, 'ghost', 'GhostUser', 'Ghost', '{}', 1, 0, ?)",
            (_ts("2026-01-04T00:00:00+00:00"), NONAME_STREAM),
        )
        _insert(conn, NONAME_STREAM, "n1", DAY1, "ghost", "", "", ROSE, 1, 1)

        # --- disjoint gifters: one person in each session, not a shared set ---
        _insert(conn, SESSION_STREAM, "s1", "2026-04-01T10:00:00+00:00",
                "ux", "xena", "Xena", ROSE, 1, 1)
        _insert(conn, SESSION_STREAM, "s2", "2026-04-02T10:00:00+00:00",
                "uy", "yuri", "Yuri", ROSE, 1, 1)

        # --- group_id streak: reordered frames must not credit twice ----------
        _insert(conn, GROUP_STREAM, "g1a", "2026-05-01T10:00:00+00:00",
                "ug", "gina", "Gina", PRICEY, 10, 1, group="g1")
        _insert(conn, GROUP_STREAM, "g1b", "2026-05-01T10:00:01+00:00",
                "ug", "gina", "Gina", PRICEY, 10, 3, group="g1")
        _insert(conn, GROUP_STREAM, "g1c", "2026-05-01T10:00:02+00:00",
                "ug", "gina", "Gina", PRICEY, 10, 2, group="g1")
        _insert(conn, GROUP_STREAM, "g1d", "2026-05-01T10:00:03+00:00",
                "ug", "gina", "Gina", PRICEY, 10, 5, group="g1")
        # every grouping must tie: duplicate frame (units 0), unpriced frame,
        # no-group fallback streak, and an unresolved sender with no gift id
        _insert(conn, INV_STREAM, "i1", "2026-07-01T10:00:00+00:00",
                "ui", "ivan", "Ivan", PRICEY, 9, 1, group="ig")
        _insert(conn, INV_STREAM, "i2", "2026-07-01T10:00:01+00:00",
                "ui", "ivan", "Ivan", PRICEY, 9, 2, group="ig")
        _insert(conn, INV_STREAM, "i3", "2026-07-01T10:00:02+00:00",
                "ui", "ivan", "Ivan", PRICEY, 9, 2, group="ig")
        _insert(conn, INV_STREAM, "i4", "2026-07-01T10:00:03+00:00",
                "ui", "ivan", "Ivan", PRICEY, None, 1, group="ig2")
        _insert(conn, INV_STREAM, "i5", "2026-07-01T10:01:00+00:00",
                "uj", "jane", "Jane", LION, 5, 1)
        _insert(conn, INV_STREAM, "i6", "2026-07-01T10:01:01+00:00",
                "uj", "jane", "Jane", LION, 5, 2)
        conn.execute(
            "INSERT OR REPLACE INTO events "
            "(id, event_type, timestamp, user_id, username, display_name, "
            "raw_payload, processed, is_simulated, stream_id) "
            "VALUES ('i7', 'gift', ?, '', '', '', ?, 1, 0, ?)",
            (_ts("2026-07-01T10:02:00+00:00"),
             json.dumps({"id": "i7", "event_type": "gift",
                         "timestamp": _ts("2026-07-01T10:02:00+00:00"),
                         "user_id": "", "username": "",
                         "data": {"diamond_count": 4, "repeat_count": 3}}),
             INV_STREAM),
        )

        # a frame with neither a sender identity nor a gift identity
        conn.execute(
            "INSERT OR REPLACE INTO events "
            "(id, event_type, timestamp, user_id, username, display_name, "
            "raw_payload, processed, is_simulated, stream_id) "
            "VALUES ('e1', 'gift', ?, '', '', '', ?, 1, 0, ?)",
            (_ts("2026-06-01T10:00:00+00:00"),
             json.dumps({"id": "e1", "event_type": "gift",
                         "timestamp": _ts("2026-06-01T10:00:00+00:00"),
                         "user_id": "", "username": "",
                         "data": {"diamond_count": 1, "repeat_count": 1}}),
             EDGE_STREAM),
        )

        # no group id: one standalone send at price 7
        _insert(conn, GROUP_STREAM, "g2", "2026-05-01T11:00:00+00:00",
                "ug", "gina", "Gina", ROSE, 7, 1, group="0")

        conn.commit()
        try:
            yield
        finally:
            for sid in streams:
                conn.execute("DELETE FROM events WHERE stream_id = ?", (sid,))
            conn.commit()


def _summary(client, stream=STREAM, params=None):
    query = {"stream": stream}
    query.update(params or WINDOW)
    response = client.get("/api/gifts/summary", params=query)
    assert response.status_code == 200, (response.status_code, response.text)
    return response.json()


def _by_gifter(body, user_id):
    return next(row for row in body["by_gifter"] if row["user_id"] == user_id)


def _by_session(body, day):
    return next(row for row in body["by_session"] if row["session_id"] == day)


def _by_gift(body, name):
    return next(row for row in body["by_gift"] if row["name"] == name)


# --------------------------------------------------------------- fixture ---

def test_totals_are_exact(client):
    body = _summary(client)
    assert body["session_definition"] == "calendar_day"

    totals = body["totals"]
    # 3 taps of one rose (6 units) + 1 + 1 Lion on day 1; 3x combo + Galaxy on
    # day 2; three single roses on day 3. Rose is 1 diamond per unit.
    assert totals["gifts"] == 12
    assert totals["sends"] == 8
    assert totals["diamonds"] == 3 + 1 + 29999 + 3 + 100 + 1 + 2 + 1
    assert totals["unique_gifters"] == 4
    assert totals["sessions"] == 3
    assert totals["repeat_gifts"] == 2  # the 1,2,3 streak and the single 3x send
    assert totals["unknown_price_frames"] == 0

    currency = totals["currency"]
    assert currency["code"] == "USD"
    assert currency["basis"] == "rate_spread"
    assert currency["rate_per_diamond"] == config.USD_PER_DIAMOND
    assert currency["rate_per_diamond_low"] == config.USD_PER_DIAMOND_LOW
    assert currency["rate_per_diamond_high"] == config.USD_PER_DIAMOND_HIGH
    assert currency["amount"] == round(totals["diamonds"] * config.USD_PER_DIAMOND, 2)
    # the band is reproducible from the returned fields alone
    assert currency["amount_min"] == round(
        totals["diamonds"] * currency["rate_per_diamond_low"], 2
    )
    assert currency["amount_max"] == round(
        totals["diamonds"] * currency["rate_per_diamond_high"], 2
    )
    assert currency["amount_min"] <= currency["amount"] <= currency["amount_max"]


def test_by_session_rows_are_exact(client):
    body = _summary(client)
    assert [row["session_id"] for row in body["by_session"]] == [
        "2026-01-05", "2026-01-06", "2026-01-07",
    ]

    day1 = _by_session(body, "2026-01-05")
    assert day1["gifts"] == 5
    assert day1["sends"] == 3
    assert day1["diamonds"] == 30003
    assert day1["unique_gifters"] == 3
    assert day1["duration_s"] == 360  # 10:00:00 -> 10:06:00 observed span
    assert day1["top_gifter"] == {"user_id": "u3", "name": "Carol", "handle": "carol", "diamonds": 29999}
    assert day1["top_gift"]["name"] == "Rose"
    assert day1["top_gift"]["count"] == 4
    assert day1["top_gift"]["diamonds"] == 4

    day2 = _by_session(body, "2026-01-06")
    assert day2["gifts"] == 4
    assert day2["sends"] == 2
    assert day2["diamonds"] == 103
    assert day2["unique_gifters"] == 2
    assert day2["top_gifter"] == {"user_id": "u2", "name": "Bob", "handle": "bob", "diamonds": 100}
    assert day2["top_gift"]["name"] == "Rose"
    assert day2["top_gift"]["count"] == 3
    assert day2["top_gift"]["diamonds"] == 3

    day3 = _by_session(body, "2026-01-07")
    assert day3["gifts"] == 3
    assert day3["sends"] == 3
    assert day3["diamonds"] == 4
    assert day3["unique_gifters"] == 3
    assert day3["top_gifter"] == {"user_id": None, "name": "Dave", "handle": "dave", "diamonds": 2}


def test_by_gifter_rows_are_exact(client):
    body = _summary(client)

    alice = _by_gifter(body, "u1")
    assert (alice["gifts"], alice["sends"], alice["diamonds"]) == (7, 3, 7)
    assert alice["sessions"] == 3
    assert alice["repeat_gifts"] == 2
    assert alice["top_gift"]["name"] == "Rose"
    assert alice["top_gift"]["count"] == 7
    assert alice["top_gift"]["diamonds"] == 7
    assert alice["first_at"] < alice["last_at"]

    bob = _by_gifter(body, "u2")
    assert (bob["gifts"], bob["sends"], bob["diamonds"]) == (3, 3, 102)
    assert bob["sessions"] == 3
    assert bob["top_gift"]["name"] == "Rose"  # 2 roses beat 1 Galaxy

    carol = _by_gifter(body, "u3")
    assert (carol["gifts"], carol["sends"], carol["diamonds"]) == (1, 1, 29999)
    assert carol["sessions"] == 1

    dave = next(row for row in body["by_gifter"] if row["name"] == "Dave")
    assert dave["user_id"] is None  # no id in the frame; keyed by username
    assert dave["name_source"] == "frame"

    # order is gifts desc, then diamonds desc
    assert [row["user_id"] for row in body["by_gifter"]] == [
        "u1", "u2", "u3", None,
    ]


def test_by_gift_rows_are_exact(client):
    body = _summary(client)

    rose = _by_gift(body, "Rose")
    assert rose == {
        "gift_id": "55447",
        "name": "Rose",
        "gifts": 10,
        "sends": 6,
        "count": 10,
        "diamonds": 11,
        "unique_senders": 3,
    }

    lion = _by_gift(body, "Lion")
    assert (lion["gifts"], lion["sends"], lion["diamonds"]) == (1, 1, 29999)
    assert lion["unique_senders"] == 1


def test_gifter_in_two_sessions_counts_once_in_totals_and_twice_per_day(client):
    body = _summary(client)
    bob = _by_gifter(body, "u2")
    assert bob["sessions"] == 3
    assert body["totals"]["unique_gifters"] == 4

    # Summing the per-session columns counts bob once per day (3), while the
    # window total counts him once (4 people overall). That difference is the
    # point: sessions are a breakdown, not a partition of identities.
    per_session_sum = sum(row["unique_gifters"] for row in body["by_session"])
    assert per_session_sum == 8  # 3 + 2 + 3
    assert per_session_sum > body["totals"]["unique_gifters"]


# ------------------------------------------------------- repeat semantics ---

def test_one_send_of_100_and_100_sends_of_1(client):
    one_send = _summary(client, REPEAT_STREAM, {
        "from": "2026-02-01T00:00:00Z", "to": "2026-02-01T23:59:59Z",
    })
    many = _summary(client, REPEAT_STREAM, {
        "from": "2026-02-02T00:00:00Z", "to": "2026-02-02T23:59:59Z",
    })

    for body in (one_send, many):
        gift = _by_gift(body, "Rose")
        assert gift["gifts"] == 100
        assert gift["diamonds"] == 100
        assert body["totals"]["gifts"] == 100

    assert one_send["totals"]["sends"] == 1
    assert one_send["totals"]["repeat_gifts"] == 1
    assert many["totals"]["sends"] == 100
    assert many["totals"]["repeat_gifts"] == 0


def test_empty_range_and_empty_stream_return_zeros(client):
    empty_range = _summary(client, STREAM, {
        "from": "2030-01-01T00:00:00Z", "to": "2030-02-01T00:00:00Z",
    })
    totals = empty_range["totals"]
    assert totals["gifts"] == 0
    assert totals["sends"] == 0
    assert totals["diamonds"] == 0
    assert totals["unique_gifters"] == 0
    assert totals["sessions"] == 0
    assert totals["repeat_gifts"] == 0
    assert totals["unknown_price_frames"] == 0
    assert totals["currency"]["amount"] == 0.0
    assert totals["currency"]["amount_min"] == 0.0
    assert totals["currency"]["amount_max"] == 0.0
    assert empty_range["by_session"] == []
    assert empty_range["by_gifter"] == []
    assert empty_range["by_gift"] == []

    empty_stream = _summary(client, EMPTY_STREAM)
    assert empty_stream["totals"]["gifts"] == 0
    assert empty_stream["totals"]["sessions"] == 0


def test_missing_recipient_rows_are_counted_not_dropped(client):
    body = _summary(client, RECIPIENT_STREAM)
    assert body["totals"]["gifts"] == 2  # both rows, recipient or not

    ledger = client.get("/api/gifts/ledger", params={
        "stream": RECIPIENT_STREAM, **WINDOW,
    })
    assert ledger.status_code == 200
    body = ledger.json()
    rows = body["rows"]
    assert len(rows) == 2
    assert body["total"] == 2 and body["more"] is False
    by_id = {row["id"]: row for row in rows}
    assert by_id["c1"]["recipient"] == {"user_id": "host1", "name": "Host"}
    assert by_id["c2"]["recipient"] is None
    # The unattributed row still names its sender, with provenance.
    assert by_id["c2"]["gifter"]["user_id"] == "u2"
    assert by_id["c2"]["gifter"]["name_source"] == "frame"


def test_nameless_gifter_resolves_name_from_history_with_provenance(client):
    body = _summary(client, NONAME_STREAM)
    assert len(body["by_gifter"]) == 1
    gifter = body["by_gifter"][0]
    assert gifter["user_id"] == "ghost"
    assert gifter["name"] == "Ghost"
    assert gifter["handle"] == "GhostUser"
    assert gifter["resolved"] is True
    assert gifter["name_source"] == "history"

    ledger = client.get("/api/gifts/ledger", params={
        "stream": NONAME_STREAM, **WINDOW,
    }).json()["rows"]
    gift_row = next(row for row in ledger if row["id"] == "n1")
    assert gift_row["gifter"]["name"] == "Ghost"
    assert gift_row["gifter"]["handle"] == "GhostUser"
    assert gift_row["gifter"]["name_source"] == "history"
    assert gift_row["gifter"]["resolved"] is True


# ------------------------------------------------------------ query count ---

def test_summary_over_10k_rows_issues_a_bounded_number_of_queries(client, monkeypatch):
    rows = []
    base = _ts("2026-03-01T00:00:00+00:00")
    for index in range(10_000):
        raw = json.dumps({
            "id": f"bulk{index}", "event_type": "gift",
            "timestamp": base + index, "user_id": f"bulk{index % 50}",
            "username": f"bulk{index % 50}", "display_name": "",
            "data": {**ROSE, "diamond_count": 1, "repeat_count": 1},
        })
        rows.append((
            f"bulk{index}", base + index, f"bulk{index % 50}",
            f"bulk{index % 50}", "", raw, BULK_STREAM,
        ))
    with get_connection() as conn:
        conn.executemany(
            "INSERT OR REPLACE INTO events "
            "(id, event_type, timestamp, user_id, username, display_name, "
            "raw_payload, processed, is_simulated, stream_id) "
            "VALUES (?, 'gift', ?, ?, ?, ?, ?, 1, 0, ?)",
            rows,
        )
        conn.commit()

    real_factory = gifts_router.get_connection

    class CountingConnection:
        def __init__(self):
            self._conn = None
            self.executes = 0

        def execute(self, *args, **kwargs):
            # Created lazily inside the request thread: sqlite3 connections are
            # thread-bound, and this proxy is handed to the endpoint, not used
            # from the test thread.
            if self._conn is None:
                self._conn = real_factory()
            self.executes += 1
            return self._conn.execute(*args, **kwargs)

        def close(self):
            if self._conn is not None:
                self._conn.close()

    counting = CountingConnection()
    monkeypatch.setattr(gifts_router, "get_connection", lambda: counting)

    body = _summary(client, BULK_STREAM, {
        "from": "2026-03-01T00:00:00Z", "to": "2026-03-02T00:00:00Z",
    })
    assert body["totals"]["gifts"] == 10_000
    # One frame read; name resolution only runs when a name is missing (these
    # all carry one), so the whole summary is a single statement.
    assert counting.executes <= 3, counting.executes


# ------------------------------------------------------------------ export ---

def _csv_sections(content: bytes) -> dict[str, list[list[str]]]:
    text = content.decode("utf-8-sig")
    sections: dict[str, list[list[str]]] = {}
    current = None
    for row in csv.reader(io.StringIO(text)):
        if not row:
            continue
        if len(row) == 1 and row[0] in {
            "Totals", "By session (calendar day)", "By gifter", "By gift",
        }:
            current = row[0]
            sections[current] = []
            continue
        if current is not None:
            sections[current].append(row)
    return sections


def test_csv_export_has_the_three_sections_and_matching_totals(client):
    body = _summary(client)
    response = client.get("/api/gifts/export", params={
        "format": "csv", "stream": STREAM, **WINDOW,
    })
    assert response.status_code == 200
    sections = _csv_sections(response.content)
    assert set(sections) == {
        "Totals", "By session (calendar day)", "By gifter", "By gift",
    }

    totals = {row[0]: row[1] for row in sections["Totals"][1:]}
    assert totals["gifts"] == str(body["totals"]["gifts"])
    assert totals["sends"] == str(body["totals"]["sends"])
    assert totals["diamonds"] == str(body["totals"]["diamonds"])
    assert totals["unique_gifters"] == str(body["totals"]["unique_gifters"])
    assert totals["sessions"] == str(body["totals"]["sessions"])

    # one header row + one row per grouped entity
    assert len(sections["By session (calendar day)"]) - 1 == len(body["by_session"])
    assert len(sections["By gifter"]) - 1 == len(body["by_gifter"])
    assert len(sections["By gift"]) - 1 == len(body["by_gift"])


def test_xlsx_export_has_one_sheet_per_section(client):
    response = client.get("/api/gifts/export", params={
        "format": "xlsx", "stream": STREAM, **WINDOW,
    })
    assert response.status_code == 200
    workbook = openpyxl.load_workbook(io.BytesIO(response.content))
    assert workbook.sheetnames == [
        "Totals", "By session (calendar day)", "By gifter", "By gift", "meta",
    ]
    sheet = workbook["Totals"]
    values = {row[0]: row[1] for row in sheet.iter_rows(min_row=2, values_only=True)}
    assert values["gifts"] == "12"
    assert values["diamonds"] == "30110"


def test_export_rejects_unknown_format(client):
    response = client.get("/api/gifts/export", params={
        "format": "pdf", "stream": STREAM,
    })
    assert response.status_code == 400


# -------------------------------------------------------------------- auth ---

def test_routes_require_the_same_session_as_the_events_page(monkeypatch):
    """With enforcement on, no credential is refused exactly like /api/events."""
    monkeypatch.setattr(config, "TIKBOX_REQUIRE_SCOPE", True, raising=False)
    with TestClient(app) as unauthenticated:
        for path in (
            "/api/gifts/summary",
            "/api/gifts/ledger",
            "/api/gifts/export?format=csv",
        ):
            assert unauthenticated.get(path).status_code == 401, path
        # the same answer the event log gives: this is parity, not a new gate
        assert unauthenticated.get("/api/events").status_code == 401


def test_gifts_page_follows_the_events_session_gate_not_the_scope_flag(monkeypatch):
    """Production sets only ``TIKBOX_EVENTS_REQUIRE_SESSION``; the page must
    still send an anonymous visitor to the login, exactly as ``/events`` does.
    A gate that read the raw ``TIKBOX_REQUIRE_SCOPE`` flag leaked the page."""
    monkeypatch.setattr(config, "TIKBOX_REQUIRE_SCOPE", False, raising=False)
    monkeypatch.setattr(config, "TIKBOX_EVENTS_REQUIRE_SESSION", True, raising=False)
    with TestClient(app) as unauthenticated:
        events = unauthenticated.get("/events", follow_redirects=False)
        gifts = unauthenticated.get("/gifts", follow_redirects=False)
        assert events.status_code == 302, events.status_code
        assert gifts.status_code == 302, gifts.status_code
        assert gifts.headers["location"] == "/stream/login?next=/gifts"


def test_empty_stream_does_not_error_for_summary_or_ledger(client):
    for path in ("/api/gifts/summary", "/api/gifts/ledger"):
        response = client.get(path, params={"stream": EMPTY_STREAM})
        assert response.status_code == 200, (path, response.text)


# ------------------------------------------------------------ contracts ---

def test_ledger_row_shape_is_the_contract_key_for_key(client):
    body = client.get("/api/gifts/ledger", params={
        "stream": STREAM, **WINDOW,
    }).json()
    # A set comparison, so a rename fails loudly instead of being absorbed by
    # a tolerant reader.
    assert set(body) == {"rows", "total", "limit", "offset", "more"}
    assert isinstance(body["more"], bool)
    assert body["total"] == len(body["rows"]) >= 1

    row = body["rows"][0]
    assert set(row) == {"id", "timestamp", "stream_id", "gifter", "gift",
                        "recipient"}
    assert set(row["gifter"]) == {"user_id", "name", "handle", "name_source",
                                   "resolved"}
    assert set(row["gift"]) == {"gift_id", "name", "count", "diamonds"}
    assert isinstance(row["gift"]["count"], int)
    assert isinstance(row["gift"]["diamonds"], int)
    if row["recipient"] is not None:
        assert set(row["recipient"]) == {"user_id", "name"}


def test_top_gift_carries_the_by_gift_keys(client):
    body = _summary(client)
    for section in ("by_session", "by_gifter"):
        for row in body[section]:
            top = row["top_gift"]
            assert set(top) == {"gift_id", "name", "count", "diamonds"}
            same = _by_gift(body, top["name"])
            assert (top["gift_id"], top["name"]) == (same["gift_id"], same["name"])
            assert top["count"] > 0 and top["diamonds"] >= 0


def test_ledger_diamonds_sum_to_the_summary_total(client):
    summary = _summary(client)
    rows = client.get("/api/gifts/ledger", params={
        "stream": STREAM, "limit": "1000", **WINDOW,
    }).json()["rows"]
    assert sum(row["gift"]["diamonds"] for row in rows) == (
        summary["totals"]["diamonds"]
    )
    assert sum(row["gift"]["count"] for row in rows) == summary["totals"]["gifts"]


def test_per_session_gifters_are_per_session_not_global(client):
    body = _summary(client, SESSION_STREAM, {
        "from": "2026-04-01T00:00:00Z", "to": "2026-04-03T00:00:00Z",
    })
    assert [row["unique_gifters"] for row in body["by_session"]] == [1, 1]
    assert body["totals"]["unique_gifters"] == 2


def test_group_id_prices_a_streak_once_even_out_of_order(client):
    body = _summary(client, GROUP_STREAM, {
        "from": "2026-05-01T00:00:00Z", "to": "2026-05-02T00:00:00Z",
    })
    # 1,3,2,5 within one group is a 5-unit send at 10 diamonds each, plus one
    # standalone 7-diamond rose. The reordered rc=2 frame credits nothing.
    assert body["totals"]["gifts"] == 6
    assert body["totals"]["sends"] == 2
    assert body["totals"]["diamonds"] == 5 * 10 + 7

    rows = client.get("/api/gifts/ledger", params={
        "stream": GROUP_STREAM, "from": "2026-05-01T00:00:00Z",
        "to": "2026-05-02T00:00:00Z",
    }).json()["rows"]
    assert sum(row["gift"]["diamonds"] for row in rows) == body["totals"]["diamonds"]
    assert [row["gift"]["count"] for row in rows] == [1, 2, 0, 2, 1]


def test_sends_three_totals_agree_even_with_unresolved_sender_and_gift(client):
    body = _summary(client)
    per_gift = sum(row["sends"] for row in body["by_gift"])
    per_gifter = sum(row["sends"] for row in body["by_gifter"])
    assert per_gift == body["totals"]["sends"] == per_gifter
    assert sum(row["count"] for row in body["by_gift"]) == body["totals"]["gifts"]


def test_unresolved_sender_is_marked_not_invented(client):
    body = _summary(client, EDGE_STREAM, {
        "from": "2026-06-01T00:00:00Z", "to": "2026-06-02T00:00:00Z",
    })
    assert body["totals"]["gifts"] == 1
    row = body["by_gifter"][0]
    assert row["user_id"] is None
    assert row["name"] == ""
    assert row["handle"] is None
    assert row["resolved"] is False


def test_by_gifter_rows_carry_name_and_handle(client):
    body = _summary(client)
    alice = _by_gifter(body, "u1")
    assert alice["name"] == "Alice"
    assert alice["handle"] == "alice"
    assert alice["resolved"] is True
    assert alice["user_id"] == "u1"


def test_every_grouping_ties_to_the_headline_for_items_and_diamonds(client):
    body = _summary(client, INV_STREAM, {
        "from": "2026-07-01T00:00:00Z", "to": "2026-07-02T00:00:00Z",
    })
    t = body["totals"]
    item_sums = [
        sum(r["count"] for r in body["by_gift"]),
        sum(r["gifts"] for r in body["by_gifter"]),
        sum(r["gifts"] for r in body["by_session"]),
    ]
    diamond_sums = [
        sum(r["diamonds"] for r in body["by_gift"]),
        sum(r["diamonds"] for r in body["by_gifter"]),
        sum(r["diamonds"] for r in body["by_session"]),
    ]
    assert item_sums == [t["gifts"]] * 3
    assert diamond_sums == [t["diamonds"]] * 3
    # 2 priced units at 9 + one duplicate frame (0) + 1 unpriced (0 diamonds)
    # + a 2-unit no-group streak at 5 + a 3-unit unresolved frame at 4
    assert t["gifts"] == 2 + 1 + 2 + 3
    assert t["diamonds"] == 18 + 0 + 10 + 12
    assert t["unknown_price_frames"] == 1
    assert sum(r["sends"] for r in body["by_gift"]) == t["sends"]
    # the ledger's per-row figures add up to the same two numbers
    rows = client.get("/api/gifts/ledger", params={
        "stream": INV_STREAM, "from": "2026-07-01T00:00:00Z",
        "to": "2026-07-02T00:00:00Z", "limit": "1000",
    }).json()["rows"]
    assert sum(r["gift"]["diamonds"] for r in rows) == t["diamonds"]
    assert sum(r["gift"]["count"] for r in rows) == t["gifts"]
