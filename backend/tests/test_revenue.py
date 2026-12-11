"""The revenue roll-up derived from gift frames.

Two things must hold, always:

* the totals equal the sum of the per-gift table, so the headline number and the
  rows underneath it can never disagree;
* a ``stream`` filter excludes every other stream, so a report on one room never
  bills another room's gifts.

Money stays a range, the labels come from the server, and a frame whose price is
missing is counted as unknown rather than priced at zero behind the reader's
back.
"""

import csv
import io
import json
import sqlite3
import time

import pytest
from fastapi.testclient import TestClient
from openpyxl import load_workbook

from backend.app import config, db
from backend.app.db import get_connection
from backend.app.main import app
from backend.app.routers import exports as exports_router

STREAM = "revenue-test"
OTHER_STREAM = "revenue-other"
EMPTY_STREAM = "revenue-empty"

NOW = time.time()
#: Wide enough to reach back past the "yesterday" row below and stay inside the
#: 7-day window cap.
WINDOW = f"since={NOW - 200000}&until={NOW}"


@pytest.fixture(scope="module")
def client():
    with TestClient(app) as c:
        yield c


def _insert(conn, stream_id, event_id, when, user_id, username, data):
    conn.execute(
        "INSERT OR REPLACE INTO events "
        "(id, event_type, timestamp, user_id, username, display_name, "
        "raw_payload, processed, is_simulated, stream_id) "
        "VALUES (?, 'gift', ?, ?, ?, ?, ?, 1, 0, ?)",
        (
            event_id, when, user_id, username, username,
            json.dumps({
                "id": event_id, "event_type": "gift", "timestamp": when,
                "user_id": user_id, "username": username, "data": data,
            }),
            stream_id,
        ),
    )


@pytest.fixture(scope="module", autouse=True)
def seeded(client):
    with get_connection() as conn:
        for sid in (STREAM, OTHER_STREAM, EMPTY_STREAM):
            conn.execute("DELETE FROM events WHERE stream_id = ?", (sid,))

        _insert(conn, STREAM, "r1", NOW - 60, "u1", "alice",
                {"gift_name": "Rose", "diamond_count": 1, "repeat_count": 1})
        _insert(conn, STREAM, "r2", NOW - 120, "u2", "bob",
                {"gift_name": "Galaxy", "diamond_count": 1000, "repeat_count": 3})
        # unknown price: repeat_count present, diamond_count absent
        _insert(conn, STREAM, "r3", NOW - 180, "u1", "alice",
                {"gift_name": "Rose", "repeat_count": 2})
        _insert(conn, STREAM, "r4", NOW - 240, "u1", "alice",
                {"gift_name": "Rose", "diamond_count": 5, "repeat_count": 1})
        # a previous UTC day, so by_day has two buckets
        _insert(conn, STREAM, "r5", NOW - 100000, "u3", "carol",
                {"gift_name": "Lion", "diamond_count": 299, "repeat_count": 1})

        _insert(conn, OTHER_STREAM, "ro1", NOW - 60, "z1", "zed",
                {"gift_name": "Galaxy", "diamond_count": 1000, "repeat_count": 1})
        conn.commit()
        yield
        for sid in (STREAM, OTHER_STREAM, EMPTY_STREAM):
            conn.execute("DELETE FROM events WHERE stream_id = ?", (sid,))
        conn.commit()


def _revenue(client, **params):
    query = "&".join(f"{key}={value}" for key, value in params.items())
    response = client.get(f"/api/revenue?stream={STREAM}&{WINDOW}&{query}")
    assert response.status_code == 200, response.text
    return response.json()


def test_totals_equal_the_sum_of_the_gift_table(client):
    document = _revenue(client)
    totals = document["totals"]
    gifts = document["by_gift"]

    assert totals["frames"] == 5
    assert totals["diamonds"] == 1305
    assert sum(gift["diamonds"] for gift in gifts) == totals["diamonds"]
    assert sum(gift["frames"] for gift in gifts) == totals["frames"]
    assert totals["unique_gifts"] == 3
    assert totals["unique_gifters"] == 3
    # one frame had no diamond price and is named, never silently priced
    assert totals["unknown_price_frames"] == 1


def test_gifter_table_sums_back_to_the_totals(client):
    document = _revenue(client)
    totals = document["totals"]
    gifters = document["by_gifter"]

    assert {gifter["username"] for gifter in gifters} == {"alice", "bob", "carol"}
    assert sum(gifter["diamonds"] for gifter in gifters) == totals["diamonds"]
    assert sum(gifter["gifts"] for gifter in gifters) == totals["frames"]
    # alice = 1 + 5 diamonds over three frames
    alice = next(g for g in gifters if g["username"] == "alice")
    assert alice["diamonds"] == 6
    assert alice["gifts"] == 3


