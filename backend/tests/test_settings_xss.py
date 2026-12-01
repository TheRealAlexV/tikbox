"""Security proof for settings_page.py HTML/attribute/JSON escaping.

Verifies that untrusted inputs:
- display_name containing HTML tags/scripts/handlers
- streamer_handle containing HTML tags/scripts/quotes
- last_error containing HTML/script tags and JSON breaks
never render as unescaped/live markup in HTML, attributes, or <script> blocks.
"""

import time
import pytest
from fastapi.testclient import TestClient

from backend.app import auth, config, db
from backend.app.main import app
from backend.app.routers.ingest import stream_status

OWNER = "owner@example.test"
SECRET = "unit-test-session-secret-0123456789"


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


def test_settings_page_xss_prevention(configured, settings_client, monkeypatch):
    # Set up dirty values for stream and last_error
    dirty_display_name = "<img src=x onerror=alert(1)></script><script>alert(4)</script>"
    dirty_handle = '"><script>alert(2)</script>'
    dirty_last_error = "</script><script>alert(3)</script>"
    now = time.time()

    # Insert dirty stream in test db
    with db.get_connection() as conn:
        conn.execute(
            "INSERT INTO streams (id, display_name, streamer_handle, enabled, sort_order, created_at, updated_at) "
            "VALUES ('xss_test', ?, ?, 1, 10, ?, ?)",
            (dirty_display_name, dirty_handle, now, now),
        )

    # Mock ingest stream_status.snapshot_one to include dirty last_error
    original_snapshot_one = stream_status.snapshot_one
    def mock_snapshot_one(sid):
        if sid == "xss_test":
            return {
                "attempts_used_today": 5,
                "last_error": dirty_last_error,
                "last_event_at": None,
                "state": "backoff",
            }
        return original_snapshot_one(sid)

    monkeypatch.setattr(stream_status, "snapshot_one", mock_snapshot_one)

    response = settings_client.get(
        "/settings", headers={"X-Auth-Request-Email": OWNER}
    )
    assert response.status_code == 200
    body = response.text

    # Extract HTML outside of the JSON boot script tag
    parts = body.split('<script type="application/json" id="boot">')
    html_before_boot = parts[0]
    boot_and_after = parts[1].split("</script>", 1)
    boot_json = boot_and_after[0]
    html_after_boot = boot_and_after[1]
    html_markup = html_before_boot + html_after_boot

    # 1. In HTML markup and attributes, raw attack payloads must NOT appear
    assert "<img src=x onerror=alert(1)>" not in html_markup
    assert '"><script>alert(2)</script>' not in html_markup
    assert "</script><script>alert(3)</script>" not in html_markup
    assert "<script>alert(2)</script>" not in html_markup
    assert "<script>alert(3)</script>" not in html_markup
    assert "<script>alert(4)</script>" not in html_markup

    # 2. Escaped safe forms MUST be present in HTML markup
    assert "&lt;img src=x onerror=alert(1)&gt;" in html_markup
    assert "&quot;&gt;&lt;script&gt;alert(2)&lt;/script&gt;" in html_markup
    assert "&lt;/script&gt;&lt;script&gt;alert(3)&lt;/script&gt;" in html_markup

    # 3. In the JSON boot block, </script> must be escaped as <\/script> so it cannot terminate the script block
    assert "</script>" not in boot_json
    assert "</" not in boot_json
    assert "<\\/" in boot_json


def test_settings_page_traceback_sanitization(configured, settings_client, monkeypatch):
    traceback_error = "Traceback (most recent call last):\n  File 'secret/path.py', line 42, in connect\nConnectionRefusedError: Host down"
    original_snapshot_one = stream_status.snapshot_one
    def mock_snapshot_one(sid):
        if sid == "default":
            return {
                "attempts_used_today": 1,
                "last_error": traceback_error,
                "last_event_at": None,
                "state": "backoff",
            }
        return original_snapshot_one(sid)

    monkeypatch.setattr(stream_status, "snapshot_one", mock_snapshot_one)

    response = settings_client.get(
        "/settings", headers={"X-Auth-Request-Email": OWNER}
    )
    assert response.status_code == 200
    body = response.text

    # Internal traceback paths should not be rendered
    assert "File 'secret/path.py'" not in body
    assert "ConnectionRefusedError: Host down" in body
