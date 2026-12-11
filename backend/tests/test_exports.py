"""Exports of the event log.

The log page's filter bar is the contract, and an export is only useful if the
file holds exactly the rows the page would show. These tests pin that: the same
query, the same count, every filter honoured, and the four formats each readable
by their own tool (``csv.reader``, ``json``, ``openpyxl``, a ``%PDF`` header).

They also pin what must NOT be there: ``raw_payload`` carries the whole upstream
frame, so a marker planted inside one must never surface in a download.
"""

import csv
import io
import json
import re
import time

import pytest
from fastapi.testclient import TestClient
from openpyxl import load_workbook

from backend.app.db import get_connection
from backend.app.main import app

STREAM = "exports-test"
OTHER_STREAM = "exports-other"
BIG_STREAM = "exports-big"
EMPTY_STREAM = "exports-empty"

NOW = time.time()
WINDOW = f"since={NOW - 3600}&until={NOW}"

#: Planted inside a raw payload. It must never appear in any export.
RAW_MARKER = "RAW-PAYLOAD-SECRET-MARKER"


@pytest.fixture(scope="module")
def client():
    with TestClient(app) as c:
        yield c


def _insert(conn, stream_id, event_id, event_type, when, user_id, username,
            display_name, data, raw_override=None):
    raw = raw_override
    if raw is None:
        raw = json.dumps({
            "id": event_id,
            "event_type": event_type,
            "timestamp": when,
            "user_id": user_id,
            "username": username,
            "display_name": display_name,
            "data": data,
        })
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
        for sid in (STREAM, OTHER_STREAM, BIG_STREAM, EMPTY_STREAM):
            conn.execute("DELETE FROM events WHERE stream_id = ?", (sid,))

        rows = [
            ("x1", "chat", NOW - 10, "u1", "alice", "Alice",
             {"comment": "你好世界 café", "is_command": False}),
            ("x2", "chat", NOW - 20, "u2", "bob", "Bobby",
             {"comment": "!help", "is_command": True}),
            ("x3", "gift", NOW - 30, "u1", "alice", "Alice",
             {"gift_name": "Rose", "diamond_count": 1, "repeat_count": 1}),
            ("x4", "gift", NOW - 40, "u2", "bob", "Bobby",
             {"gift_name": "Galaxy", "diamond_count": 1000, "repeat_count": 3}),
            # no diamond_count: an unknown-priced frame
            ("x5", "gift", NOW - 50, "u3", "carol", "Carol",
             {"gift_name": "Rose", "repeat_count": 2}),
            ("x6", "like", NOW - 60, "u1", "alice", "Alice",
             {"like_count": 5, "total_likes": 500}),
        ]
        for event_id, etype, when, uid, uname, dname, data in rows:
            raw = None
            if event_id == "x1":
                # Same frame, plus a field the export must never leak.
                raw = json.dumps({
                    "id": event_id, "event_type": etype, "timestamp": when,
                    "user_id": uid, "username": uname, "display_name": dname,
                    "data": data, "raw_source_blob": RAW_MARKER,
                })
            _insert(conn, STREAM, event_id, etype, when, uid, uname, dname, data,
                    raw_override=raw)

        _insert(conn, OTHER_STREAM, "o1", "gift", NOW - 10, "o", "zed", "Zed",
                {"gift_name": "Galaxy", "diamond_count": 1000, "repeat_count": 1})

        # Enough rows that a PDF cannot fit on one page.
        for n in range(1, 221):
            _insert(conn, BIG_STREAM, f"big{n}", "chat", NOW - 100 - n,
                    f"bu{n}", f"buser{n}", f"Buser {n}",
                    {"comment": f"message {n}"})
        conn.commit()
        yield
        for sid in (STREAM, OTHER_STREAM, BIG_STREAM, EMPTY_STREAM):
            conn.execute("DELETE FROM events WHERE stream_id = ?", (sid,))
        conn.commit()


def _csv_rows(response):
    text = response.content.decode("utf-8-sig")
    return list(csv.reader(io.StringIO(text, newline="")))


def _export(client, fmt, **params):
    query = "&".join([f"format={fmt}"] + [f"{key}={value}" for key, value in params.items()])
    return client.get(f"/api/events/export?{query}")


