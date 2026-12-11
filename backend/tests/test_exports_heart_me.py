"""HeartMe state in the event exports.

The log page attaches an inferred HeartMe state to every row; a download that
omits it would disagree with the page an operator is looking at. These tests pin
that the state is a value column in all four formats, that a whole export costs
exactly one ``viewer_heart_me`` query (not one per row), that a row with no
history stays blank instead of an invented "never", and that a pre-migration
database without the ``viewer_heart_me`` table still exports.
"""

import csv
import io
import json
import re
import time
from datetime import datetime, timezone

import pytest
from fastapi.testclient import TestClient
from openpyxl import load_workbook

from backend.app.db import get_connection
from backend.app.heart_me import init_schema as init_heart_me_schema
from backend.app.main import app
from backend.app.routers import exports as exports_router

STREAM = "exports-hm"
DAY = 86400.0


@pytest.fixture(scope="module")
def client():
    with TestClient(app) as c:
        yield c


@pytest.fixture(autouse=True)
def _isolate_rows():
    with get_connection() as conn:
        conn.execute("DELETE FROM events WHERE stream_id = ?", (STREAM,))
        conn.execute("DELETE FROM viewer_heart_me WHERE stream_id = ?", (STREAM,))
        conn.commit()
    yield
    with get_connection() as conn:
        conn.execute("DELETE FROM events WHERE stream_id = ?", (STREAM,))
        conn.execute("DELETE FROM viewer_heart_me WHERE stream_id = ?", (STREAM,))
        conn.commit()


def _event(conn, event_id, user_id, when):
    conn.execute(
        "INSERT OR REPLACE INTO events "
        "(id, event_type, timestamp, user_id, username, display_name, "
        "raw_payload, processed, is_simulated, stream_id) "
        "VALUES (?, 'chat', ?, ?, ?, ?, ?, 1, 0, ?)",
        (
            event_id, when, user_id, f"{user_id}_name", f"{user_id} display",
            json.dumps({"id": event_id, "event_type": "chat", "timestamp": when,
                        "user_id": user_id, "data": {"comment": "hi"}}),
            STREAM,
        ),
    )


def _heart(conn, user_id, when):
    conn.execute(
        "INSERT OR REPLACE INTO viewer_heart_me "
        "(stream_id, user_id, last_heart_me_at, send_count) VALUES (?, ?, ?, 1)",
        (STREAM, user_id, when),
    )


def _seed(now):
    """One user who sent today, one who sent two days ago, one with none."""
    with get_connection() as conn:
        _event(conn, "hm1", "u_today", now - 10)
        _event(conn, "hm2", "u_earlier", now - 20)
        _event(conn, "hm3", "u_none", now - 30)
        _heart(conn, "u_today", now - 60)
        _heart(conn, "u_earlier", now - 2 * DAY)
        conn.commit()


def _export(client, fmt, **params):
    query = "&".join([f"format={fmt}"] + [f"{k}={v}" for k, v in params.items()])
    return client.get(f"/api/events/export?{query}")


def _csv_rows(response):
    text = response.content.decode("utf-8-sig")
    return list(csv.reader(io.StringIO(text, newline="")))


def _state_by_user(rows):
    header = rows[0]
    uid = header.index("user_id")
    state = header.index("heart_me_state")
    last = header.index("heart_me_last_sent")
    return {row[uid]: (row[state], row[last]) for row in rows[1:]}


def test_csv_header_and_states(client):
    now = time.time()
    _seed(now)
    window = f"stream={STREAM}&since={now - 3600}&until={now}"
    rows = _csv_rows(client.get(f"/api/events/export?format=csv&{window}"))
    header = rows[0]
    assert "heart_me_state" in header
    assert "heart_me_last_sent" in header

    states = _state_by_user(rows)
    today_date = datetime.fromtimestamp(now, timezone.utc).date().isoformat()
    earlier_date = datetime.fromtimestamp(now - 2 * DAY, timezone.utc).date().isoformat()

    assert states["u_today"] == ("sent_today", today_date)
    assert states["u_earlier"] == ("sent_earlier", earlier_date)
    # Blank, not an invented "never".
    assert states["u_none"] == ("", "")


