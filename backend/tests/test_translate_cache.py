"""Tests for the durable (SQLite) translation cache.

The upstream is never reached: ``FakeSession`` stands in for aiohttp exactly as
in ``test_translate.py``.  Every test starts with an empty cache because the
suite shares one temp database and the conftest clears the cache table per test.
"""

import hashlib
import re
import sqlite3
import time

import aiohttp
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from backend.app import translate
from backend.app import translate_cache
from backend.app.routers import translate as translate_router


DAY = 24 * 3600.0

# Pre-key_version schema, as shipped before the key change.
_OLD_SCHEMA = """
CREATE TABLE translation_cache (
    key TEXT PRIMARY KEY,
    text TEXT NOT NULL,
    source TEXT NOT NULL,
    target TEXT NOT NULL,
    translated TEXT NOT NULL,
    quality TEXT NOT NULL,
    created_at REAL NOT NULL,
    last_hit_at REAL,
    hits INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE translation_cache_daily (
    day TEXT PRIMARY KEY,
    lookups INTEGER NOT NULL DEFAULT 0,
    hits INTEGER NOT NULL DEFAULT 0
);
"""


class FakeResponse:
    def __init__(self, payload):
        self.status = 200
        self._payload = payload

    async def json(self):
        return self._payload

    async def text(self):
        return str(self._payload)

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc_info):
        return


class FakeSession:
    def __init__(self):
        self.translate_handler = lambda q, source, target: f"{target}:{q}"
        self.detect_handler = lambda q: [{"confidence": 95.0, "language": "en"}]
        self.down = False
        self.translate_calls = 0
        self.detect_calls = 0

    def post(self, url, json=None, timeout=None):
        if url.endswith("/detect"):
            self.detect_calls += 1
            if self.down:
                raise aiohttp.ClientConnectionError("down")
            return FakeResponse(self.detect_handler(json["q"]))
        if url.endswith("/translate"):
            self.translate_calls += 1
            if self.down:
                raise aiohttp.ClientConnectionError("down")
            return FakeResponse(
                {
                    "translatedText": self.translate_handler(
                        json["q"], json["source"], json["target"]
                    )
                }
            )
        raise AssertionError(f"unexpected URL {url}")


@pytest.fixture(autouse=True)
def _clean_state():
    translate.reset_state()
    translate_router.reset_limiter()
    translate_router._limiter.clock = time.monotonic
    yield
    translate.reset_state()
    translate_router.reset_limiter()


@pytest.fixture
def fake_session(monkeypatch):
    session = FakeSession()

    async def _fake_get_session():
        return session

    monkeypatch.setattr(translate, "_get_session", _fake_get_session)
    return session


def _client():
    app = FastAPI()
    app.include_router(translate_router.router)
    return TestClient(app)


@pytest.fixture
def api_client():
    return _client()


def _post(client, texts, target="es", source="en"):
    return client.post(
        "/api/translate", json={"texts": texts, "target": target, "source": source}
    )


# --- Miss then durable hit ----------------------------------------------------
def test_miss_then_hit(api_client, fake_session):
    first = _post(api_client, ["hello world"])
    assert first.status_code == 200, first.text
    assert first.json()["results"][0]["cached"] is False
    assert fake_session.translate_calls == 1
    assert translate_cache.stats()["entries"] == 1

    second = _post(api_client, ["hello world"])
    assert second.status_code == 200, second.text
    item = second.json()["results"][0]
    assert item["cached"] is True
    assert item["translated"] == first.json()["results"][0]["translated"]
    assert fake_session.translate_calls == 1, "hit must not reach upstream"


# --- Survives a restart -------------------------------------------------------
def test_persists_across_simulated_restart(fake_session):
    first_app = _client()
    assert _post(first_app, ["persist me"]).json()["results"][0]["cached"] is False
    assert fake_session.translate_calls == 1

    # A "restart" is a fresh app + fresh in-process LRU, same durable DB.
    translate.reset_state()
    second_app = _client()
    item = _post(second_app, ["persist me"]).json()["results"][0]
    assert item["cached"] is True
    assert fake_session.translate_calls == 1