@pytest.mark.parametrize(
    "query",
    [
        "",
        "event_type=chat",
        "event_type=gift",
        "gift=Rose",
        "min_diamonds=5",
        "max_diamonds=5",
        "user=alice",
        "user_id=u2",
        "q=help",
        "is_command=true",
        "is_command=false",
        "order=asc",
        "event_type=chat&event_type=gift",
    ],
)
def test_export_matches_feed_row_count(client, query):
    suffix = f"stream={STREAM}&{WINDOW}" + (f"&{query}" if query else "")
    feed = client.get(f"/api/events?{suffix}&limit=200")
    assert feed.status_code == 200, feed.text

    export = client.get(f"/api/events/export?format=csv&{suffix}")
    assert export.status_code == 200, export.text

    rows = _csv_rows(export)
    assert len(rows) - 1 == len(feed.json())
    # Same ORDER too: the first export row is the first feed row.
    assert rows[0][0] == "timestamp_iso"
    if feed.json():
        assert rows[1][1] == str(round(feed.json()[0]["timestamp"], 3))


def test_csv_header_is_the_documented_column_list(client):
    response = _export(client, "csv", stream=STREAM)
    rows = _csv_rows(response)
    assert rows[0] == [
        "timestamp_iso", "timestamp_unix", "stream_id", "event_type", "user_id",
        "username", "display_name", "to_username", "to_display_name",
        "comment", "gift_name", "gift_count", "diamond_count",
        "diamonds_total", "like_count", "is_command", "raw_source",
        "heart_me_state", "heart_me_last_sent",
    ]


def test_csv_is_utf8_with_bom_and_survives_the_round_trip(client):
    response = _export(client, "csv", stream=STREAM)
    assert response.content.startswith(b"\xef\xbb\xbf")
    text = response.content.decode("utf-8-sig")
    rows = list(csv.reader(io.StringIO(text, newline="")))
    comment_at = rows[0].index("comment")
    comments = {row[comment_at] for row in rows[1:]}
    assert "你好世界 café" in comments


def test_csv_carries_no_raw_payload(client):
    response = _export(client, "csv", stream=STREAM)
    body = response.content.decode("utf-8-sig")
    assert "raw_payload" not in body
    assert RAW_MARKER not in body


def test_json_meta_reflects_what_was_sent(client):
    response = client.get(
        f"/api/events/export?format=json&stream={STREAM}&event_type=chat"
        f"&order=asc&{WINDOW}"
    )
    document = response.json()
    meta = document["meta"]
    assert meta["stream"] == STREAM
    assert meta["filters_applied"]["event_type"] == ["chat"]
    assert meta["filters_applied"]["order"] == "asc"
    assert meta["filters_applied"]["since"] == pytest.approx(NOW - 3600, abs=1)
    assert meta["schema_version"] == 1
    assert meta["total"] == len(document["events"]) == 2
    assert meta["truncated"] is False
    assert meta["window"]["since"] <= meta["window"]["until"]


def test_json_respects_limit_and_flags_truncation(client):
    response = client.get(f"/api/events/export?format=json&stream={BIG_STREAM}&limit=20")
    document = response.json()
    assert len(document["events"]) == 20
    assert document["meta"]["total"] == 220
    assert document["meta"]["truncated"] is True
    assert response.headers["x-truncated"] == "true"
    assert response.headers["x-total-count"] == "220"


def test_xlsx_opens_with_a_real_sheet_and_a_meta_sheet(client):
    response = _export(client, "xlsx", stream=STREAM)
    assert response.status_code == 200
    workbook = load_workbook(io.BytesIO(response.content))
    assert workbook.sheetnames[0] == "Events"
    assert "meta" in workbook.sheetnames

    sheet = workbook["Events"]
    assert sheet["A1"].value == "timestamp_iso"
    assert sheet["A1"].font.bold
    assert sheet.auto_filter.ref.startswith("A1:")
    assert sheet.freeze_panes == "A2"

    headers = [cell.value for cell in sheet[1]]
    diamonds = headers.index("diamond_count") + 1
    gift_rows = [
        row for row in sheet.iter_rows(min_row=2, values_only=False)
        if row[headers.index("event_type")].value == "gift"
    ]
    assert gift_rows, "expected gift rows"
    priced = [row[diamonds - 1].value for row in gift_rows if row[diamonds - 1].value is not None]
    assert 1000 in priced
    assert all(isinstance(value, (int, float)) for value in priced)

    # Dates are real datetimes, not strings.
    stamp = sheet.cell(row=2, column=1).value
    assert hasattr(stamp, "year") and hasattr(stamp, "hour")

    # The meta sheet names the window and the filters.
    meta_keys = {row[0] for row in workbook["meta"].iter_rows(min_row=2, values_only=True)}
    assert {"stream", "window.since", "schema_version"} <= meta_keys
    # filters_applied is a dict, so its members are flattened with a dot
    assert any(key.startswith("filters_applied.") for key in meta_keys)


