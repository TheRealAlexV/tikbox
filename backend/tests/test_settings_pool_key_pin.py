"""The credential a stream is actually on, and when the next attempt is due.

Two copy defects, both of which made a working stream read as broken:

  * the Key cell printed "shared key" whenever a stream had no per-stream key,
    naming a ``EULER_API_KEY`` that is empty on the live box while the daemon
    was in fact pinned to a member of the rotating pool (the log said
    ``pinned to Euler key eule…OBjn``);
  * the state chip printed "Retrying" with no schedule through a backoff whose
    ``next_allowed_at`` was already in the status frame, so a 60 s wait read as
    an open-ended one.

The same frame already carried the pin (``key_pinned_at``/``key_pin_age_s``);
the registry dropped it, so the page could not show the age behind "24 h".
"""

from __future__ import annotations

import time

from backend.app.routers import settings_page
from backend.app.routers.ingest import StreamStatusRegistry

#: The masked display id the daemon logs and reports, never the key itself.
MASKED = "eule…OBjn"
PIN_MS = 1_700_000_000_000
NOW = 1_700_000_100.0


def _row(status: dict, stream_id: str = "room", has_key: bool = False) -> dict:
    return {
        "id": stream_id,
        "display_name": "Room",
        "streamer_handle": "room",
        "enabled": True,
        "has_key": has_key,
        "key_last4": "9f3a" if has_key else None,
        "sort_order": 0,
        "status": status,
    }


# --- The Key cell ---------------------------------------------------------

def test_missing_per_stream_key_renders_the_pinned_pool_key():
    cell = settings_page._key_cell(_row({"state": "connected", "key_id": MASKED}))
    assert f"pool key {MASKED}" in cell
    # The lie: "shared key" named a credential that is empty on the live box.
    assert "shared key" not in cell
    # ...and the label explains what "pool key" means.
    assert "rotating Euler keys" in cell
    assert "24 h" in cell


def test_per_stream_key_still_renders_as_it_did():
    cell = settings_page._key_cell(_row({"state": "connected"}, has_key=True))
    assert "9f3a" in cell
    assert "&bull;" in cell
    assert "pool key" not in cell


def test_no_pool_report_claims_neither_a_shared_key_nor_a_pool_key():
    cell = settings_page._key_cell(_row({"state": "unknown"}))
    assert "shared key" not in cell
    assert "pool key" not in cell
    assert "not reported" in cell


def test_pin_age_reaches_the_key_tooltip():
    cell = settings_page._key_cell(
        _row({"state": "connected", "key_id": MASKED, "key_pin_age_s": 5400})
    )
    assert "pinned 1h 30m ago" in cell


# --- The state chip -------------------------------------------------------

def test_backoff_with_a_scheduled_attempt_says_when():
    stream = {
        "enabled": True,
        "status": {
            "state": "backoff",
            "last_failure_class": "rate_limited",
            "next_allowed_at": NOW + 42,
        },
    }
    assert settings_page._live(stream, NOW) == ("Retrying · next attempt in 42s", "warn")
    assert settings_page._live_key(stream, NOW) == "set.state.backoff_in"
    # The wait travels as a phrase of its own, not as the English words the
    # server used, so the browser can word the countdown in its language.
    assert settings_page._live_vars(stream, NOW) == {"wait": {"key": "set.dur.s", "vars": {"n": 42}}}

    html = settings_page._streams_section([_row(stream["status"])], None, NOW, 5)
    assert "next attempt in 42s" in html
    # The number travels with the sentence, so the browser can translate it.
    assert "data-v=" in html


def test_a_passed_deadline_reads_now():
    stream = {"enabled": True, "status": {"state": "backoff", "next_allowed_at": NOW - 5}}
    assert settings_page._live(stream, NOW) == ("Retrying · next attempt now", "warn")
    assert settings_page._live_vars(stream, NOW) == {"wait": {"key": "set.dur.now", "vars": {}}}


