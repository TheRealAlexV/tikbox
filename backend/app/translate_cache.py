"""Durable (SQLite) translation cache for TikBox chat.

Why this exists
---------------
The value here is continuity, not repeat hits.  Measured on 1,465 real chat
messages, only about 5% of engine-bound lines repeat; the saving is not the
point.  The point is restarts and page reloads: ``app.translate`` keeps a
short-lived in-process LRU that dies on every gunicorn restart and is not shared
between the four workers, so without this layer a restart or a reconnect
re-translates the whole visible backlog cold and the chat page looks broken.
This module keeps one row per normalised message and target, surviving restarts
and shared by every worker.

Key shape
---------
``key = sha256(normalise(text) + "\\x00" + target + "\\x00" + explicit_source)``.
``normalise()`` lowercases and collapses internal whitespace, so ``"Hello  World"``
and ``"hello world"`` share one row.  Detection is deliberately *not* in the key:
short chat text detects differently from one call to the next, and that used to
fragment the same sentence into several rows and miss on the second call.  The
detected/resolved source is stored as a column, so a hit still reports what
produced the translation; it never fragments the key.

An *explicitly requested* source does fragment the key, because naming the
source can change what the engine is asked: ``auto -> en`` and ``es -> en`` are
different questions and get a row each.  ``auto`` (and any detection) is the
common case and always collapses onto one key.

The stored value is the translation of the original text; normalisation is for
keying only.

Key versioning
--------------
Rows carry ``key_version`` (currently 1).  A database written under the old
``(text, source, target)`` scheme is migrated in place by adding the column with
default 0, and lookups accept only the current version, so a legacy row is never
served.

What is never stored
--------------------
Failures, empty translations, client-side passthroughs ("gg", emoji-only, URLs)
and language pairs the engine reports ``degraded`` (ar/ja).  Degraded output is
known-bad and the engine may improve; caching it for 30 days would freeze bad
text in front of viewers.  That is a deliberate choice: never cache degraded.

Batching
--------
The router does one :func:`lookup_many` (a single ``IN (...)`` SELECT plus the
hit-counter UPDATE) per request, and one :func:`store_many` (one ``executemany``
upsert) for the misses.  No per-item connection is ever opened.
"""

from __future__ import annotations

import hashlib
import sqlite3
import threading
import time
from typing import Any, Iterable, Mapping, Optional

from .config import DB_PATH

TTL_S = 30 * 24 * 3600.0  # successful translations live 30 days
MAX_ROWS = 200_000  # hard cap; least-recently-hit rows are pruned
PRUNE_EVERY = 500  # opportunistic prune trigger, in stored batches
_SEP = "\x00"

# Bump when the key composition or normalisation changes.  Rows of any other
# version are ignored by lookup_many(); they are never served.
KEY_VERSION = 1

_SCHEMA = f"""
CREATE TABLE IF NOT EXISTS translation_cache (
    key TEXT PRIMARY KEY,
    text TEXT NOT NULL,
    source TEXT NOT NULL,
    target TEXT NOT NULL,
    translated TEXT NOT NULL,
    quality TEXT NOT NULL,
    key_version INTEGER NOT NULL DEFAULT {KEY_VERSION},
    created_at REAL NOT NULL,
    last_hit_at REAL,
    hits INTEGER NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS idx_translation_cache_last_hit
    ON translation_cache(last_hit_at);
CREATE TABLE IF NOT EXISTS translation_cache_daily (
    day TEXT PRIMARY KEY,
    lookups INTEGER NOT NULL DEFAULT 0,
    hits INTEGER NOT NULL DEFAULT 0
);
"""

_ready_paths: set[str] = set()
_ready_lock = threading.Lock()
_prune_lock = threading.Lock()
_batches_since_prune = 0


def normalise(text: str) -> str:
    """Keying form of ``text``: lowercase, whitespace runs collapsed, trimmed.

    Deliberately does not strip emoji or punctuation: that changes what the
    engine is asked and buys almost nothing in extra sharing.  The *stored*
    translation is always of the original text.
    """
    return " ".join(text.split()).lower()


