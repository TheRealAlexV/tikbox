"""The overlay hub lets the operator pick the stream an overlay follows.

The failure this guards: an OBS source pinned to a disabled stream showing
frozen numbers. The hub must never offer that stream as a choice.
"""

import re
import time

import pytest
from fastapi.testclient import TestClient

from backend.app import db
from backend.app.main import app
from backend.app.routers.overlay import (
    DISABLED_REASON,
    NO_STREAM_COPY,
    OVERLAY_WIDGETS,
)

client = TestClient(app)


def _add(sid, enabled=1, order=10):
    now = time.time()
    with db.get_connection() as conn:
        conn.execute(
            "INSERT INTO streams (id, display_name, streamer_handle, enabled, "
            "sort_order, created_at, updated_at) VALUES (?, ?, ?, ?, ?, ?, ?)",
            (sid, sid, f"@{sid}", enabled, order, now, now),
        )


@pytest.fixture(autouse=True)
def clean():
    with db.get_connection() as conn:
        before = conn.execute("SELECT enabled FROM streams WHERE id='default'").fetchone()
    yield
    with db.get_connection() as conn:
        conn.execute("DELETE FROM stream_viewers WHERE stream_id <> 'default'")
        conn.execute("DELETE FROM streams WHERE id <> 'default'")
        conn.execute(
            "UPDATE streams SET enabled = ? WHERE id = 'default'",
            (before["enabled"] if before else 1,),
        )


def _set_default(enabled):
    with db.get_connection() as conn:
        conn.execute("UPDATE streams SET enabled = ? WHERE id = 'default'", (enabled,))


def test_hub_marks_the_chosen_stream_and_carries_it_into_links():
    _add("alpha", order=1)
    _add("beta", order=2)
    body = client.get("/overlays/?stream=beta").text
    current = re.findall(r'<a class="stream is-current" href="([^"]+)"', body)
    assert current == ["/overlays/?stream=beta"]
    for widget in OVERLAY_WIDGETS:
        assert f'href="/overlays/{widget}?stream=beta"' in body
        assert f"/overlays/{widget}?stream=alpha" not in body
    # Absolute URL in a readonly field, host taken from the request.
    assert re.search(
        r'<input type="text" readonly value="http://testserver/overlays/alerts\?stream=beta"',
        body,
    )


def test_unknown_stream_falls_back_to_first_enabled():
    _add("alpha", order=-5)
    body = client.get("/overlays/?stream=nope").text
    assert 'href="/overlays/alerts?stream=alpha"' in body


def test_disabled_stream_is_not_selectable_and_says_why():
    _add("alpha", order=1)
    _add("gone", enabled=0, order=2)
    body = client.get("/overlays/?stream=gone").text
    assert 'href="/overlays/?stream=gone"' not in body
    assert "?stream=gone" not in body  # asking for it does not pin the widgets
    disabled = re.search(r'<span class="stream is-disabled"[^>]*>.*?</span></span>', body)
    assert disabled and "gone" in disabled.group(0)
    assert DISABLED_REASON in body
    assert "disabled — no longer ingesting, its overlays will not move" in body


def test_status_word_follows_viewer_freshness():
    _add("fresh", order=1)
    _add("stale", order=2)
    now = time.time()
    with db.get_connection() as conn:
        conn.executemany(
            "INSERT INTO stream_viewers (stream_id, viewers, updated_at) VALUES (?, 1, ?)",
            [("fresh", now - 5), ("stale", now - 3600)],
        )
    body = client.get("/overlays/").text
    assert re.search(r'href="/overlays/\?stream=fresh".*?<span class="word">live</span>', body)
    assert re.search(r'href="/overlays/\?stream=stale".*?<span class="word">offline</span>', body)


def test_no_enabled_stream_renders_one_sentence_and_no_dead_links():
    _set_default(0)
    _add("gone", enabled=0)
    body = client.get("/overlays/").text
    assert NO_STREAM_COPY in body
    assert "?stream=" not in body
    assert 'class="card"' not in body
    assert not re.search(r'<a [^>]*href="/overlays/', body)


def test_stream_names_are_escaped():
    _add('x"><b>', order=1)
    body = client.get("/overlays/").text
    assert "<b>" not in body