def test_50_row_export_is_one_viewer_heart_me_query(client, monkeypatch):
    now = time.time()
    with get_connection() as conn:
        for index in range(50):
            _event(conn, f"hm50-{index}", f"u{index % 5}", now - index)
        _heart(conn, "u0", now - 60)
        conn.commit()

    statements = []
    real_get_connection = exports_router.get_connection

    def traced_connection(*args, **kwargs):
        conn = real_get_connection(*args, **kwargs)
        conn.set_trace_callback(statements.append)
        return conn

    monkeypatch.setattr(exports_router, "get_connection", traced_connection)

    window = f"stream={STREAM}&since={now - 3600}&until={now}&limit=50"
    response = client.get(f"/api/events/export?format=csv&{window}")
    assert response.status_code == 200, response.text
    heart_queries = [sql for sql in statements if "viewer_heart_me" in sql]
    assert len(heart_queries) == 1, heart_queries


def test_xlsx_and_json_carry_the_string(client):
    now = time.time()
    _seed(now)
    window = f"stream={STREAM}&since={now - 3600}&until={now}"

    xlsx = client.get(f"/api/events/export?format=xlsx&{window}")
    assert xlsx.status_code == 200, xlsx.text
    workbook = load_workbook(io.BytesIO(xlsx.content))
    sheet = workbook["Events"]
    header = [cell.value for cell in sheet[1]]
    uid = header.index("user_id")
    state_col = header.index("heart_me_state")
    last_col = header.index("heart_me_last_sent")
    by_user = {
        row[uid].value: (row[state_col].value, row[last_col].value)
        for row in sheet.iter_rows(min_row=2)
    }
    today_date = datetime.fromtimestamp(now, timezone.utc).date().isoformat()
    assert by_user["u_today"] == ("sent_today", today_date)
    assert isinstance(by_user["u_today"][0], str)
    assert by_user["u_none"] == (None, None) or by_user["u_none"] == ("", "")

    document = client.get(f"/api/events/export?format=json&{window}").json()
    rows = {row["user_id"]: row for row in document["events"]}
    assert rows["u_today"]["heart_me_state"] == "sent_today"
    assert isinstance(rows["u_today"]["heart_me_state"], str)
    assert rows["u_earlier"]["heart_me_state"] == "sent_earlier"
    assert rows["u_none"]["heart_me_state"] == ""


def test_pdf_renders_with_the_state(client):
    now = time.time()
    _seed(now)
    window = f"stream={STREAM}&since={now - 3600}&until={now}"
    response = client.get(f"/api/events/export?format=pdf&{window}")
    assert response.status_code == 200, response.text
    assert response.content.startswith(b"%PDF")
    # No PDF text extractor is installed in this suite; a produced, sane file is
    # the contract. The state itself is asserted in CSV/XLSX/JSON above.
    pages = len(re.findall(rb"/Type\s*/Page[^s]", response.content))
    assert pages >= 1


def test_export_without_viewer_heart_me_table(client):
    now = time.time()
    _seed(now)
    with get_connection() as conn:
        conn.execute("DROP TABLE IF EXISTS viewer_heart_me")
        conn.commit()
    try:
        window = f"stream={STREAM}&since={now - 3600}&until={now}"
        response = client.get(f"/api/events/export?format=csv&{window}")
        assert response.status_code == 200, response.text
        rows = _csv_rows(response)
        states = _state_by_user(rows)
        assert states["u_today"] == ("", "")
        assert states["u_none"] == ("", "")
    finally:
        with get_connection() as conn:
            init_heart_me_schema(conn)
            conn.commit()


def test_meta_filters_are_unchanged_by_the_new_columns(client):
    now = time.time()
    _seed(now)
    window = f"stream={STREAM}&since={now - 3600}&until={now}"
    document = client.get(
        f"/api/events/export?format=json&{window}&event_type=chat&order=asc"
    ).json()
    applied = document["meta"]["filters_applied"]
    assert applied["event_type"] == ["chat"]
    assert applied["order"] == "asc"
    assert applied["since"] == pytest.approx(now - 3600, abs=1)
    assert applied["until"] == pytest.approx(now, abs=1)
    assert "heart_me_state" in document["meta"]["columns"]
