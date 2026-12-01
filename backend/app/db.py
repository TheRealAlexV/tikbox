import os
import re
import sqlite3
import json
import logging
import shutil
import time
from typing import Any
from .config import DB_PATH

logger = logging.getLogger("tikbox.db")


# -------------------------------------------------------------
# Schema 5: points and gamification are keyed per stream
# -------------------------------------------------------------

# Global -> per-stream is the cheap direction to ship because it can be undone
# with a SUM at read time; the reverse split can never be reconstructed. The
# rebuild below is therefore the irreversible step and is written to leave the
# database untouched unless every part of it succeeds.

_PER_STREAM_SCHEMA_KEY = "points_per_stream"

# (table, DDL for the replacement, old columns to carry over). Inserting the
# old columns by name (not position) means a table that gained a column since
# this migration was written still copies correctly.
_PER_STREAM_REBUILDS = (
    (
        "user_points",
        """
        CREATE TABLE user_points_v5 (
            stream_id TEXT NOT NULL DEFAULT 'default',
            user_id TEXT NOT NULL,
            username TEXT NOT NULL,
            display_name TEXT,
            points INTEGER DEFAULT 0,
            total_diamonds_gifted INTEGER DEFAULT 0,
            last_seen REAL NOT NULL,
            PRIMARY KEY (stream_id, user_id)
        )
        """,
        ("user_id", "username", "display_name", "points",
         "total_diamonds_gifted", "last_seen"),
    ),
    (
        "gamification",
        """
        CREATE TABLE gamification_v5 (
            stream_id TEXT NOT NULL DEFAULT 'default',
            user_id TEXT NOT NULL,
            streak_count INTEGER DEFAULT 0,
            highest_combo INTEGER DEFAULT 0,
            badges TEXT DEFAULT '[]',
            level INTEGER DEFAULT 1,
            xp INTEGER DEFAULT 0,
            PRIMARY KEY (stream_id, user_id)
        )
        """,
        ("user_id", "streak_count", "highest_combo", "badges", "level", "xp"),
    ),
)

_LEGACY_USER_CONFLICT = re.compile(r"ON\s+CONFLICT\s*\(\s*user_id\s*\)", re.IGNORECASE)


def _meta_value(conn: sqlite3.Connection, key: str) -> Any:
    row = conn.execute("SELECT value FROM schema_meta WHERE key = ?", (key,)).fetchone()
    return row[0] if row else None


def _set_meta(conn: sqlite3.Connection, key: str, value: str) -> None:
    conn.execute(
        "INSERT INTO schema_meta (key, value) VALUES (?, ?) "
        "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
        (key, value),
    )


def _table_columns(conn: sqlite3.Connection, table: str):
    exists = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?", (table,)
    ).fetchone()
    if not exists:
        return None
    return [row[1] for row in conn.execute(f"PRAGMA table_info({table})").fetchall()]


def migrate_points_per_stream(
    conn: sqlite3.Connection, db_path: str = DB_PATH, *, _fail_after: str = ""
) -> bool:
    """Rebuild user_points and gamification with a (stream_id, user_id) key.

    Idempotent: guarded by schema_meta, so the second call is a no-op. The
    rebuild copies the database file first and then runs inside a single
    transaction; a raise (including the test-only ``_fail_after`` injection)
    rolls everything back and leaves the old tables and rows intact.

    Safe to call on a database that predates schema_meta entirely: the guard
    table is created here if it is missing.

    Returns True when the rebuild ran, False when nothing needed doing.
    """
    conn.execute(
        "CREATE TABLE IF NOT EXISTS schema_meta (key TEXT PRIMARY KEY, value TEXT)"
    )
    if _meta_value(conn, _PER_STREAM_SCHEMA_KEY) == "1":
        return False

    pending = []
    for table, ddl, columns in _PER_STREAM_REBUILDS:
        present = _table_columns(conn, table)
        if present is None or "stream_id" in present:
            continue
        pending.append((table, ddl, [c for c in columns if c in present]))

    if not pending:
        # Fresh database: the CREATE TABLE above already wrote the new shape.
        _set_meta(conn, _PER_STREAM_SCHEMA_KEY, "1")
        return False

    # Real file copy, not a rename: the backup must survive a failed rebuild.
    backup_path = f"{db_path}.bak-pre-streams"
    try:
        conn.commit()  # release the write lock so the checkpoint can flush WAL
        conn.execute("PRAGMA wal_checkpoint(FULL)")
        shutil.copy2(db_path, backup_path)
        if os.path.getsize(backup_path) != os.path.getsize(db_path):
            raise OSError("backup size differs from source")
    except OSError as exc:
        raise RuntimeError(
            f"refusing to migrate points: cannot copy {db_path} to "
            f"{backup_path} ({exc})"
        ) from exc

    conn.execute("BEGIN IMMEDIATE")
    try:
        for table, ddl, columns in pending:
            col_list = ", ".join(columns)
            conn.execute(f"DROP TABLE IF EXISTS {table}_v5")
            conn.execute(ddl)
            conn.execute(
                f"INSERT INTO {table}_v5 (stream_id, {col_list}) "
                f"SELECT 'default', {col_list} FROM {table}"
            )
            if _fail_after == table:
                raise RuntimeError(f"injected migration failure at {table}")
            conn.execute(f"DROP TABLE {table}")
            conn.execute(f"ALTER TABLE {table}_v5 RENAME TO {table}")
        _set_meta(conn, _PER_STREAM_SCHEMA_KEY, "1")
        _set_meta(conn, "schema_version", "5")
        conn.commit()
    except BaseException:
        conn.rollback()
        raise

    logger.info(
        "Migrated %s to per-stream keys; backup at %s",
        ", ".join(table for table, _ddl, _cols in pending),
        backup_path,
    )
    return True


