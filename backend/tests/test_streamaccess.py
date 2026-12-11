"""Credential primitives for per-stream access codes.

Nothing here reaches into routing. These tests pin the properties an attacker
would have to break: the hash round trip, constant-work rejection when a stream
has no code, the signed cookie's domain separation and expiry, the fail-closed
503 when the signing secret is unset, the failure limiter's window and cap, and
overlay keys being stream-bound and revocable.
"""

from __future__ import annotations

import hashlib
import hmac

import pytest
from fastapi import HTTPException

from backend.app import config, streamaccess
from backend.app.streamaccess import (
    COOKIE_NAME,
    RATE_CAP_SECONDS,
    RATE_MAX_FAILURES,
    RATE_WINDOW_SECONDS,
    SESSION_TTL_SECONDS,
    backoff_seconds,
    clear_failures,
    failure_count,
    hash_code,
    mint_code_session,
    mint_overlay_key,
    note_failure,
    revoke_overlay_key,
    verify_code,
    verify_code_session,
    verify_overlay_key,
)

SECRET = "c" * 64
OTHER_SECRET = "d" * 64
CODE = "correct horse battery staple"


@pytest.fixture
def code_secret(monkeypatch):
    monkeypatch.setattr(config, "TIKBOX_STREAMCODE_SECRET", SECRET)
    monkeypatch.setattr(config, "STREAMCODE_TTL_SECONDS", SESSION_TTL_SECONDS)
    return SECRET


@pytest.fixture(autouse=True)
def _unique_idents():
    """Keep the shared test DB's failure buckets independent per test."""
    import uuid

    return uuid.uuid4().hex


# --- Hashing ------------------------------------------------------------------


def test_hash_verify_round_trip():
    stored = hash_code(CODE)
    assert stored.startswith("scrypt$16384$8$1$")
    assert stored.count("$") == 5
    assert verify_code(CODE, stored) is True
    # The plaintext never appears in the stored value.
    assert CODE not in stored


def test_wrong_code_is_rejected():
    stored = hash_code(CODE)
    assert verify_code("wrong", stored) is False
    assert verify_code("", stored) is False
    assert verify_code(None, stored) is False


def test_dummy_verify_path_never_accepts():
    """A stream with no code rejects every attempt, including a code-shaped one."""
    assert verify_code(CODE, None) is False
    assert verify_code(CODE, "") is False
    assert verify_code(CODE, "not-a-hash") is False
    assert verify_code(CODE, "scrypt$x$y$z$aa$bb") is False
    # Same work as a real verify: the dummy digest exists and is 32 bytes.
    assert len(streamaccess._DUMMY_DIGEST) == streamaccess.KEY_BYTES


def test_each_hash_uses_a_fresh_salt():
    first, second = hash_code(CODE), hash_code(CODE)
    assert first != second
    assert verify_code(CODE, first) and verify_code(CODE, second)


# --- Code session cookie ------------------------------------------------------


def test_cookie_round_trip(code_secret):
    token = mint_code_session("stream-a", 3)
    assert token.count("|") == 3
    session = verify_code_session(token)
    assert session is not None
    assert session.stream_id == "stream-a"
    assert session.code_version == 3


def test_cookie_tampered_by_one_byte_is_rejected(code_secret):
    token = mint_code_session("stream-a", 1)
    stream_id, version, expiry, mac = token.split("|")
    flipped = ("0" if mac[0] != "0" else "1") + mac[1:]
    assert verify_code_session("|".join([stream_id, version, expiry, flipped])) is None
    # Flipping the stream id also breaks the MAC.
    assert verify_code_session("|".join(["stream-b", version, expiry, mac])) is None


def test_cookie_expiry_is_enforced(code_secret):
    token = mint_code_session("stream-a", 1, now=1000)
    assert verify_code_session(token, now=1000 + SESSION_TTL_SECONDS - 1) is not None
    assert verify_code_session(token, now=1000 + SESSION_TTL_SECONDS) is None
    assert verify_code_session(token, now=1000 + SESSION_TTL_SECONDS + 60) is None


def test_cookie_signed_for_another_family_is_rejected(code_secret, monkeypatch):
    """A token built with the streamer domain/secret must not verify here."""
    expiry = str(10_000)
    message = b"streamer\x00v1\x00" + b"stream-a" + b"|" + b"1" + b"|" + expiry.encode()
    foreign_mac = hmac.new(SECRET.encode(), message, hashlib.sha256).hexdigest()
    assert verify_code_session(f"stream-a|1|{expiry}|{foreign_mac}") is None

    # And a cookie signed with a *different* secret fails even with the right domain.
    good = mint_code_session("stream-a", 1)
    monkeypatch.setattr(config, "TIKBOX_STREAMCODE_SECRET", OTHER_SECRET)
    assert verify_code_session(good) is None


