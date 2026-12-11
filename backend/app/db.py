import os
import sqlite3
import json
import logging
import math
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
            source TEXT NOT NULL DEFAULT 'real',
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
        # Raise to 7 but never lower: this migration runs after the version
        # gate in init_db, and an unconditional write here would drag a newer
        # database (viewer_activity, schema 8) back down to 7 on every start.
        conn.execute(
            "INSERT INTO schema_meta (key, value) VALUES ('schema_version', '7') "
            "ON CONFLICT(key) DO UPDATE SET value = excluded.value "
            "WHERE CAST(schema_meta.value AS INTEGER) < 7"
        )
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
                to_user_id TEXT,
                to_username TEXT,
                to_display_name TEXT,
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

        # events.to_user_id / to_username / to_display_name: who a gift was
        # addressed to. The daemon only started sending these once proto v3's
        # `toUser` was lifted (vendor Patch 5), so every existing gift row stays
        # NULL. That is the honest value: the recipient was never recorded, and
        # backfilling the sender here would silently misattribute guest gifts.
        # No index: the only recipient read today is a windowed GROUP BY over
        # COALESCE(to_user_id, to_username), already served by
        # idx_events_stream_type_time. A (stream_id, to_user_id) index would be
        # written on every gift and read by nothing.
        recipient_cols = {
            row[1] for row in cursor.execute("PRAGMA table_info(events)").fetchall()
        }
        for column in ("to_user_id", "to_username", "to_display_name"):
            if column not in recipient_cols:
                cursor.execute(f"ALTER TABLE events ADD COLUMN {column} TEXT")

        # events indexes for the windowed reads: /api/overlay/event-summary
        # filters on (stream_id, timestamp) for totals and viewers, and on
        # (stream_id, event_type, timestamp) for the gift and chatter tables.
        # Without them each summary is a full scan of a table that grows with
        # every like and comment. IF NOT EXISTS: created on the next start of
        # an existing database without needing a schema-version bump.
        cursor.execute(
            "CREATE INDEX IF NOT EXISTS idx_events_stream_time "
            "ON events (stream_id, timestamp)"
        )
        cursor.execute(
            "CREATE INDEX IF NOT EXISTS idx_events_stream_type_time "
            "ON events (stream_id, event_type, timestamp)"
        )
        # /api/events keyset paging orders by (timestamp, id) and walks the
        # streamless feed newest-first from one ceiling; the second index covers
        # the stream-scoped variant and the stats roll-up that adds event_type.
        # Both are IF NOT EXISTS, created on the next start of an existing DB.
        cursor.execute(
            "CREATE INDEX IF NOT EXISTS idx_events_time_id "
            "ON events (timestamp, id)"
        )
        cursor.execute(
            "CREATE INDEX IF NOT EXISTS idx_events_stream_time_id "
            "ON events (stream_id, timestamp, id)"
        )
        # Read-time name resolution looks up the names already stored for a
        # page's user_ids (WHERE user_id IN (...) AND username <> ''). This
        # index makes that one batched query an index seek per uid instead of a
        # scan of a table that has no TTL. IF NOT EXISTS, so an existing DB
        # gains it on the next start.
        cursor.execute(
            "CREATE INDEX IF NOT EXISTS idx_events_user_name "
            "ON events (user_id, username)"
        )

        # /api/gifts reads every gift frame in a window across all streams.
        # Every existing events index leads with stream_id, so without this the
        # accounting surface is a full table scan whenever the caller omits
        # ?stream=. (event_type, timestamp) is the predicate it actually uses.
        # IF NOT EXISTS: an existing DB gains it on the next start.
        cursor.execute(
            "CREATE INDEX IF NOT EXISTS idx_events_type_time "
            "ON events (event_type, timestamp)"
        )

        # Schema version, so the next migration can read where it is instead of
        # inferring it from column probes. Never downgrade a newer value.
        # A database created fresh at the current shape is already at 8, the
        # version viewer_activity was added at.
        cursor.execute("""
            CREATE TABLE IF NOT EXISTS schema_meta (
                key TEXT PRIMARY KEY,
                value TEXT
            );
        """)
        cursor.execute(
            "INSERT INTO schema_meta (key, value) VALUES ('schema_version', '8') "
            "ON CONFLICT(key) DO UPDATE SET value = excluded.value "
            "WHERE CAST(schema_meta.value AS INTEGER) < 8"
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

        # --- Tenancy columns -------------------------------------------------
        # Added with the ALTER-ADD probe every earlier column uses, so a DB
        # created before tenancy opens cleanly and keeps every row. The defaults
        # are the pre-tenancy truth: no code, code_version 0 (nothing can match
        # a signed cookie), and overlay keys not required.
        stream_cols = _table_columns(conn, "streams") or []
        for column, ddl in (
            ("access_code_hash", "TEXT"),
            ("code_version", "INTEGER NOT NULL DEFAULT 0"),
            ("access_code_updated_at", "REAL"),
            ("overlay_key_required", "INTEGER NOT NULL DEFAULT 0"),
            ("overlay_local_url", "INTEGER NOT NULL DEFAULT 0"),
            # The numeric TikTok live room id the connector learns at connect
            # time. Nullable: a stream never connected (or connected before
            # this column existed) has none, and Euler's details endpoint
            # cannot be called without it. ``last_room_id_at`` stamps the
            # change so the API can report freshness, and is written by the
            # same UPDATE (never on a repeat report).
            ("last_room_id", "TEXT"),
            ("last_room_id_at", "REAL"),
        ):
            if column not in stream_cols:
                cursor.execute(f"ALTER TABLE streams ADD COLUMN {column} {ddl}")

        # Overlay keys are hashed, never stored in clear and never in a cookie.
        # token_sha256 is UNIQUE so one token can never name two streams; the
        # previous_* pair is the rotation grace window (an overlay that reloads
        # mid-rotation still works until previous_valid_until).
        cursor.execute("""
            CREATE TABLE IF NOT EXISTS stream_overlay_keys (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                stream_id TEXT NOT NULL,
                token_sha256 TEXT NOT NULL UNIQUE,
                purpose TEXT NOT NULL DEFAULT 'overlay',
                created_at REAL NOT NULL,
                created_by TEXT,
                revoked_at REAL,
                previous_token_sha256 TEXT,
                previous_valid_until REAL,
                last_used_at REAL,
                last_used_ip TEXT,
                last_used_ua TEXT
            );
        """)
        cursor.execute(
            "CREATE INDEX IF NOT EXISTS idx_stream_overlay_keys_stream "
            "ON stream_overlay_keys (stream_id)"
        )

        # Failed streamcode attempts. SQLite-backed so the limiter survives a
        # restart and needs no in-process state to be correct. Rows older than
        # the window are pruned on write, so the table stays small.
        cursor.execute("""
            CREATE TABLE IF NOT EXISTS stream_access_failures (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                scope TEXT NOT NULL,
                ident TEXT NOT NULL,
                at REAL NOT NULL
            );
        """)
        cursor.execute(
            "CREATE INDEX IF NOT EXISTS idx_stream_access_failures_lookup "
            "ON stream_access_failures (scope, ident, at)"
        )

        # Stream ownership is an ACL, not a `streams` column. Two reasons:
        #   1. It is a grant, not stream configuration. Deleting a row here
        #      revokes a person's access in one statement and leaves the stream
        #      untouched; a nullable column would need the same DELETE followed
        #      by an UPDATE of a row CRUD also writes, i.e. two writers for one
        #      fact.
        #   2. `CREATE TABLE IF NOT EXISTS` adds it to old databases without an
        #      ALTER TABLE, and the UNIQUE constraint makes the mapping 1:1 in
        #      both directions by construction (one owner per stream, one stream
        #      per owner) instead of by convention.
        cursor.execute("""
            CREATE TABLE IF NOT EXISTS stream_owners (
                open_id TEXT PRIMARY KEY,
                stream_id TEXT NOT NULL UNIQUE REFERENCES streams(id),
                granted_at REAL NOT NULL,
                granted_by TEXT
            );
        """)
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
        # source: 'real' (live ingest) or 'sim' (simulator).
        cursor.execute("""
            CREATE TABLE IF NOT EXISTS user_points (
                stream_id TEXT NOT NULL DEFAULT 'default',
                user_id TEXT NOT NULL,
                username TEXT NOT NULL,
                display_name TEXT,
                points INTEGER DEFAULT 0,
                total_diamonds_gifted INTEGER DEFAULT 0,
                last_seen REAL NOT NULL,
                source TEXT NOT NULL DEFAULT 'real',
                PRIMARY KEY (stream_id, user_id)
            );
        """)

        # Migration: add source column to user_points if missing (Schema 6)
        up_cols = {row[1] for row in cursor.execute("PRAGMA table_info(user_points)").fetchall()}
        if "source" not in up_cols:
            cursor.execute("ALTER TABLE user_points ADD COLUMN source TEXT NOT NULL DEFAULT 'real'")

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

        # Point ledger: one row per balance change, so the weekly and "this
        # stream" leaderboards can sum what was earned inside their window
        # instead of filtering a lifetime balance by last_seen. Additive and
        # idempotent; a database migrated from 6 starts with an empty ledger
        # (old balances carry no per-event timestamp to backfill honestly).
        cursor.execute("""
            CREATE TABLE IF NOT EXISTS point_events (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                stream_id TEXT NOT NULL DEFAULT 'default',
                user_id TEXT NOT NULL,
                delta INTEGER NOT NULL,
                created_at REAL NOT NULL
            );
        """)
        cursor.execute(
            "CREATE INDEX IF NOT EXISTS idx_point_events_stream_time "
            "ON point_events (stream_id, created_at)"
        )
        cursor.execute(
            "CREATE INDEX IF NOT EXISTS idx_point_events_user_time "
            "ON point_events (user_id, created_at)"
        )

        # Viewer activity aggregates for the "most likes" / "most comments"
        # overlays. Counters are incremented in the same transaction as the
        # event that produced them (record_event_in_db), so the board never
        # scans the event table, which has no TTL. username/display_name/
        # profile_picture_url are stored here so the read needs one indexed
        # lookup and never a scan of raw_payload for an avatar.
        cursor.execute("""
            CREATE TABLE IF NOT EXISTS viewer_activity (
                stream_id TEXT NOT NULL DEFAULT 'default',
                user_id TEXT NOT NULL,
                username TEXT,
                display_name TEXT,
                profile_picture_url TEXT,
                likes INTEGER NOT NULL DEFAULT 0,
                comments INTEGER NOT NULL DEFAULT 0,
                updated_at TEXT,
                PRIMARY KEY (stream_id, user_id)
            );
        """)
        cursor.execute(
            "CREATE INDEX IF NOT EXISTS idx_viewer_activity_likes "
            "ON viewer_activity (stream_id, likes DESC)"
        )
        cursor.execute(
            "CREATE INDEX IF NOT EXISTS idx_viewer_activity_comments "
            "ON viewer_activity (stream_id, comments DESC)"
        )

        # Live concurrent-viewer count. Another ephemeral signal that must not
        # become an events row: the ingest daemon sends one `viewers` frame per
        # ~3 s per stream, and at that rate the events table would grow ~29k
        # rows/day of data no overlay aggregates. One row per stream is the
        # whole history the operator needs (current + peak).
        cursor.execute(
            """
            CREATE TABLE IF NOT EXISTS stream_viewers (
                stream_id TEXT PRIMARY KEY,
                viewers INTEGER,
                peak INTEGER,
                total_users INTEGER,
                anonymous INTEGER,
                updated_at REAL
            )
            """
        )

        # Arrival sources (member frames): which surface a viewer entered from
        # (`clientEnterSource`) plus the enter type and follower relation. This
        # is durable on purpose — the in-memory probe answered "which labels
        # exist" once and the answer is only useful if a page and an overlay
        # can query a window of it later. It is still not an `events` row: the
        # ingest loop stores an arrival frame here and never broadcasts it, so
        # arrival traffic cannot spam overlays that listen on /ws.
        cursor.execute(
            """
            CREATE TABLE IF NOT EXISTS stream_arrivals (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                stream_id TEXT NOT NULL,
                user_id TEXT,
                username TEXT,
                source TEXT,
                client_type TEXT,
                is_follower INTEGER,
                timestamp REAL NOT NULL
            )
            """
        )
        cursor.execute(
            "CREATE INDEX IF NOT EXISTS idx_arrivals_stream_time "
            "ON stream_arrivals (stream_id, timestamp)"
        )
        cursor.execute(
            "CREATE INDEX IF NOT EXISTS idx_arrivals_source_time "
            "ON stream_arrivals (source, timestamp)"
        )

        # Inferred Heart Me state: one row per (stream, viewer) who has sent the
        # Heart Me gift. Inferred from our own gift history, never from TikTok
        # (nothing on the wire states "heart available today"); the DDL and the
        # reasoning live together in heart_me.py.
        from .heart_me import init_schema as _init_heart_me_schema

        _init_heart_me_schema(cursor)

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

        # Durable translation cache (app/translate_cache.py). Same idempotent
        # CREATE-IF-NOT-EXISTS pattern; the module also self-initialises lazily
        # so request paths work even when init_db() has not run yet (tests).
        from .translate_cache import ensure_schema as _ensure_translation_cache

        _ensure_translation_cache(conn, db_path)

        conn.commit()
        logger.info(f"Database initialized in WAL mode at {db_path}")

def get_connection(db_path: str = DB_PATH) -> sqlite3.Connection:
    os.makedirs(os.path.dirname(os.path.abspath(db_path)), exist_ok=True)
    conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL;")
    conn.execute("PRAGMA synchronous=NORMAL;")
    return conn


def _finite_count(value) -> int | None:
    """An int from a frame field, or None when it is absent or not finite.

    ``bool`` is an int subclass, so it is refused explicitly: a JSON ``true`` is
    not a viewer count. A float is truncated (the proto encodes int64, but a
    future shim may hand over a number) and a string like ``"1234"`` is parsed,
    because the wire carries int64 as a string.
    """
    if value is None or isinstance(value, bool):
        return None
    try:
        num = float(value)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(num):
        return None
    return int(num)


# One upsert per viewers frame. `peak` is MAX(peak, viewers) on every write, so
# it is the highest count seen since the row was created -- per-process and
# window-ish, not a per-session statistic: it is not reset when a stream
# restarts, and two backend processes would each write this single row. It is
# deliberately never lowered, because a peak that follows the current count is
# just the count.
_VIEWERS_UPSERT = """
    INSERT INTO stream_viewers
        (stream_id, viewers, peak, total_users, anonymous, updated_at)
    VALUES (?, ?, ?, ?, ?, ?)
    ON CONFLICT(stream_id) DO UPDATE SET
        viewers = excluded.viewers,
        total_users = COALESCE(excluded.total_users, stream_viewers.total_users),
        anonymous = COALESCE(excluded.anonymous, stream_viewers.anonymous),
        updated_at = excluded.updated_at,
        peak = MAX(COALESCE(stream_viewers.peak, excluded.viewers), excluded.viewers)
"""


def record_viewers_in_db(frame: dict) -> dict | None:
    """Store one ``viewers`` frame; return the stored row, or None if skipped.

    A frame without a usable ``viewers`` count is skipped entirely rather than
    written as 0: 0 claims an empty room, and the summary reports "no data" as
    ``null``, which is the truth. ``total_users`` and ``anonymous`` may be
    absent; the stored value keeps the last known one (COALESCE above).
    """
    if not isinstance(frame, dict):
        return None
    viewers = _finite_count(frame.get("viewers"))
    if viewers is None or viewers < 0:
        return None

    stream_id = frame.get("stream_id") or "default"
    updated_at = frame.get("timestamp")
    try:
        updated_at = float(updated_at)
    except (TypeError, ValueError):
        updated_at = time.time()
    if not math.isfinite(updated_at):
        updated_at = time.time()

    with get_connection() as conn:
        conn.execute(
            _VIEWERS_UPSERT,
            (
                stream_id,
                viewers,
                viewers,
                _finite_count(frame.get("total_users")),
                _finite_count(frame.get("anonymous")),
                updated_at,
            ),
        )
        conn.commit()
        row = conn.execute(
            "SELECT viewers, peak, total_users, anonymous, updated_at "
            "FROM stream_viewers WHERE stream_id = ?",
            (stream_id,),
        ).fetchone()
    return dict(row) if row else None


# -------------------------------------------------------------
# Arrival sources (member frames) — durable, but not events
# -------------------------------------------------------------

def record_arrival_in_db(frame: dict) -> bool:
    """Insert one ``arrival`` frame; return False when it carries no timestamp.

    The ingest loop calls this *before* event validation and deliberately does
    not broadcast the result, so an arrival never reaches ``/ws`` and never
    writes an ``events`` row. A frame without a usable timestamp is refused
    rather than stored at 0.0, which would land it in 1970 and pollute every
    window query.
    """
    timestamp = frame.get("timestamp")
    if isinstance(timestamp, bool) or timestamp is None:
        return False
    try:
        timestamp = float(timestamp)
    except (TypeError, ValueError):
        return False
    if not math.isfinite(timestamp):
        return False

    stream_id = str(frame.get("stream_id") or "default")

    def _text(value):
        if value is None:
            return None
        text = str(value)
        return text or None

    is_follower = frame.get("is_follower")
    if not isinstance(is_follower, bool):
        # The wire may send 0/1; anything else is unknown.
        is_follower = None if is_follower is None else bool(is_follower)

    with get_connection() as conn:
        conn.execute(
            "INSERT INTO stream_arrivals "
            "(stream_id, user_id, username, source, client_type, is_follower, timestamp) "
            "VALUES (?, ?, ?, ?, ?, ?, ?)",
            (
                stream_id,
                _text(frame.get("user_id")),
                _text(frame.get("username")),
                _text(frame.get("source")),
                _text(frame.get("client_type")),
                None if is_follower is None else int(is_follower),
                timestamp,
            ),
        )
        conn.commit()
    return True


# -------------------------------------------------------------
# The numeric live room id, learned by the connector at connect time
# -------------------------------------------------------------

def record_room_id_in_db(stream_id: str, room_id, now: float | None = None) -> bool:
    """Persist ``streams.last_room_id`` but only when the value changed.

    The ingest daemon reports its room id on every status frame (about every
    10 s), so a plain UPDATE would rewrite the row forever and move nothing.
    The WHERE clause makes a repeat report a zero-row statement, which is the
    only honest answer to "did this change?"; ``True`` means this call wrote.

    Returns False for a missing/blank room id or an unknown stream: a status
    frame that did not connect yet carries no room, and stamping ``''`` would
    look like a recorded id to every later read.
    """
    if room_id is None:
        return False
    room_id = str(room_id).strip()
    if not room_id:
        return False
    if now is None:
        now = time.time()
    with get_connection() as conn:
        cursor = conn.execute(
            "UPDATE streams SET last_room_id = ?, last_room_id_at = ? "
            "WHERE id = ? AND (last_room_id IS NULL OR last_room_id <> ?)",
            (room_id, float(now), str(stream_id), room_id),
        )
        conn.commit()
        return cursor.rowcount == 1

def fetch_arrivals(stream_id: str | None, since: float, until: float) -> list[dict]:
    """Every arrival row in ``[since, until]`` for one stream, oldest first.

    Aggregation lives in the router so the arithmetic (shares, per-source
    distinct users) is testable in one place; this function only applies the
    window and the stream filter.
    """
    clauses = ["timestamp >= ?", "timestamp <= ?"]
    params: list[Any] = [since, until]
    if stream_id is not None:
        clauses.append("stream_id = ?")
        params.append(stream_id)
    with get_connection() as conn:
        rows = conn.execute(
            "SELECT stream_id, user_id, username, source, client_type, is_follower, "
            "timestamp FROM stream_arrivals WHERE " + " AND ".join(clauses) +
            " ORDER BY timestamp ASC, id ASC",
            params,
        ).fetchall()
    return [dict(row) for row in rows]