# --- Key includes source ------------------------------------------------------
def test_key_includes_source(api_client, fake_session):
    _post(api_client, ["hola"], source="es")
    _post(api_client, ["hola"], source="auto")  # auto detects "en" upstream
    assert fake_session.translate_calls == 2
    assert translate_cache.stats()["entries"] == 2

    # Both are now durable hits, one row per requested source.
    _post(api_client, ["hola"], source="es")
    _post(api_client, ["hola"], source="auto")
    assert fake_session.translate_calls == 2
    assert translate_cache.stats()["entries"] == 2


# --- Staleness trade is explicit ---------------------------------------------
def test_changed_translation_is_served_from_cache(api_client, fake_session):
    _post(api_client, ["same key"])
    fake_session.translate_handler = lambda q, source, target: "changed upstream"
    item = _post(api_client, ["same key"]).json()["results"][0]
    assert item["cached"] is True
    assert item["translated"] == "es:same key", "cache wins over a changed upstream"
    assert fake_session.translate_calls == 1


# --- Never cached: failures, empty, passthrough, degraded --------------------
def test_failures_and_empty_results_are_not_cached(api_client, fake_session):
    def handler(q, source, target):
        if q == "boom":
            raise aiohttp.ClientConnectionError("upstream died")
        if q == "empty":
            return ""
        return f"{target}:{q}"

    fake_session.translate_handler = handler
    body = _post(api_client, ["boom", "empty", "gg"]).json()
    assert body["results"][0]["error"] in ("translate_failed", "upstream_error")
    assert body["results"][2].get("passthrough") is True
    assert translate_cache.stats()["entries"] == 0

    calls = fake_session.translate_calls
    _post(api_client, ["boom", "empty", "gg"])
    # boom fails again and "empty"/passthrough are never persisted, so the
    # upstream asked again for boom (the passthrough/empty paths short-circuit).
    assert fake_session.translate_calls > calls
    assert translate_cache.stats()["entries"] == 0


def test_degraded_pair_is_not_cached(api_client, fake_session):
    body = _post(api_client, ["some sentence"], target="ja").json()
    assert body["results"][0]["quality"] == "degraded"
    assert translate_cache.stats()["entries"] == 0
    # Drop the in-process LRU (which does hold the result for an hour) to prove
    # the *durable* layer re-attempts degraded pairs after a restart.
    translate.reset_state()
    _post(api_client, ["some sentence"], target="ja")
    assert fake_session.translate_calls == 2, "degraded pairs are re-attempted"


def test_ttl_expiry_is_a_miss():
    now = time.time()
    key = translate_cache.cache_key("old text", "es", "en")
    translate_cache.store_many(
        [
            {
                "key": key,
                "text": "old text",
                "source": "en",
                "target": "es",
                "translated": "viejo",
                "quality": "good",
            }
        ],
        now=now - 31 * DAY,
    )
    assert translate_cache.lookup_many([(key, "old text", "en", "es")], now=now) == {}


# --- Detection does not fragment the key -------------------------------------
def test_detection_drift_shares_one_row(api_client, fake_session):
    fake_session.detect_handler = lambda q: [{"confidence": 95.0, "language": "en"}]
    first = _post(api_client, ["hello there"], source="auto").json()["results"][0]
    assert first["cached"] is False

    # Same sentence, different detection on the second call: measured live chat
    # does exactly this.  It must be a hit, not a second row and a second call.
    fake_session.detect_handler = lambda q: [{"confidence": 95.0, "language": "fr"}]
    second = _post(api_client, ["hello there"], source="auto").json()["results"][0]

    assert second["cached"] is True
    assert fake_session.translate_calls == 1, "drifted detection must not miss"
    assert translate_cache.stats()["entries"] == 1, "one row for one sentence"
    # The resolved source is data a hit still reports; the second detection is
    # simply not consulted on the hit path.
    assert first["source"] == "en"
    assert second["source"] == "en"