def test_pdf_is_valid_and_multi_page(client):
    response = _export(client, "pdf", stream=BIG_STREAM, limit=220)
    assert response.status_code == 200
    assert response.content.startswith(b"%PDF")
    pages = len(re.findall(rb"/Type\s*/Page[^s]", response.content))
    assert pages > 1


def test_pdf_truncation_is_announced_in_the_headers(client):
    response = _export(client, "pdf", stream=BIG_STREAM, limit=20)
    assert response.status_code == 200
    assert response.content.startswith(b"%PDF")
    assert response.headers["x-truncated"] == "true"
    assert response.headers["x-total-count"] == "220"


@pytest.mark.parametrize("fmt", ["csv", "json", "xlsx", "pdf"])
def test_empty_export_is_still_a_valid_file(client, fmt):
    response = _export(client, fmt, stream=EMPTY_STREAM)
    assert response.status_code == 200, response.text

    if fmt == "csv":
        rows = _csv_rows(response)
        assert len(rows) == 1
        assert rows[0][0] == "timestamp_iso"
        assert response.content.startswith(b"\xef\xbb\xbf")
    elif fmt == "json":
        document = response.json()
        assert document["events"] == []
        assert document["meta"]["total"] == 0
    elif fmt == "xlsx":
        workbook = load_workbook(io.BytesIO(response.content))
        assert workbook["Events"]["A1"].value == "timestamp_iso"
        assert "meta" in workbook.sheetnames
    else:
        assert response.content.startswith(b"%PDF")
        assert response.headers["x-total-count"] == "0"


def test_unknown_format_is_refused_with_the_valid_list(client):
    response = client.get(f"/api/events/export?format=xml&stream={STREAM}")
    assert response.status_code == 400
    detail = response.json()["detail"]
    for fmt in ("csv", "json", "xlsx", "pdf"):
        assert fmt in detail


@pytest.mark.parametrize("limit", ["0", "50001", "abc"])
def test_export_limit_is_bounded(client, limit):
    response = client.get(f"/api/events/export?format=csv&stream={STREAM}&limit={limit}")
    assert response.status_code == 400


def test_download_filename_names_stream_and_format(client):
    response = _export(client, "csv", stream=STREAM)
    disposition = response.headers["content-disposition"]
    assert re.match(
        r'attachment; filename="tikbox_exports-test_events_\d{8}-\d{4}\.csv"',
        disposition,
    )


def _ensure_recipient_columns(conn):
    """Add the recipient columns if the other lane's migration has not landed."""
    present = {row[1] for row in conn.execute("PRAGMA table_info(events)")}
    for name in ("to_user_id", "to_username", "to_display_name"):
        if name not in present:
            conn.execute(f"ALTER TABLE events ADD COLUMN {name} TEXT")
    return present


def test_event_export_carries_recipient_columns(client):
    """The recipient is a column of the event export, not a hidden join."""
    with get_connection() as conn:
        _ensure_recipient_columns(conn)
        conn.execute(
            "UPDATE events SET to_username = ?, to_display_name = ? WHERE id = ?",
            ("guesty", "Guesty", "x3"),
        )
        conn.commit()

    response = _export(client, "csv", stream=STREAM)
    rows = _csv_rows(response)
    header = rows[0]
    assert header.index("to_username") == 7
    assert header.index("to_display_name") == 8
    gift = next(
        row for row in rows[1:]
        if row[header.index("event_type")] == "gift"
        and row[header.index("to_username")] == "guesty"
    )
    assert gift[header.index("to_display_name")] == "Guesty"

    workbook = load_workbook(io.BytesIO(_export(client, "xlsx", stream=STREAM).content))
    sheet = workbook["Events"]
    columns = [cell.value for cell in sheet[1]]
    assert "to_username" in columns and "to_display_name" in columns