def _rewrite_points_upsert(conn: sqlite3.Connection, sql: Any) -> Any:
    """Retarget a legacy ``ON CONFLICT(user_id)`` upsert onto the composite key.

    ``routers/simulator.py`` (out of scope for this phase) inserts with
    ``ON CONFLICT(user_id)``. SQLite rejects a conflict target that does not
    match a unique index, and after the rebuild user_id alone is no longer one.
    The rewrite fires only on that exact clause, only for string SQL, and only
    once the table actually carries stream_id; every other statement, and every
    pre-migration database, passes through untouched.
    """
    if not isinstance(sql, str) or "ON CONFLICT" not in sql.upper():
        return sql
    scoped = getattr(conn, "_txt_points_scoped", None)
    if scoped is None:
        scoped = "stream_id" in {
            row[1]
            for row in sqlite3.Connection.execute(
                conn, "PRAGMA table_info(user_points)"
            ).fetchall()
        }
        conn._txt_points_scoped = scoped
    if not scoped:
        return sql
    return _LEGACY_USER_CONFLICT.sub("ON CONFLICT(stream_id, user_id)", sql)


class _CompatCursor(sqlite3.Cursor):
    def execute(self, sql, parameters=()):  # noqa: D401 - mirrors sqlite3 API
        return super().execute(_rewrite_points_upsert(self.connection, sql), parameters)


class _CompatConnection(sqlite3.Connection):
    def cursor(self, factory=_CompatCursor):
        return super().cursor(factory=factory)

    def execute(self, sql, parameters=()):
        return super().execute(_rewrite_points_upsert(self, sql), parameters)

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
        # A database created fresh at the current shape records no migration, so
        # it stays at the last migration it actually applied; the per-stream
        # rebuild below is the one that writes 5.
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

        # User Points / Balances. Keyed per stream: a viewer's balance on one
        # stream must not move when they gift on another. 'default' keeps every
        # single-stream install reading exactly the rows it always did.
        cursor.execute("""
            CREATE TABLE IF NOT EXISTS user_points (
                stream_id TEXT NOT NULL DEFAULT 'default',
                user_id TEXT NOT NULL,
                username TEXT NOT NULL,
                display_name TEXT,
                points INTEGER DEFAULT 0,
                total_diamonds_gifted INTEGER DEFAULT 0,
                last_seen REAL NOT NULL,
                PRIMARY KEY (stream_id, user_id)
            );
        """)

        # Gamification / Streaks / Badges, also per stream.
        cursor.execute("""
            CREATE TABLE IF NOT EXISTS gamification (
                stream_id TEXT NOT NULL DEFAULT 'default',
                user_id TEXT NOT NULL,
                streak_count INTEGER DEFAULT 0,
                highest_combo INTEGER DEFAULT 0,
                badges TEXT DEFAULT '[]',
                level INTEGER DEFAULT 1,
                xp INTEGER DEFAULT 0,
                PRIMARY KEY (stream_id, user_id)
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

        # Points and gamification rows are keyed (stream_id, user_id) as of
        # schema 5. Databases created before that carry one global row per user;
        # rebuild them here, once, with every existing row attributed to the
        # 'default' stream.
        migrate_points_per_stream(conn, db_path)

        conn.commit()
        logger.info(f"Database initialized in WAL mode at {db_path}")

def get_connection(db_path: str = DB_PATH) -> sqlite3.Connection:
    os.makedirs(os.path.dirname(os.path.abspath(db_path)), exist_ok=True)
    conn = sqlite3.connect(db_path, factory=_CompatConnection)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL;")
    conn.execute("PRAGMA synchronous=NORMAL;")
    return conn