# --- Normalisation: case + whitespace share one row --------------------------
def test_case_and_whitespace_variants_share_one_row(api_client, fake_session):
    first = _post(api_client, ["Hello  World"]).json()["results"][0]
    second = _post(api_client, ["hello world"]).json()["results"][0]

    assert first["cached"] is False
    assert second["cached"] is True
    assert fake_session.translate_calls == 1
    assert translate_cache.stats()["entries"] == 1
    # Normalisation keys the row only; the stored value is the translation of
    # the original text and both callers get their own original back.
    assert first["original"] == "Hello  World"
    assert second["original"] == "hello world"
    assert first["translated"] == "es:Hello  World"
    assert isinstance(second["translated"], str) and second["translated"]


# --- Explicit source vs auto: two questions, two rows ------------------------
def test_explicit_source_does_not_share_the_auto_row(api_client, fake_session):
    fake_session.translate_handler = (
        lambda q, source, target: f"{target}:{source}:{q}"
    )
    auto = _post(api_client, ["hola"], source="auto").json()["results"][0]
    explicit = _post(api_client, ["hola"], source="es").json()["results"][0]

    assert auto["cached"] is False
    assert explicit["cached"] is False, "an explicit source may produce other text"
    assert explicit["translated"] != auto["translated"]
    assert fake_session.translate_calls == 2
    assert translate_cache.stats()["entries"] == 2

    again = _post(api_client, ["hola"], source="auto").json()["results"][0]
    assert again["cached"] is True
    assert again["translated"] == auto["translated"]


# --- Version guard -----------------------------------------------------------
def test_legacy_key_scheme_row_is_not_served(tmp_path):
    db_path = str(tmp_path / "legacy.db")
    conn = sqlite3.connect(db_path)
    conn.executescript(_OLD_SCHEMA)
    old_key = hashlib.sha256(b"hola\x00es\x00en").hexdigest()  # old composition
    conn.execute(
        "INSERT INTO translation_cache VALUES (?,?,?,?,?,?,?,?,?)",
        (old_key, "hola", "es", "en", "viejo", "good", time.time(), None, 0),
    )
    conn.commit()
    conn.close()

    new_key = translate_cache.cache_key("hola", "en", "es")
    assert new_key != old_key
    assert (
        translate_cache.lookup_many(
            [(new_key, "hola", "es", "en")], db_path=db_path
        )
        == {}
    )

    # Migration added the column and marked every legacy row version 0.
    conn = translate_cache._connect(db_path)
    try:
        columns = {
            row["name"]
            for row in conn.execute("PRAGMA table_info(translation_cache)")
        }
        assert "key_version" in columns
        row = conn.execute(
            "SELECT key_version FROM translation_cache WHERE key = ?", (old_key,)
        ).fetchone()
        assert row["key_version"] == 0
    finally:
        conn.close()


def test_current_hash_with_stale_version_is_not_served(tmp_path):
    db_path = str(tmp_path / "v0.db")
    key = translate_cache.cache_key("hola", "en", "es")
    translate_cache.store_many(
        [
            {
                "key": key,
                "text": "hola",
                "source": "es",
                "target": "en",
                "translated": "hello",
                "quality": "good",
            }
        ],
        db_path=db_path,
    )
    conn = translate_cache._connect(db_path)
    try:
        with conn:
            conn.execute("UPDATE translation_cache SET key_version = 0")
    finally:
        conn.close()

    assert (
        translate_cache.lookup_many([(key, "hola", "es", "en")], db_path=db_path)
        == {}
    )


# --- Query counts -------------------------------------------------------------
class _CountingConnection:
    def __init__(self, conn, log):
        self._conn = conn
        self._log = log

    def execute(self, sql, params=()):
        self._log.append(sql)
        return self._conn.execute(sql, params)

    def executemany(self, sql, rows):
        self._log.append(sql)
        return self._conn.executemany(sql, rows)

    def executescript(self, script):
        self._log.append(script)
        return self._conn.executescript(script)

    def __enter__(self):
        self._conn.__enter__()
        return self

    def __exit__(self, *exc_info):
        return self._conn.__exit__(*exc_info)

    def close(self):
        self._conn.close()

    def __getattr__(self, name):
        return getattr(self._conn, name)


