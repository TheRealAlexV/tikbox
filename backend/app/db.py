import os
import sqlite3
import json
import logging
import time
from typing import Any
from .config import DB_PATH

logger = logging.getLogger("tikbox.db")

def init_db(db_path: str = DB_PATH) -> None:
    os.makedirs(os.path.dirname(os.path.abspath(db_path)), exist_ok=True)
    with sqlite3.connect(db_path) as conn:
        conn.execute("PRAGMA journal_mode=WAL;")
        conn.execute("PRAGMA synchronous=NORMAL;")
        cursor = conn.cursor()

        # Events table
        cursor.execute("""
            CREATE TABLE IF NOT EXISTS events (
                id TEXT PRIMARY KEY,
                event_type TEXT NOT NULL,
                timestamp REAL NOT NULL,
                user_id TEXT,
                username TEXT,
                display_name TEXT,
                raw_payload TEXT,
                processed INTEGER DEFAULT 0,
                is_simulated INTEGER DEFAULT 0
            );
        """)

        # events.is_simulated: the simulator clear route used to string-match
        # raw_payload, which also deleted a real comment containing the literal
        # marker and never matched compact JSON. Add the column and backfill it
        # from the stored payloads once, on the upgrade that introduces it.
        event_cols = {row[1] for row in cursor.execute("PRAGMA table_info(events)").fetchall()}
        if "is_simulated" not in event_cols:
            cursor.execute("ALTER TABLE events ADD COLUMN is_simulated INTEGER DEFAULT 0")
            cursor.execute(
                "UPDATE events SET is_simulated = 1 WHERE "
                "(raw_payload LIKE ? OR raw_payload LIKE ?)",
                ('%"is_simulated": true%', '%"is_simulated":true%'),
            )

        # events.stream_id: which stream an event belongs to. Existing rows get
        # 'default' so every old daemon, overlay and Stream Deck key keeps
        # resolving to the single stream they were built against.
        if "stream_id" not in event_cols:
            cursor.execute(
                "ALTER TABLE events ADD COLUMN stream_id TEXT NOT NULL DEFAULT 'default'"
            )

        # Schema version, so the next migration can read where it is instead of
        # inferring it from column probes. Never downgrade a newer value.
        cursor.execute("""
            CREATE TABLE IF NOT EXISTS schema_meta (
                key TEXT PRIMARY KEY,
                value TEXT
            );
        """)
        cursor.execute(
            "INSERT INTO schema_meta (key, value) VALUES ('schema_version', '4') "
            "ON CONFLICT(key) DO UPDATE SET value = excluded.value "
            "WHERE CAST(schema_meta.value AS INTEGER) < 4"
        )

        # Streams. The id 'default' is load-bearing: an absent stream_id maps to
        # it, which is what keeps old clients correct without edits. INSERT OR
        # IGNORE so a restart never duplicates the row or overwrites an edit.
        cursor.execute("""
            CREATE TABLE IF NOT EXISTS streams (
                id TEXT PRIMARY KEY,
                display_name TEXT NOT NULL,
                streamer_handle TEXT NOT NULL,
                enabled INTEGER NOT NULL DEFAULT 1,
                euler_api_key TEXT,
                sort_order INTEGER NOT NULL DEFAULT 0,
                created_at REAL NOT NULL,
                updated_at REAL NOT NULL
            );
        """)
        cursor.execute(
            "CREATE UNIQUE INDEX IF NOT EXISTS idx_streams_streamer_handle "
            "ON streams(streamer_handle)"
        )
        now = time.time()
        handle = (os.getenv("TIKBOX_STREAMER_HANDLE") or "").strip() or "therealalexv"
        cursor.execute(
            "INSERT OR IGNORE INTO streams "
            "(id, display_name, streamer_handle, enabled, sort_order, created_at, updated_at) "
            "VALUES ('default', 'Main', ?, 1, 0, ?, ?)",
            (handle, now, now),
        )

        # User Points / Balances
        cursor.execute("""
            CREATE TABLE IF NOT EXISTS user_points (
                user_id TEXT PRIMARY KEY,
                username TEXT NOT NULL,
                display_name TEXT,
                points INTEGER DEFAULT 0,
                total_diamonds_gifted INTEGER DEFAULT 0,
                last_seen REAL NOT NULL
            );
        """)

        # Gamification / Streaks / Badges
        cursor.execute("""
            CREATE TABLE IF NOT EXISTS gamification (
                user_id TEXT PRIMARY KEY,
                streak_count INTEGER DEFAULT 0,
                highest_combo INTEGER DEFAULT 0,
                badges TEXT DEFAULT '[]',
                level INTEGER DEFAULT 1,
                xp INTEGER DEFAULT 0
            );
        """)

        # Song Requests
        cursor.execute("""
            CREATE TABLE IF NOT EXISTS song_requests (
                id TEXT PRIMARY KEY,
                user_id TEXT NOT NULL,
                username TEXT NOT NULL,
                query TEXT NOT NULL,
                title TEXT,
                url TEXT,
                status TEXT DEFAULT 'pending',
                created_at REAL NOT NULL,
                played_at REAL
            );
        """)

        # Blacklist (words / users / regex / wildcards)
        cursor.execute("""
            CREATE TABLE IF NOT EXISTS blacklist (
                id TEXT PRIMARY KEY,
                type TEXT NOT NULL, -- 'exact', 'wildcard', 'regex'
                pattern TEXT NOT NULL,
                action TEXT NOT NULL DEFAULT 'skip', -- 'skip', 'bleep', 'mask'
                reason TEXT,
                exempt_roles TEXT DEFAULT '[]', -- JSON array of roles e.g. ["vip", "moderator", "admin"]
                created_at REAL NOT NULL
            );
        """)

        # Migrate legacy blacklist schema (older DBs had `value`, no `pattern`,
        # `action` or `exempt_roles`). CREATE TABLE IF NOT EXISTS never alters an
        # existing table, and the legacy `value TEXT NOT NULL` column would block
        # inserts that no longer write it, so rebuild the table in place. Existing
        # data/tikbox.db upgrades without deletion.
        existing_cols = {row[1] for row in cursor.execute("PRAGMA table_info(blacklist)").fetchall()}
        if "pattern" not in existing_cols:
            cursor.execute("ALTER TABLE blacklist ADD COLUMN pattern TEXT NOT NULL DEFAULT ''")
            if "value" in existing_cols:
                cursor.execute(
                    "UPDATE blacklist SET pattern = value "
                    "WHERE (pattern IS NULL OR pattern = '') AND value IS NOT NULL"
                )
        if "action" not in existing_cols:
            cursor.execute("ALTER TABLE blacklist ADD COLUMN action TEXT NOT NULL DEFAULT 'skip'")
        if "exempt_roles" not in existing_cols:
            cursor.execute("ALTER TABLE blacklist ADD COLUMN exempt_roles TEXT DEFAULT '[]'")

        # The legacy `value TEXT NOT NULL` column (or an earlier columns-only
        # half-migration that kept it) blocks inserts that no longer write it.
        # Rebuild the table whenever it is still present, so both pristine legacy
        # DBs and half-migrated ones converge on the new schema.
        if "value" in existing_cols:
            cursor.execute("DROP TABLE IF EXISTS blacklist_legacy_tmp")
            cursor.execute("ALTER TABLE blacklist RENAME TO blacklist_legacy_tmp")
            cursor.execute("""
                CREATE TABLE blacklist (
                    id TEXT PRIMARY KEY,
                    type TEXT NOT NULL,
                    pattern TEXT NOT NULL,
                    action TEXT NOT NULL DEFAULT 'skip',
                    reason TEXT,
                    exempt_roles TEXT DEFAULT '[]',
                    created_at REAL NOT NULL
                );
            """)
            cursor.execute("""
                INSERT INTO blacklist (id, type, pattern, action, reason, exempt_roles, created_at)
                SELECT id, type, pattern, action, reason, exempt_roles, created_at
                FROM blacklist_legacy_tmp
            """)
            cursor.execute("DROP TABLE blacklist_legacy_tmp")

        # Viewer TTS settings / preferences
        cursor.execute("""
            CREATE TABLE IF NOT EXISTS viewer_tts_settings (
                unique_id TEXT PRIMARY KEY,
                voice TEXT NOT NULL DEFAULT 'piper_en',
                pitch REAL DEFAULT 1.0,
                speed REAL DEFAULT 1.0,
                volume REAL DEFAULT 1.0,
                enabled INTEGER DEFAULT 1,
                updated_at REAL NOT NULL
            );
        """)

        # Gamification state (Auctions, Thrones, Wheels, Goals)
        cursor.execute("""
            CREATE TABLE IF NOT EXISTS gamification_state (
                key TEXT PRIMARY KEY,
                value TEXT NOT NULL,
                updated_at REAL NOT NULL
            );
        """)

        # Action Trigger Rules
        cursor.execute("""
            CREATE TABLE IF NOT EXISTS action_rules (
                id TEXT PRIMARY KEY,
                name TEXT NOT NULL,
                condition TEXT NOT NULL,
                actions TEXT NOT NULL, -- JSON list of actions
                enabled INTEGER DEFAULT 1,
                created_at REAL NOT NULL
            );
        """)

        # Overlay Settings
        cursor.execute("""
            CREATE TABLE IF NOT EXISTS overlay_settings (
                key TEXT PRIMARY KEY,
                value TEXT NOT NULL
            );
        """)

        conn.commit()
        logger.info(f"Database initialized in WAL mode at {db_path}")

def get_connection(db_path: str = DB_PATH) -> sqlite3.Connection:
    os.makedirs(os.path.dirname(os.path.abspath(db_path)), exist_ok=True)
    conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL;")
    conn.execute("PRAGMA synchronous=NORMAL;")
    return conn