def test_payouts_are_ranges_with_the_servers_labels(client):
    totals = _revenue(client)["totals"]
    assert totals["est_payout_low_usd"] <= totals["est_payout_mid_usd"] <= totals["est_payout_high_usd"]
    assert "not an official TikTok figure" in totals["rate_label"]
    assert "estimated gift cost" in totals["gift_cost_label"]
    assert totals["usd_per_diamond_mid"] == config.USD_PER_DIAMOND
    assert totals["est_payout_mid_usd"] == round(1305 * config.USD_PER_DIAMOND, 2)


def test_per_gift_payout_is_rounded_per_row(client):
    gifts = {gift["gift_name"]: gift for gift in _revenue(client)["by_gift"]}
    galaxy = gifts["Galaxy"]
    assert galaxy["diamonds"] == 1000
    assert galaxy["est_payout_low_usd"] == round(1000 * config.USD_PER_DIAMOND_LOW, 2)
    assert galaxy["est_payout_mid_usd"] == round(1000 * config.USD_PER_DIAMOND, 2)
    assert galaxy["est_payout_high_usd"] == round(1000 * config.USD_PER_DIAMOND_HIGH, 2)


def test_by_day_buckets_sum_to_the_totals(client):
    document = _revenue(client)
    days = document["by_day"]
    assert len(days) == 2
    assert sum(day["diamonds"] for day in days) == document["totals"]["diamonds"]
    assert [day["day"] for day in days] == sorted(day["day"] for day in days)


def test_hourly_is_utc_and_adds_up(client):
    document = _revenue(client)
    hourly = document["hourly"]
    assert hourly
    assert all(hour["hour"].endswith(":00Z") for hour in hourly)
    assert sum(hour["diamonds"] for hour in hourly) == document["totals"]["diamonds"]


def test_a_stream_filter_excludes_other_streams(client):
    scoped = _revenue(client)["totals"]
    everything = client.get(f"/api/revenue?{WINDOW}").json()["totals"]
    assert scoped["diamonds"] == 1305
    # the other room's 1000-diamond Galaxy must not leak in
    assert everything["diamonds"] > scoped["diamonds"]
    assert all(
        gift["gifters"] <= scoped["unique_gifters"]
        for gift in _revenue(client)["by_gift"]
    )


def test_gift_table_pages_and_reports_the_remainder(client):
    document = _revenue(client, gift_limit=1)
    assert len(document["by_gift"]) == 1
    assert document["by_gift_total"] == 3
    assert document["by_gift_more"] == 2


def test_revenue_export_json_has_every_section(client):
    response = client.get(f"/api/revenue/export?format=json&stream={STREAM}&{WINDOW}")
    assert response.status_code == 200
    document = response.json()
    assert document["meta"]["stream"] == STREAM
    assert set(document) == {"meta", "totals", "by_gift", "by_gifter",
                             "by_recipient", "by_day"}
    assert document["meta"]["total"] == 5
    gift_diamonds = sum(row["diamonds"] for row in document["by_gift"])
    assert gift_diamonds == 1305


def test_revenue_export_csv_names_each_section(client):
    response = client.get(f"/api/revenue/export?format=csv&stream={STREAM}&{WINDOW}")
    assert response.status_code == 200
    assert response.content.startswith(b"\xef\xbb\xbf")
    text = response.content.decode("utf-8-sig")
    rows = list(csv.reader(io.StringIO(text, newline="")))
    titles = [row[0] for row in rows if row and row[0] in
              ("Totals", "By gift", "By gifter", "By day (UTC)")]
    assert titles == ["Totals", "By gift", "By gifter", "By day (UTC)"]


def test_revenue_export_xlsx_has_one_sheet_per_section(client):
    response = client.get(f"/api/revenue/export?format=xlsx&stream={STREAM}&{WINDOW}")
    assert response.status_code == 200
    workbook = load_workbook(io.BytesIO(response.content))
    assert set(workbook.sheetnames) == {"Totals", "By gift", "By gifter",
                                        "By recipient", "By day (UTC)", "meta"}
    assert workbook["By gift"]["A1"].value == "gift_name"
    assert workbook["By gift"].auto_filter.ref.startswith("A1:")


def test_revenue_export_pdf_is_valid(client):
    response = client.get(f"/api/revenue/export?format=pdf&stream={STREAM}&{WINDOW}")
    assert response.status_code == 200
    assert response.content.startswith(b"%PDF")


