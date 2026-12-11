"""Phase 4 schema tests: stream identity, introduced with no behaviour change.

These call ``app.db.init_db()`` against a path they own, so they never depend on
the session DB the rest of the suite shares.
"""

import sqlite3

from app.db import init_db
from app.models import TikTokEvent


def _columns(conn, table):
    return {row[1]: row for row in conn.execute(f"PRAGMA table_info({table})").fetchall()}


def _streams(conn):
    return conn.execute(
        "SELECT id, display_name, streamer_handle, enabled, euler_api_key, "
        "sort_order, created_at, updated_at FROM streams ORDER BY id"
    ).fetchall()


def test_fresh_db_creates_streams_and_schema_meta(tmp_path):
    db = str(tmp_path / "fresh.db")
    init_db(db)

    with sqlite3.connect(db) as conn:
        streams_cols = _columns(conn, "streams")
        assert set(streams_cols) == {
            "id",
            "display_name",
            "streamer_handle",
            "enabled",
            "euler_api_key",
            "sort_order",
            "created_at",
            "updated_at",
            # Tenancy columns added with the stream access-code foundation.
            "access_code_hash",
            "code_version",
            "access_code_updated_at",
            "overlay_key_required",
            "overlay_local_url",
            # The connector's numeric live room id, learned at connect time and
            # persisted from the status report; the stamp backs room_id_fresh.
            "last_room_id",
            "last_room_id_at",
        }
        assert streams_cols["euler_api_key"][3] == 0  # nullable: NULL means global key
        assert streams_cols["enabled"][4] == "1"
        assert streams_cols["sort_order"][4] == "0"

        # Exactly one seeded row, carrying the load-bearing id.
        rows = _streams(conn)
        assert len(rows) == 1
        row = rows[0]
        assert row[0] == "default"
        assert row[1] == "Main"
        assert row[3] == 1
        assert row[4] is None
        assert row[5] == 0
        assert isinstance(row[6], float) and isinstance(row[7], float)

        # Unique index on the handle really exists.
        indexes = conn.execute("PRAGMA index_list(streams)").fetchall()
        unique_on_handle = [
            idx for idx in indexes
            if idx[2] == 1
            and [c[2] for c in conn.execute(f"PRAGMA index_info({idx[1]})").fetchall()]
            == ["streamer_handle"]
        ]
        assert unique_on_handle

        assert _columns(conn, "schema_meta").keys() == {"key", "value"}
        version = conn.execute(
            "SELECT value FROM schema_meta WHERE key = 'schema_version'"
        ).fetchone()
        assert version == ("8",)

        # events gained stream_id, NOT NULL, defaulting to 'default'.
        events = _columns(conn, "events")
        assert "stream_id" in events
        assert events["stream_id"][3] == 1  # notnull
        assert events["stream_id"][4] == "'default'"


def test_seed_handle_comes_from_env(tmp_path, monkeypatch):
    monkeypatch.setenv("TIKBOX_STREAMER_HANDLE", "someoneelse")
    db = str(tmp_path / "env.db")
    init_db(db)
    with sqlite3.connect(db) as conn:
        assert _streams(conn)[0][2] == "someoneelse"


def test_seed_handle_falls_back_when_env_blank(tmp_path, monkeypatch):
    monkeypatch.setenv("TIKBOX_STREAMER_HANDLE", "   ")
    db = str(tmp_path / "blank.db")
    init_db(db)
    with sqlite3.connect(db) as conn:
        assert _streams(conn)[0][2] == "therealalexv"


def test_init_db_is_idempotent_and_preserves_edits(tmp_path):
    db = str(tmp_path / "twice.db")
    init_db(db)
    init_db(db)

    with sqlite3.connect(db) as conn:
        assert len(_streams(conn)) == 1
        conn.execute("UPDATE streams SET display_name = 'Renamed' WHERE id = 'default'")
        conn.commit()

    init_db(db)  # must not duplicate nor overwrite the operator's edit

    with sqlite3.connect(db) as conn:
        rows = _streams(conn)
        assert len(rows) == 1
        assert rows[0][1] == "Renamed"


def test_migration_adds_stream_id_to_legacy_events(tmp_path):
    db = str(tmp_path / "legacy.db")
    # A pre-stream database: the old events shape, plus one existing row.
    with sqlite3.connect(db) as conn:
        conn.execute("""
            CREATE TABLE events (
                id TEXT PRIMARY KEY,
                event_type TEXT NOT NULL,
                timestamp REAL NOT NULL,
                user_id TEXT,
                username TEXT,
                display_name TEXT,
                raw_payload TEXT,
                processed INTEGER DEFAULT 0,
                is_simulated INTEGER DEFAULT 0
            )
        """)
        conn.execute(
            "INSERT INTO events (id, event_type, timestamp, username) "
            "VALUES ('old-1', 'chat', 1.0, 'viewer')"
        )
        conn.commit()

    init_db(db)

    with sqlite3.connect(db) as conn:
        assert "stream_id" in _columns(conn, "events")
        assert conn.execute(
            "SELECT stream_id FROM events WHERE id = 'old-1'"
        ).fetchone() == ("default",)
        # The stream tables also arrive on the upgrade path.
        assert len(_streams(conn)) == 1


def test_model_defaults_to_default_stream_and_accepts_explicit(monkeypatch):
    event = TikTokEvent(event_type="chat", username="viewer")
    assert event.stream_id == "default"
    named = TikTokEvent(event_type="chat", username="viewer", stream_id="second")
    assert named.stream_id == "second"
