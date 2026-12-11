"""Ingest diagnostics on ``/settings``: the counters must be visible as numbers.

The daemon tallies a set of counters that answer "is this code path alive at
all": timestamp fallbacks, emote normalisation, unclassified social messages,
refunded attempts, wasted attempts, key switches and the pool-wide guards. None
of them reached the page, so a silently dead path looked exactly like a healthy
one. These tests pin the passthrough, the render, the two colour rules, and the
em-dash rule that keeps "not reported" apart from "zero".
"""

from __future__ import annotations

import hashlib
import re
import time
from datetime import datetime, timezone

import pytest
from fastapi.testclient import TestClient

from backend.app import config, db
from backend.app.main import app
from backend.app.routers import settings_page
from backend.app.routers.ingest import StreamStatusRegistry, stream_status

OWNER = "owner@example.test"
SECRET = "unit-test-session-secret-0123456789"
RAW_KEY = "euler-raw-secret-value-8f3a"

#: Every diagnostic cell in the rendered sub-block: ``<td data-diag="name">text``.
CELL = re.compile(r'<td data-diag="([a-z_\-]+)"([^>]*)>([^<]*)</td>')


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


def _cells(html: str) -> dict[str, str]:
    return {m.group(1): m.group(3) for m in CELL.finditer(html)}


def _attrs(html: str) -> dict[str, str]:
    return {m.group(1): m.group(2) for m in CELL.finditer(html)}


def _diag_block(html: str) -> str:
    """Just the diagnostics sub-block, so tone assertions cannot catch a chip."""
    start = html.find("Diagnostics")
    assert start != -1, "the streams section renders a Diagnostics sub-block"
    return html[start:]


HEALTHY = {
    "state": "connected",
    "timestamp_fallbacks": 0,
    "emote_events": 41,
    "emote_malformed": 1,
    "emote_url_rejected": 2,
    "social_unclassified": 3,
    "refunded_today": 4,
    "attempts_wasted": 5,
    "attempts_wasted_by_class": {"auth": 3, "rate_limited": 2},
    "switches_today": 6,
    "switch_cap_reached": False,
    "pool_attempts_hour": 7,
    "pool_ceiling": 60,
    "pool_cooled_down": False,
    "pool_cooled_until": None,
}


# --- Registry passthrough -------------------------------------------------

def test_counters_reach_the_snapshot_and_missing_stays_none():
    registry = StreamStatusRegistry()
    registry.apply_report([dict(HEALTHY, id="room")])
    snapshot = registry.snapshot_one("room")

    for name in (
        "timestamp_fallbacks",
        "emote_events",
        "emote_malformed",
        "emote_url_rejected",
        "social_unclassified",
        "refunded_today",
        "switches_today",
        "pool_attempts_hour",
        "pool_ceiling",
    ):
        assert snapshot[name] == HEALTHY[name], name
    assert snapshot["attempts_wasted_by_class"] == {"auth": 3, "rate_limited": 2}
    assert snapshot["switch_cap_reached"] is False
    assert snapshot["pool_cooled_down"] is False

    # An older daemon sends nothing: the registry must say None, not zero, so
    # the page can tell "never reported" from "reported zero".
    registry.apply_report([{"id": "room", "state": "connected"}])
    snapshot = registry.snapshot_one("room")
    for name in ("timestamp_fallbacks", "emote_malformed", "refunded_today"):
        assert snapshot[name] is None, name
    assert snapshot["switch_cap_reached"] is None
    assert snapshot["attempts_wasted_by_class"] == {}


# --- Render: numbers ------------------------------------------------------

def test_every_counter_is_rendered_with_its_number():
    html = settings_page._streams_section(
        [_stream_row(dict(HEALTHY))], None, time.time(), 5
    )
    cells = _cells(html)

    assert cells["timestamp_fallbacks"] == "0"
    assert cells["emote_events"] == "41"
    assert cells["emote_malformed"] == "1"
    assert cells["emote_url_rejected"] == "2"
    assert cells["social_unclassified"] == "3"
    assert cells["refunded_today"] == "4"
    assert cells["attempts_wasted"] == "5"
    assert cells["switches_today"] == "6"
    assert cells["pool_attempts"] == "7 / 60"