def cache_key(text: str, target: str, source: Optional[str] = None) -> str:
    """Durable/in-process key: normalised text + target + explicit source only.

    ``source`` is the caller's *requested* source.  ``None``/``auto`` contributes
    nothing, so two calls for the same text that detect different languages
    share one row.  An explicitly requested source is part of the question and
    stays in the key.
    """
    explicit = "" if source in (None, "", "auto") else str(source)
    raw = _SEP.join((normalise(text), target, explicit))
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def _connect(db_path: Optional[str] = None) -> sqlite3.Connection:
    conn = sqlite3.connect(db_path or DB_PATH)
    conn.row_factory = sqlite3.Row
    return conn


def ensure_schema(conn: sqlite3.Connection, db_path: Optional[str] = None) -> None:
    """Create the cache tables once per process and database path."""
    path = db_path or DB_PATH
    with _ready_lock:
        if path in _ready_paths:
            return
    conn.executescript(_SCHEMA)
    # Legacy DB (old key scheme) predates key_version.  Adding the column with
    # default 0 marks every existing row as a version we refuse to serve.
    columns = {
        row[1] for row in conn.execute("PRAGMA table_info(translation_cache)")
    }
    if "key_version" not in columns:
        conn.execute(
            "ALTER TABLE translation_cache "
            "ADD COLUMN key_version INTEGER NOT NULL DEFAULT 0"
        )
        conn.commit()
    with _ready_lock:
        _ready_paths.add(path)


def _open(db_path: Optional[str] = None) -> sqlite3.Connection:
    conn = _connect(db_path)
    ensure_schema(conn, db_path)
    return conn


def _day(now: float) -> str:
    return time.strftime("%Y-%m-%d", time.gmtime(now))


def _record_daily(conn: sqlite3.Connection, day: str, lookups: int, hits: int) -> None:
    conn.execute(
        """
        INSERT INTO translation_cache_daily (day, lookups, hits)
        VALUES (?, ?, ?)
        ON CONFLICT(day) DO UPDATE SET
            lookups = lookups + excluded.lookups,
            hits = hits + excluded.hits
        """,
        (day, lookups, hits),
    )


def lookup_many(
    entries: Iterable[tuple[str, str, str, str]],
    db_path: Optional[str] = None,
    now: Optional[float] = None,
) -> dict[str, dict[str, Any]]:
    """One SELECT for every ``(key, text, source, target)`` in ``entries``.

    Returns ``{key: row}`` for unexpired rows.  Hits are incremented and stamped
    in the same transaction as the lookup; the daily lookups/hits counters are
    updated there too.
    """
    entries = list(entries)
    if not entries:
        return {}
    now = time.time() if now is None else now
    cutoff = now - TTL_S
    keys = [entry[0] for entry in entries]
    placeholders = ",".join("?" * len(keys))
    conn = _open(db_path)
    try:
        with conn:
            rows = conn.execute(
                f"""
                SELECT key, text, source, target, translated, quality, created_at
                FROM translation_cache
                WHERE key IN ({placeholders})
                  AND key_version = {int(KEY_VERSION)}
                  AND created_at >= ?
                """,
                (*keys, cutoff),
            ).fetchall()
            found = {row["key"]: dict(row) for row in rows}
            if found:
                found_keys = list(found)
                hit_ph = ",".join("?" * len(found_keys))
                conn.execute(
                    f"""
                    UPDATE translation_cache
                    SET hits = hits + 1, last_hit_at = ?
                    WHERE key IN ({hit_ph})
                    """,
                    (now, *found_keys),
                )
            served = sum(1 for key in keys if key in found)
            _record_daily(conn, _day(now), len(keys), served)
        return found
    finally:
        conn.close()