def test_unset_secret_is_503(monkeypatch):
    monkeypatch.setattr(config, "TIKBOX_STREAMCODE_SECRET", "")
    with pytest.raises(HTTPException) as excinfo:
        mint_code_session("stream-a", 1)
    assert excinfo.value.status_code == 503
    assert streamaccess.secret_configured() is False
    assert verify_code_session("anything") is None


def test_cookie_name_is_stable():
    assert COOKIE_NAME == "tikbox_streamcode"


# --- Failure limiter ----------------------------------------------------------


def test_rate_limiter_window_and_backoff(_unique_idents):
    ident = _unique_idents
    now = 100_000.0
    for i in range(RATE_MAX_FAILURES):
        assert note_failure(streamaccess.SCOPE_CODE, ident, now=now + i) == 0.0

    # The sixth failure starts the delay, doubling with each extra failure.
    first_delay = note_failure(streamaccess.SCOPE_CODE, ident, now=now + 10)
    assert first_delay == 2.0
    assert note_failure(streamaccess.SCOPE_CODE, ident, now=now + 11) == 4.0
    assert backoff_seconds(streamaccess.SCOPE_CODE, ident, now=now + 12) == 4.0

    # Capped, never a permanent lockout.
    for i in range(20):
        note_failure(streamaccess.SCOPE_CODE, ident, now=now + 20 + i)
    assert backoff_seconds(streamaccess.SCOPE_CODE, ident, now=now + 41) == RATE_CAP_SECONDS

    # Once the window slides past the failures the bucket is clean again.
    later = now + RATE_WINDOW_SECONDS + 60
    assert failure_count(streamaccess.SCOPE_CODE, ident, now=later) == 0
    assert backoff_seconds(streamaccess.SCOPE_CODE, ident, now=later) == 0.0

    clear_failures(streamaccess.SCOPE_CODE, ident)


def test_rate_limiter_buckets_are_independent(_unique_idents):
    ident = _unique_idents
    now = 200_000.0
    for i in range(RATE_MAX_FAILURES + 1):
        note_failure(streamaccess.SCOPE_IP, ident, now=now + i)
    assert backoff_seconds(streamaccess.SCOPE_IP, ident, now=now + 6) > 0
    assert backoff_seconds(streamaccess.SCOPE_CODE, ident, now=now + 6) == 0.0
    clear_failures(streamaccess.SCOPE_IP, ident)


# --- Overlay keys -------------------------------------------------------------


def _stream_id(name: str) -> str:
    import uuid

    return f"{name}-{uuid.uuid4().hex[:12]}"


def test_overlay_key_mint_verify_revoke():
    stream_id = _stream_id("overlay")
    token = mint_overlay_key(stream_id)
    assert len(token) == 64
    int(token, 16)  # hex

    assert verify_overlay_key(token) == stream_id
    assert verify_overlay_key(token, purpose="overlay") == stream_id

    assert revoke_overlay_key(stream_id) == 1
    assert verify_overlay_key(token) is None
    assert revoke_overlay_key(stream_id) == 0  # idempotent


def test_overlay_key_of_a_never_matches_b():
    a, b = _stream_id("a"), _stream_id("b")
    token_a = mint_overlay_key(a)
    token_b = mint_overlay_key(b)
    assert verify_overlay_key(token_a) == a
    assert verify_overlay_key(token_b) == b
    assert verify_overlay_key("deadbeef" * 8) is None
    assert verify_overlay_key("") is None
    assert verify_overlay_key(None) is None


def test_new_key_revokes_the_previous_one():
    stream_id = _stream_id("rotate")
    old = mint_overlay_key(stream_id)
    new = mint_overlay_key(stream_id)
    assert verify_overlay_key(new) == stream_id
    assert verify_overlay_key(old) is None


def test_overlay_key_is_stored_hashed_only():
    from backend.app.db import get_connection

    stream_id = _stream_id("hashed")
    token = mint_overlay_key(stream_id)
    with get_connection() as conn:
        row = conn.execute(
            "SELECT token_sha256 FROM stream_overlay_keys WHERE stream_id = ?",
            (stream_id,),
        ).fetchone()
    assert row is not None
    assert row["token_sha256"] == hashlib.sha256(token.encode()).hexdigest()
    assert row["token_sha256"] != token