def test_no_deadline_keeps_the_plain_word_and_invents_no_countdown():
    stream = {"enabled": True, "status": {"state": "backoff"}}
    assert settings_page._live(stream, NOW) == ("Retrying", "warn")
    assert settings_page._live_key(stream, NOW) == "set.state.backoff"
    assert settings_page._live_vars(stream, NOW) is None

    html = settings_page._streams_section([_row(stream["status"])], None, NOW, 5)
    assert "next attempt" not in html
    assert "None" not in html


def test_a_stream_that_is_not_live_is_still_not_a_retry():
    stream = {"enabled": True, "status": {"state": "backoff", "last_failure_class": "not_live"}}
    assert settings_page._live(stream, NOW) == ("Streamer offline", "off")


def test_polled_payload_carries_the_same_words_the_render_used():
    rows = [_row({"state": "backoff", "next_allowed_at": NOW + 42})]
    stream = settings_page.status_payload(rows, NOW)["streams"][0]
    assert stream["live"] == "Retrying · next attempt in 42s"
    assert stream["live_key"] == "set.state.backoff_in"
    assert stream["live_vars"] == {"wait": {"key": "set.dur.s", "vars": {"n": 42}}}


# --- The status payload ---------------------------------------------------

def test_status_payload_exposes_the_pin_the_daemon_reports():
    registry = StreamStatusRegistry()
    registry.apply_report(
        [
            {
                "id": "pinned",
                "state": "connected",
                "key_id": MASKED,
                "key_pinned_at": PIN_MS,
                "key_pin_age_s": 5400,
            }
        ]
    )
    snapshot = registry.snapshot_one("pinned")
    assert snapshot["key_id"] == MASKED
    # Epoch-ms on the wire, epoch-seconds here, like next_allowed_at.
    assert snapshot["key_pinned_at"] == PIN_MS / 1000.0
    assert snapshot["key_pin_age_s"] == 5400


def test_status_payload_reports_no_pin_as_none_not_zero():
    registry = StreamStatusRegistry()
    registry.apply_report(
        [{"id": "unpinned", "state": "connected", "key_id": MASKED,
          "key_pinned_at": None, "key_pin_age_s": None}]
    )
    snapshot = registry.snapshot_one("unpinned")
    assert snapshot["key_pinned_at"] is None
    assert snapshot["key_pin_age_s"] is None


def test_a_hostile_pin_field_cannot_reach_the_payload():
    registry = StreamStatusRegistry()
    registry.apply_report(
        [{"id": "hostile", "state": "connected", "key_id": MASKED,
          "key_pinned_at": "soon", "key_pin_age_s": -4}]
    )
    snapshot = registry.snapshot_one("hostile")
    assert snapshot["key_pinned_at"] is None
    assert snapshot["key_pin_age_s"] is None


# --- End to end: the registry, not a hand-made dict -----------------------

def test_the_page_shows_the_pinned_pool_key_and_never_claims_a_shared_one():
    from backend.app import db
    from backend.app.routers.ingest import stream_status

    now = time.time()
    with db.get_connection() as conn:
        conn.execute("DELETE FROM streams WHERE id = 'pinned-e2e'")
        conn.execute(
            "INSERT INTO streams (id, display_name, streamer_handle, enabled, "
            "euler_api_key, sort_order, created_at, updated_at) "
            "VALUES ('pinned-e2e', 'Pinned', 'pinned', 1, '', 9, ?, ?)",
            (now, now),
        )
    stream_status.apply_report(
        [
            {
                "id": "pinned-e2e",
                "state": "connected",
                "key_id": MASKED,
                "key_pinned_at": int((now - 3600) * 1000),
                "key_pin_age_s": 3600,
            }
        ]
    )
    try:
        rows, error = settings_page.stream_rows()
    finally:
        stream_status.forget("pinned-e2e")
        with db.get_connection() as conn:
            conn.execute("DELETE FROM streams WHERE id = 'pinned-e2e'")

    assert error is None
    row = next(r for r in rows if r["id"] == "pinned-e2e")
    assert row["has_key"] is False
    html = settings_page._streams_section([row], None, time.time(), 5)
    assert f"pool key {MASKED}" in html
    assert "shared key" not in html
    assert "pinned 1h 0m ago" in html