@pytest.mark.parametrize("fmt", ["csv", "json", "xlsx", "pdf"])
def test_empty_revenue_export_is_still_valid(client, fmt):
    response = client.get(f"/api/revenue/export?format={fmt}&stream={EMPTY_STREAM}&{WINDOW}")
    assert response.status_code == 200, response.text
    if fmt == "json":
        document = response.json()
        assert document["meta"]["total"] == 0
        assert document["by_gift"] == []
    elif fmt == "xlsx":
        assert "By gift" in load_workbook(io.BytesIO(response.content)).sheetnames
    elif fmt == "pdf":
        assert response.content.startswith(b"%PDF")
    else:
        assert response.content.startswith(b"\xef\xbb\xbf")


def test_unknown_revenue_format_is_refused(client):
    response = client.get(f"/api/revenue/export?format=parquet&stream={STREAM}")
    assert response.status_code == 400
    assert "csv" in response.json()["detail"]


# ---------------------------------------------------------------------------
# Recipients: who earned the diamonds
# ---------------------------------------------------------------------------

RECIP = "revenue-recipients"
ONE = "revenue-one-recipient"
MIX = "revenue-mixed-recipients"
SWAP = "revenue-recipient-swap"


def _ensure_recipient_columns(conn):
    """The other lane's migration may not have landed on this checkout yet."""
    present = {row[1] for row in conn.execute("PRAGMA table_info(events)")}
    for name in ("to_user_id", "to_username", "to_display_name"):
        if name not in present:
            conn.execute(f"ALTER TABLE events ADD COLUMN {name} TEXT")
    return present


def _insert_recipient(conn, stream_id, event_id, when, user_id, username,
                      diamonds, to_user_id=None, to_username=None,
                      to_display_name=None):
    conn.execute(
        "INSERT OR REPLACE INTO events "
        "(id, event_type, timestamp, user_id, username, display_name, "
        "raw_payload, processed, is_simulated, stream_id, "
        "to_user_id, to_username, to_display_name) "
        "VALUES (?, 'gift', ?, ?, ?, ?, ?, 1, 0, ?, ?, ?, ?)",
        (
            event_id, when, user_id, username, username,
            json.dumps({
                "id": event_id, "event_type": "gift", "timestamp": when,
                "user_id": user_id, "username": username,
                "data": {"gift_name": "Rose", "diamond_count": diamonds,
                         "repeat_count": 1},
            }),
            stream_id, to_user_id, to_username, to_display_name,
        ),
    )


@pytest.fixture(scope="module", autouse=True)
def seeded_recipients(client):
    with get_connection() as conn:
        _ensure_recipient_columns(conn)
        for sid in (RECIP, ONE, MIX, SWAP):
            conn.execute("DELETE FROM events WHERE stream_id = ?", (sid,))
            conn.execute("DELETE FROM streams WHERE id = ?", (sid,))
            conn.execute(
                "INSERT INTO streams (id, display_name, streamer_handle, enabled, "
                "sort_order, created_at, updated_at) VALUES (?, ?, ?, 1, 0, ?, ?)",
                (sid, sid, {
                    RECIP: "hosthandle",
                    ONE: "onehost",
                    MIX: "mixhost",
                    SWAP: "swaphost",
                }[sid], NOW, NOW),
            )

        # 60 / 30 / 10 split, every frame attributed.
        _insert_recipient(conn, RECIP, "c1", NOW - 60, "g1", "gifter1", 30,
                          to_username="hosthandle", to_display_name="Host")
        _insert_recipient(conn, RECIP, "c2", NOW - 61, "g2", "gifter2", 30,
                          to_username="hosthandle", to_display_name="Host")
        _insert_recipient(conn, RECIP, "c3", NOW - 62, "g3", "gifter3", 30,
                          to_username="guest1", to_display_name="Guest One")
        _insert_recipient(conn, RECIP, "c4", NOW - 63, "g4", "gifter4", 10,
                          to_username="guest2", to_display_name="Guest Two")

        # One recipient takes everything.
        for index in range(3):
            _insert_recipient(conn, ONE, f"o{index}", NOW - 70 - index,
                              f"g{index}", f"gifter{index}", 30,
                              to_username="solo", to_display_name="Solo")

        # Two attributed, two not, one with an id but no name at all.
        _insert_recipient(conn, MIX, "m1", NOW - 80, "g1", "gifter1", 40,
                          to_username="mixhost", to_display_name="Host")
        _insert_recipient(conn, MIX, "m2", NOW - 81, "g2", "gifter2", 10,
                          to_username="guestx", to_display_name="Guest X")
        _insert_recipient(conn, MIX, "m3", NOW - 82, "g3", "gifter3", 50)
        _insert_recipient(conn, MIX, "m4", NOW - 83, "g4", "gifter4", 25)
        _insert_recipient(conn, MIX, "m5", NOW - 84, "g5", "gifter5", 5,
                          to_user_id="999")

        # The guest-swap pattern: "swap" receives and also gifts.
        _insert_recipient(conn, SWAP, "s1", NOW - 90, "swap", "swap", 10,
                          to_username="other", to_display_name="Other")
        _insert_recipient(conn, SWAP, "s2", NOW - 91, "someone", "someone", 20,
                          to_username="swap", to_display_name="Swap")
        conn.commit()
        yield
        for sid in (RECIP, ONE, MIX, SWAP):
            conn.execute("DELETE FROM events WHERE stream_id = ?", (sid,))
            conn.execute("DELETE FROM streams WHERE id = ?", (sid,))
        conn.commit()


