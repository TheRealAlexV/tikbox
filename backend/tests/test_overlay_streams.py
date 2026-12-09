"""`/api/overlay/streams`: the public, read-only stream list.

The event log's stream picker must be real on the plain listener, where the
operator-gated `/api/streams` is not routed. Stream ids already appear in
`/api/overlay/leaderboard`; handles, settings and counts never may.
"""

import time

import pytest
from fastapi.testclient import TestClient

from backend.app import config
from backend.app.db import get_connection
from backend.app.main import app


@pytest.fixture
def client(monkeypatch, tmp_path):
    monkeypatch.setattr(
        config, "TIKBOX_ADMIN_TOKEN", "test-admin-overlay-streams-0123456789", raising=False
    )
    monkeypatch.setattr(
        config, "TIKBOX_INGEST_TOKEN", "test-ingest-overlay-streams-0123456789", raising=False
    )
    monkeypatch.setattr(config, "STREAM_KEYS_DIR", str(tmp_path / "keys"), raising=False)
    with TestClient(app) as c:
        yield c


def _add_stream(stream_id, sort_order, enabled=1):
    now = time.time()
    with get_connection() as conn:
        conn.execute(
            "INSERT OR IGNORE INTO streams "
            "(id, display_name, streamer_handle, enabled, sort_order, created_at, updated_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?)",
            (stream_id, stream_id, f"{stream_id}_handle", enabled, sort_order, now, now),
        )
        conn.commit()


def _drop_stream(stream_id):
    with get_connection() as conn:
        conn.execute("DELETE FROM streams WHERE id = ?", (stream_id,))
        conn.commit()


def test_public_stream_list_is_ids_and_enabled_only(client):
    _add_stream("zz-later", 2)
    _add_stream("aa-first", 1, enabled=0)
    try:
        response = client.get("/api/overlay/streams")

        assert response.status_code == 200
        rows = response.json()
        assert isinstance(rows, list)
        # The whole contract: two fields, nothing that identifies a person or
        # reveals configuration.
        assert rows, "expected at least the default stream"
        assert all(set(row) == {"id", "enabled"} for row in rows)
        assert all(isinstance(row["enabled"], bool) for row in rows)
        # Same order as the rest of the app: sort_order, then id.
        ids = [row["id"] for row in rows]
        assert ids.index("default") < ids.index("aa-first") < ids.index("zz-later")
        # Disabled streams are listed too, flagged rather than hidden.
        assert next(r for r in rows if r["id"] == "aa-first")["enabled"] is False
    finally:
        _drop_stream("aa-first")
        _drop_stream("zz-later")