def test_batch_uses_one_select_and_one_upsert(api_client, fake_session, monkeypatch):
    hits_texts = [f"cached line {i}" for i in range(5)]
    miss_texts = [f"fresh line {i}" for i in range(15)]
    translate_cache.store_many(
        [
            {
                "key": translate_cache.cache_key(text, "es", "en"),
                "text": text,
                "source": "en",
                "target": "es",
                "translated": f"es:{text}",
                "quality": "good",
            }
            for text in hits_texts
        ]
    )

    log = []
    real_connect = translate_cache._connect

    def counting_connect(db_path=None):
        return _CountingConnection(real_connect(db_path), log)

    monkeypatch.setattr(translate_cache, "_connect", counting_connect)
    log.clear()

    body = _post(api_client, hits_texts + miss_texts).json()
    assert [item["cached"] for item in body["results"]] == [True] * 5 + [False] * 15
    assert fake_session.translate_calls == 15

    selects = [sql for sql in log if re.search(r"\bFROM\s+translation_cache\b", sql)]
    upserts = [
        sql for sql in log if re.search(r"\bINTO\s+translation_cache\s*\(", sql)
    ]
    assert len(selects) == 1, f"expected one batched SELECT, saw {len(selects)}"
    assert len(upserts) == 1, f"expected one batched upsert, saw {len(upserts)}"


# --- Pruning ------------------------------------------------------------------
def test_prune_keeps_least_recently_hit_out_and_respects_cap():
    now = time.time()
    keys = []
    rows = []
    for i in range(10):
        text = f"row {i}"
        key = translate_cache.cache_key(text, "es", "en")
        keys.append(key)
        rows.append(
            {
                "key": key,
                "text": text,
                "source": "en",
                "target": "es",
                "translated": f"es:row {i}",
                "quality": "good",
            }
        )
    translate_cache.store_many(rows, now=now)

    # Give each row a distinct recency: row 9 is the most recently hit.
    conn = translate_cache._connect()
    try:
        with conn:
            for i, key in enumerate(keys):
                conn.execute(
                    "UPDATE translation_cache SET last_hit_at = ? WHERE key = ?",
                    (now - (10 - i), key),
                )
    finally:
        conn.close()

    removed = translate_cache.prune(max_rows=5, now=now)
    assert removed == 5
    assert translate_cache.stats(now=now)["entries"] == 5
    conn = translate_cache._connect()
    try:
        survivors = {
            row["key"]
            for row in conn.execute("SELECT key FROM translation_cache").fetchall()
        }
    finally:
        conn.close()
    assert survivors == set(keys[5:]), "the 5 least-recently-hit rows were dropped"


def test_prune_drops_expired_rows():
    now = time.time()
    old = translate_cache.cache_key("expired", "es", "en")
    fresh = translate_cache.cache_key("fresh", "es", "en")
    translate_cache.store_many(
        [
            {
                "key": old,
                "text": "expired",
                "source": "en",
                "target": "es",
                "translated": "x",
                "quality": "good",
            }
        ],
        now=now - 31 * DAY,
    )
    translate_cache.store_many(
        [
            {
                "key": fresh,
                "text": "fresh",
                "source": "en",
                "target": "es",
                "translated": "y",
                "quality": "good",
            }
        ],
        now=now,
    )
    assert translate_cache.prune(now=now) == 1
    assert translate_cache.stats(now=now)["entries"] == 1


# --- Rate limiter still gates cached responses --------------------------------
def test_rate_limiter_applies_to_cached_responses(api_client, fake_session):
    for _ in range(60):
        response = _post(api_client, ["repeat me"])
        assert response.status_code == 200, response.text
    limited = _post(api_client, ["repeat me"])
    assert limited.status_code == 429
    assert limited.json()["detail"]["error"] == "rate_limited"
    assert fake_session.translate_calls == 1, "61 requests, one upstream call"


# --- Stats --------------------------------------------------------------------
def test_stats_counts_hits_and_lookups(api_client, fake_session):
    _post(api_client, ["a line"])
    _post(api_client, ["a line"])
    stats = translate_cache.stats()
    assert stats["entries"] == 1
    assert stats["lookups_today"] == 2
    assert stats["hits_today"] == 1
    assert stats["hit_rate_today"] == 0.5
    assert stats["size_bytes"] > 0