def store_many(
    rows: Iterable[Mapping[str, Any]],
    db_path: Optional[str] = None,
    now: Optional[float] = None,
) -> int:
    """One batched upsert for translations that are worth keeping.

    A row must carry ``key, text, source, target, translated, quality``.  The
    caller is responsible for filtering failures / passthroughs / degraded
    pairs; :func:`is_cacheable` encodes that rule.
    """
    global _batches_since_prune
    rows = list(rows)
    if not rows:
        return 0
    now = time.time() if now is None else now
    payload = [
        (
            row["key"],
            row["text"],
            row["source"],
            row["target"],
            row["translated"],
            row["quality"],
            KEY_VERSION,
            now,
            now,
        )
        for row in rows
    ]
    conn = _open(db_path)
    try:
        with conn:
            conn.executemany(
                """
                INSERT INTO translation_cache
                    (key, text, source, target, translated, quality, key_version,
                     created_at, last_hit_at, hits)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 0)
                ON CONFLICT(key) DO UPDATE SET
                    translated = excluded.translated,
                    quality = excluded.quality,
                    source = excluded.source,
                    key_version = excluded.key_version,
                    created_at = excluded.created_at,
                    last_hit_at = excluded.last_hit_at
                """,
                payload,
            )
        with _prune_lock:
            _batches_since_prune += 1
            due = _batches_since_prune >= PRUNE_EVERY
            if due:
                _batches_since_prune = 0
        if due:
            prune(db_path=db_path, now=now, conn=conn)
        return len(payload)
    finally:
        conn.close()


def is_cacheable(result: Mapping[str, Any]) -> bool:
    """The single source of truth for what may be persisted."""
    if "error" in result:
        return False
    if result.get("passthrough"):
        return False
    if result.get("quality") != "good":
        return False
    translated = result.get("translated")
    if not isinstance(translated, str) or not translated.strip():
        return False
    return True


def prune(
    db_path: Optional[str] = None,
    *,
    max_rows: int = MAX_ROWS,
    now: Optional[float] = None,
    conn: Optional[sqlite3.Connection] = None,
) -> int:
    """Delete expired rows and the least-recently-hit rows above ``max_rows``.

    The cap delete is a single statement (an ``IN`` over an ordered subselect).
    Returns the number of rows removed.
    """
    now = time.time() if now is None else now
    own = conn is None
    conn = conn or _open(db_path)
    try:
        with conn:
            total = conn.execute("SELECT COUNT(*) FROM translation_cache").fetchone()[0]
            excess = max(0, total - max_rows)
            deleted = 0
            if excess:
                cur = conn.execute(
                    """
                    DELETE FROM translation_cache
                    WHERE key IN (
                        SELECT key FROM translation_cache
                        ORDER BY COALESCE(last_hit_at, created_at) ASC
                        LIMIT ?
                    )
                    """,
                    (excess,),
                )
                deleted += cur.rowcount if cur.rowcount > 0 else 0
            cur = conn.execute(
                "DELETE FROM translation_cache WHERE created_at < ?",
                (now - TTL_S,),
            )
            deleted += cur.rowcount if cur.rowcount > 0 else 0
        return deleted
    finally:
        if own:
            conn.close()


def stats(db_path: Optional[str] = None, now: Optional[float] = None) -> dict[str, Any]:
    """Read-only totals for ``GET /api/translate/cache/stats``."""
    now = time.time() if now is None else now
    conn = _open(db_path)
    try:
        entries = conn.execute("SELECT COUNT(*) FROM translation_cache").fetchone()[0]
        row = conn.execute(
            "SELECT lookups, hits FROM translation_cache_daily WHERE day = ?",
            (_day(now),),
        ).fetchone()
        lookups = int(row["lookups"]) if row else 0
        hits = int(row["hits"]) if row else 0
        # Estimate: payload bytes plus a fixed overhead per row/index entry.
        size_bytes = conn.execute(
            """
            SELECT COALESCE(SUM(
                LENGTH(key) + LENGTH(text) + LENGTH(source) + LENGTH(target)
                + LENGTH(translated) + LENGTH(quality) + 64
            ), 0) FROM translation_cache
            """
        ).fetchone()[0]
        return {
            "entries": int(entries),
            "hits_today": hits,
            "lookups_today": lookups,
            "hit_rate_today": round(hits / lookups, 4) if lookups else 0.0,
            "size_bytes": int(size_bytes),
        }
    finally:
        conn.close()


def clear_all(db_path: Optional[str] = None) -> None:
    """Test hook: empty the durable cache without touching the rest of the DB."""
    conn = _open(db_path)
    try:
        with conn:
            conn.execute("DELETE FROM translation_cache")
            conn.execute("DELETE FROM translation_cache_daily")
    finally:
        conn.close()