def test_wasted_by_class_splits_the_total():
    html = settings_page._streams_section(
        [_stream_row(dict(HEALTHY))], None, time.time(), 5
    )
    assert _cells(html)["attempts_wasted_by_class"] == "auth 3 · rate_limited 2"


def test_absent_counters_render_an_em_dash_not_a_zero():
    html = settings_page._streams_section(
        [_stream_row({"state": "connected"})], None, time.time(), 5
    )
    cells = _cells(html)
    for name in (
        "timestamp_fallbacks",
        "emote_events",
        "emote_malformed",
        "emote_url_rejected",
        "social_unclassified",
        "refunded_today",
        "attempts_wasted",
        "attempts_wasted_by_class",
        "switches_today",
        "pool_attempts",
        "pool_cooled",
    ):
        assert cells[name] == "—", name
        assert "0" not in cells[name], name


# --- Render: the only two tones ------------------------------------------

COOLED_UNTIL = datetime(2026, 12, 10, 0, 42, tzinfo=timezone.utc).timestamp()


def test_cooled_pool_renders_the_deadline_in_plain_words_and_the_bad_tone():
    status = dict(
        HEALTHY,
        pool_cooled_down=True,
        pool_cooled_until=COOLED_UNTIL,
        pool_attempts_hour=60,
    )
    now = COOLED_UNTIL - 600
    html = settings_page._streams_section([_stream_row(status)], None, now, 5)

    assert _cells(html)["pool_cooled"] == "cooled until 00:42"
    assert "bad" in _attrs(html)["pool_cooled"]


def test_switch_cap_renders_the_warn_tone():
    status = dict(HEALTHY, switches_today=12, switch_cap_reached=True)
    html = settings_page._streams_section([_stream_row(status)], None, time.time(), 5)

    assert _cells(html)["switch_cap_reached"] == "reached"
    assert "warn" in _attrs(html)["switch_cap_reached"]


def test_an_all_zero_stream_renders_no_warn_or_bad_tone():
    zeroed = {k: 0 for k in HEALTHY if isinstance(HEALTHY[k], int)}
    zeroed.update(
        state="connected",
        attempts_wasted_by_class={},
        switch_cap_reached=False,
        pool_cooled_down=False,
        pool_cooled_until=None,
    )
    html = settings_page._streams_section([_stream_row(zeroed)], None, time.time(), 5)
    block = _diag_block(html)

    assert 'class="warn"' not in block
    assert 'class="bad"' not in block
    assert _cells(html)["timestamp_fallbacks"] == "0"
    assert _cells(html)["emote_events"] == "0"


# --- Page render: no key material ----------------------------------------

def test_page_render_does_not_leak_key_material(configured, settings_client):
    digest = hashlib.sha256(RAW_KEY.encode("utf-8")).hexdigest()[:12]
    stream_status.apply_report(
        [
            {
                "id": "leaky",
                "state": "connected",
                "emote_events": 1,
                "pool_cooled_down": True,
                "pool_cooled_until": (time.time() + 600) * 1000,
            }
        ]
    )
    try:
        with db.get_connection() as conn:
            conn.execute(
                "INSERT INTO streams (id, display_name, streamer_handle, enabled, "
                "sort_order, euler_api_key, created_at, updated_at) "
                "VALUES ('leaky', 'Leaky', 'leaky', 1, 1, ?, ?, ?)",
                (RAW_KEY, time.time(), time.time()),
            )
        response = settings_client.get("/settings", headers={"X-Auth-Request-Email": OWNER})
    finally:
        stream_status.forget("leaky")
        with db.get_connection() as conn:
            conn.execute("DELETE FROM streams WHERE id = 'leaky'")

    assert response.status_code == 200
    body = response.text
    assert "Diagnostics" in body
    assert "cooled until" in body
    assert RAW_KEY not in body
    assert digest not in body