def _scoped(client, stream, **params):
    query = "&".join(f"{key}={value}" for key, value in params.items())
    response = client.get(f"/api/revenue?stream={stream}&{WINDOW}"
                          + (f"&{query}" if query else ""))
    assert response.status_code == 200, response.text
    return response.json()


def test_recipient_rows_sum_to_the_totals(client):
    document = _scoped(client, RECIP)
    totals = document["totals"]

    assert totals["diamonds"] == 100
    assert sum(row["diamonds"] for row in document["by_recipient"]) == totals["diamonds"]
    assert totals["split"]["unknown_recipient"]["diamonds"] == 0
    assert totals["split"]["to_host"]["diamonds"] == 60
    assert totals["split"]["to_guests"]["diamonds"] == 40
    assert totals["split"]["host_unknown"] is False


def test_unattributed_frames_land_in_unknown_recipient(client):
    document = _scoped(client, MIX)
    totals = document["totals"]

    attributed = sum(row["diamonds"] for row in document["by_recipient"])
    unknown = totals["split"]["unknown_recipient"]
    assert totals["diamonds"] == 130
    assert attributed + unknown["diamonds"] == totals["diamonds"] == 130
    assert unknown["diamonds"] == 75
    assert unknown["entries"] == 2

    nameless = next(row for row in document["by_recipient"] if row["to_user_id"] == "999")
    assert nameless["to_username"].startswith("unknown")
    assert nameless["to_display_name"] is None
    # The sender is never copied into the recipient slot.
    assert all(row["to_username"] != "gifter3" for row in document["by_recipient"])


def test_gifter_who_also_received_appears_in_both_tables(client):
    document = _scoped(client, SWAP)
    assert document["totals"]["metrics"]["gifters_who_also_received"] == 1

    gifters = {row["username"] for row in document["by_gifter"]}
    recipients = {row["to_username"] for row in document["by_recipient"]}
    assert "swap" in gifters
    assert "swap" in recipients


def test_top_recipient_share_is_one_for_a_single_recipient(client):
    assert _scoped(client, ONE)["totals"]["metrics"]["top_recipient_share"] == 1.0


def test_top_recipient_share_follows_a_three_way_split(client):
    metrics = _scoped(client, RECIP)["totals"]["metrics"]
    assert metrics["top_recipient_share"] == 0.6
    assert metrics["diamonds_per_recipient"] == round(100 / 3, 2)
    assert metrics["diamonds_per_gifter"] == 25.0
    assert metrics["received_by_non_host_share"] == 0.4


def test_recipients_respect_the_window(client):
    early = _scoped(client, RECIP)
    late = client.get(
        f"/api/revenue?stream={RECIP}&since={NOW - 100}&until={NOW}"
    )
    assert late.status_code == 200
    document = late.json()
    assert document["totals"]["diamonds"] <= early["totals"]["diamonds"]
    assert sum(row["diamonds"] for row in document["by_recipient"]) + \
        document["totals"]["split"]["unknown_recipient"]["diamonds"] == \
        document["totals"]["diamonds"]


def test_recipients_do_not_leak_across_streams(client):
    names = {row["to_username"] for row in _scoped(client, RECIP)["by_recipient"]}
    assert names == {"hosthandle", "guest1", "guest2"}
    assert "solo" not in names
    assert "guestx" not in names


