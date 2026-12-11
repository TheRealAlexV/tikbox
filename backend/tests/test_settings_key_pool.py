"""Per-key pool monitoring: the daemon's pool state must reach the page.

The daemon reports ``keys_total``, ``keys_available`` and the masked ``key_id``
on each stream status, plus its own per-key budget windows. The registry used to
drop all of it, so the operator could not see which key a stream was on or how
much of the pool was left. These tests pin the passthrough, the render, and the
one thing that must never happen: the raw key reaching the HTML.
"""

from __future__ import annotations

import time

import pytest
from fastapi.testclient import TestClient

from backend.app import config, db
from backend.app.main import app
from backend.app.routers import settings_page
from backend.app.routers.ingest import StreamStatusRegistry, stream_status

OWNER = "owner@example.test"
SECRET = "unit-test-session-secret-0123456789"
RAW_KEY = "euler-raw-secret-value-9999"
MASKED = "eule…9999"


@pytest.fixture
def configured(monkeypatch):
    monkeypatch.setattr(config, "TIKBOX_OWNER_EMAIL", OWNER, raising=False)
    monkeypatch.setattr(config, "TIKBOX_SESSION_SECRET", SECRET, raising=False)


@pytest.fixture
def settings_client():
    with TestClient(app, base_url="https://testserver") as client:
        yield client


@pytest.fixture(autouse=True)
def clean_streams():
    yield
    with db.get_connection() as conn:
        conn.execute("DELETE FROM streams WHERE id <> 'default'")


def _stream_row(status: dict, stream_id: str = "room") -> dict:
    return {
        "id": stream_id,
        "display_name": "Room",
        "streamer_handle": "room",
        "enabled": True,
        "has_key": False,
        "key_last4": None,
        "sort_order": 0,
        "status": status,
    }


# --- Registry passthrough -------------------------------------------------

def test_pool_fields_reach_the_snapshot_and_are_clamped():
    registry = StreamStatusRegistry()
    registry.apply_report(
        [
            {
                "id": "room",
                "state": "connected",
                "keys_total": 2,
                "keys_available": 1,
                "key_id": MASKED,
                "attempts_used_today": 12,
                "attempts_wasted": 4,
            }
        ]
    )
    snapshot = registry.snapshot_one("room")
    assert snapshot["keys_total"] == 2
    assert snapshot["keys_available"] == 1
    assert snapshot["key_id"] == MASKED
    assert snapshot["attempts_wasted"] == 4

    # A malformed frame cannot paste a long value (a leaked key, say) through.
    registry.apply_report([{"id": "room", "key_id": "x" * 200}])
    assert len(registry.snapshot_one("room")["key_id"]) == 32


def test_per_key_array_is_forwarded_and_sanitised():
    registry = StreamStatusRegistry()
    registry.apply_report(
        [
            {
                "id": "room",
                "keys": [
                    {
                        "key_id": MASKED,
                        "remaining_minute": 3,
                        "remaining_hour": 40,
                        "remaining_day": 1470,
                        "attempts_used_today": 30,
                        "streams": ["room"],
                    },
                    "not a dict",
                ],
            }
        ]
    )
    keys = registry.snapshot_one("room")["keys"]
    assert len(keys) == 1
    assert keys[0]["remaining_day"] == 1470
    assert keys[0]["streams"] == ["room"]


# --- Page render ----------------------------------------------------------

def test_page_shows_per_key_row_and_pooled_totals():
    rows = [
        _stream_row(
            {
                "state": "connected",
                "key_id": MASKED,
                "keys_total": 2,
                "keys_available": 2,
                "remaining_minute": 3,
                "remaining_hour": 40,
                "remaining_day": 1470,
                "attempts_used_today": 30,
                "attempts_wasted": 2,
            }
        )
    ]
    html = settings_page._streams_section(rows, None, time.time(), 5)
    assert MASKED in html
    assert "1,470" in html
    assert "30" in html
    assert "across 1 key" in html
    assert "2 of 2 keys available" in html


def test_missing_key_data_renders_one_anonymous_row():
    rows = [_stream_row({"state": "unknown"})]
    html = settings_page._streams_section(rows, None, time.time(), 5)
    assert "no key (anonymous)" in html
    assert "keypool-table" in html


def test_pool_tone_is_green_over_20_percent_amber_under_and_red_at_zero():
    assert settings_page._pool_tone(1470, 1500) == "ok"
    assert settings_page._pool_tone(100, 1500) == "warn"
    assert settings_page._pool_tone(0, 1500) == "bad"


def test_status_payload_carries_the_pool_fields():
    rows = [
        _stream_row(
            {
                "state": "connected",
                "key_id": MASKED,
                "keys_total": 2,
                "keys_available": 1,
                "remaining_day": 1470,
                "attempts_wasted": 3,
            }
        )
    ]
    payload = settings_page.status_payload(rows, time.time())
    stream = payload["streams"][0]
    assert stream["key_id"] == MASKED
    assert stream["keys_total"] == 2
    assert stream["keys_available"] == 1
    assert stream["remaining_day"] == 1470
    assert stream["attempts_wasted"] == 3


def test_budget_section_shows_wasted_attempts():
    rows = [
        _stream_row(
            {
                "state": "backoff",
                "attempts_used_today": 10,
                "attempts_cap": 1500,
                "attempts_wasted": 4,
            }
        )
    ]
    html = settings_page._budget_section(rows, 1500, False)
    assert "4 wasted" in html
    assert "Wasted" in html


def test_rendered_page_never_contains_the_raw_key(configured, settings_client, monkeypatch):
    now = time.time()
    with db.get_connection() as conn:
        conn.execute(
            "INSERT INTO streams (id, display_name, streamer_handle, enabled, euler_api_key, "
            "sort_order, created_at, updated_at) VALUES ('pooled', 'Pooled', 'pooled', 1, ?, 9, ?, ?)",
            (RAW_KEY, now, now),
        )

    original = stream_status.snapshot_one

    def fake_snapshot(sid):
        status = original(sid)
        if sid == "pooled":
            status.update(
                {
                    "state": "connected",
                    "key_id": MASKED,
                    "keys_total": 2,
                    "keys_available": 1,
                    "remaining_minute": 3,
                    "remaining_hour": 40,
                    "remaining_day": 1470,
                    "attempts_used_today": 30,
                    "attempts_wasted": 2,
                }
            )
        return status

    monkeypatch.setattr(stream_status, "snapshot_one", fake_snapshot)
    # The page reads the live registry; stage the same data there too.
    stream_status.apply_report(
        [
            {
                "id": "pooled",
                "state": "connected",
                "key_id": MASKED,
                "keys_total": 2,
                "keys_available": 1,
                "remaining_day": 1470,
                "attempts_used_today": 30,
                "attempts_wasted": 2,
            }
        ]
    )
    try:
        response = settings_client.get("/settings", headers={"X-Auth-Request-Email": OWNER})
    finally:
        stream_status.forget("pooled")
        with db.get_connection() as conn:
            conn.execute("DELETE FROM streams WHERE id = 'pooled'")

    assert response.status_code == 200
    body = response.text
    assert MASKED in body
    # Not just "the mask is present": the staged raw value must be absent from
    # the whole document, including the JSON boot block.
    assert RAW_KEY not in body