def test_recipient_columns_absent_degrades_without_a_500(client, tmp_path, monkeypatch):
    """A pre-migration database answers, it does not crash."""
    path = tmp_path / "pre-migration.db"
    conn = sqlite3.connect(path)
    conn.execute(
        "CREATE TABLE events ("
        "id TEXT PRIMARY KEY, event_type TEXT NOT NULL, timestamp REAL NOT NULL, "
        "user_id TEXT, username TEXT, display_name TEXT, raw_payload TEXT, "
        "processed INTEGER DEFAULT 0, is_simulated INTEGER DEFAULT 0, "
        "stream_id TEXT NOT NULL DEFAULT 'default')"
    )
    # streams exists and names an anchor: the host is knowable, but with no
    # recipient columns there is still nothing to compare it against.
    conn.execute(
        "CREATE TABLE streams (id TEXT PRIMARY KEY, display_name TEXT NOT NULL, "
        "streamer_handle TEXT NOT NULL)"
    )
    conn.execute(
        "INSERT INTO streams (id, display_name, streamer_handle) VALUES (?, ?, ?)",
        (STREAM, STREAM, "therealalexv"),
    )
    for index in range(2):
        conn.execute(
            "INSERT INTO events (id, event_type, timestamp, user_id, username, "
            "display_name, raw_payload, processed, is_simulated) "
            "VALUES (?, 'gift', ?, ?, ?, ?, ?, 1, 0)",
            (
                f"pre{index}", NOW - 10 - index, f"u{index}", f"user{index}",
                f"User {index}",
                json.dumps({
                    "id": f"pre{index}", "event_type": "gift",
                    "timestamp": NOW - 10 - index, "user_id": f"u{index}",
                    "data": {"gift_name": "Rose", "diamond_count": 7},
                }),
            ),
        )
    conn.commit()
    conn.close()

    monkeypatch.setattr(
        exports_router, "get_connection",
        lambda: db.get_connection(str(path)),
    )

    response = client.get(f"/api/revenue?stream={STREAM}&{WINDOW}")
    assert response.status_code == 200, response.text
    document = response.json()
    assert document["by_recipient"] == []
    assert document["totals"]["split"]["host_unknown"] is True
    assert "no recipient columns" in document["totals"]["split"]["note"]
    assert document["totals"]["split"]["unknown_recipient"]["diamonds"] == \
        document["totals"]["diamonds"]
    assert document["totals"]["metrics"]["top_recipient_share"] is None

    # The event export degrades the same way: the recipient columns are there
    # in the header (one schema), and every cell is blank.
    csv_response = client.get("/api/events/export?format=csv")
    assert csv_response.status_code == 200, csv_response.text
    rows = list(csv.reader(io.StringIO(
        csv_response.content.decode("utf-8-sig"), newline=""
    )))
    header = rows[0]
    assert "to_username" in header and "to_display_name" in header
    at = header.index("to_username")
    assert rows[1:] and all(row[at] == "" for row in rows[1:])


def test_the_test_database_really_has_the_recipient_columns(client):
    """The with-columns path is exercised, not silently degraded.

    ``db.py`` ships ``to_user_id``/``to_username``/``to_display_name`` now, so a
    fresh database has them; this pins that the recipient tests above read real
    columns rather than the unknown bucket.
    """
    with get_connection() as conn:
        columns = {row[1] for row in conn.execute("PRAGMA table_info(events)")}
    assert {"to_user_id", "to_username", "to_display_name"} <= columns

    document = _scoped(client, RECIP)
    assert document["by_recipient"], "recipients must come from real columns"
    assert document["totals"]["split"]["unknown_recipient"]["diamonds"] == 0
    assert document["totals"]["split"]["host_unknown"] is False


def test_revenue_export_has_a_recipient_section_in_every_format(client):
    base = f"stream={RECIP}&{WINDOW}"

    csv_response = client.get(f"/api/revenue/export?format=csv&{base}")
    assert csv_response.status_code == 200
    text = csv_response.content.decode("utf-8-sig")
    rows = list(csv.reader(io.StringIO(text, newline="")))
    assert "By recipient" in [row[0] for row in rows if row]
    assert any(row and row[0] == "to_username" for row in rows)

    json_response = client.get(f"/api/revenue/export?format=json&{base}")
    document = json_response.json()
    assert {row["to_username"] for row in document["by_recipient"]} == {
        "hosthandle", "guest1", "guest2"
    }

    xlsx_response = client.get(f"/api/revenue/export?format=xlsx&{base}")
    workbook = load_workbook(io.BytesIO(xlsx_response.content))
    assert "By recipient" in workbook.sheetnames
    assert workbook["By recipient"]["A1"].value == "to_username"

    pdf_response = client.get(f"/api/revenue/export?format=pdf&{base}")
    assert pdf_response.content.startswith(b"%PDF")
