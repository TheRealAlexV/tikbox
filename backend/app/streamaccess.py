"""Per-stream access credentials: the code, its cookie, and overlay keys.

Three things live here and nothing else does -- no routes, so this module is
importable from ``scoping`` without dragging FastAPI routing in:

* **Stream code.** A static per-stream secret, stored only as a scrypt hash.
  ``verify_code`` is constant-time and runs the same work when the stream has no
  code, so a caller cannot tell "no code" from "wrong code" by timing (and thus
  cannot enumerate which streams are protected).
* **Code-session cookie.** ``<stream_id>|<code_version>|<expiry>|<mac>`` signed
  with ``TIKBOX_STREAMCODE_SECRET`` only. The MAC input is domain-separated, so
  a value signed for this family cannot be replayed as an operator or streamer
  session, and the secret is never borrowed from another surface: unset means
  503, exactly like ``streamer_auth``.
* **Overlay keys.** A 256-bit token handed to an OBS browser source. Stored as
  ``sha256(token)`` (never the token, never a cookie); the column is UNIQUE so a
  token can only ever name one stream, and verification is a hashed lookup plus
  a revocation check.

Plus a SQLite-backed failure limiter: 5 failures per 15 min, then an exponential
delay capped at 60 s. There is deliberately no permanent lockout -- a streamer
who fat-fingers a code can always wait the cap out.
"""

from __future__ import annotations

import hashlib
import hmac
import logging
import secrets
import time
from contextlib import closing
from dataclasses import dataclass

from fastapi import HTTPException, Response

from . import config
from .db import get_connection

logger = logging.getLogger("tikbox.streamaccess")

COOKIE_NAME = "tikbox_streamcode"
SESSION_TTL_SECONDS = 8 * 60 * 60

# scrypt parameters. Changing any of these means a format change: the values are
# stored in each hash, so old rows keep verifying after an upgrade.
SCRYPT_N = 2 ** 14
SCRYPT_R = 8
SCRYPT_P = 1
SALT_BYTES = 16
KEY_BYTES = 32

#: Bumped when the payload shape or prefix changes. NUL separators make an
#: accidental match with another family's message impossible.
_DOMAIN = b"streamcode\x00v1\x00"

# One dummy hash, computed once per process, so a stream with no code pays the
# same cost as one that has a code. Constant salt is fine: it only ever hashes a
# fixed dummy string and the result is discarded.
_DUMMY_SALT = b"\x00" * SALT_BYTES
_DUMMY_DIGEST = hashlib.scrypt(
    b"tikbox-dummy-streamcode",
    salt=_DUMMY_SALT,
    n=SCRYPT_N,
    r=SCRYPT_R,
    p=SCRYPT_P,
    dklen=KEY_BYTES,
)

# --- Rate limiter -------------------------------------------------------------
RATE_WINDOW_SECONDS = 15 * 60
RATE_MAX_FAILURES = 5
RATE_CAP_SECONDS = 60.0

# Bucket scopes: one per stream ("code") and one per client IP ("ip").
SCOPE_CODE = "code"
SCOPE_IP = "ip"


# --- Stream code hashing ------------------------------------------------------


def hash_code(code: str, *, salt: bytes | None = None) -> str:
    """Return ``scrypt$n$r$p$salt_hex$hash_hex`` for a stream code."""
    if not isinstance(code, str) or not code:
        raise ValueError("a stream code must be a non-empty string")
    salt = salt if salt is not None else secrets.token_bytes(SALT_BYTES)
    digest = hashlib.scrypt(
        code.encode("utf-8"),
        salt=salt,
        n=SCRYPT_N,
        r=SCRYPT_R,
        p=SCRYPT_P,
        dklen=KEY_BYTES,
    )
    return (
        f"scrypt${SCRYPT_N}${SCRYPT_R}${SCRYPT_P}"
        f"${salt.hex()}${digest.hex()}"
    )


def _parse_hash(stored: str) -> tuple[int, int, int, bytes, bytes] | None:
    parts = stored.split("$")
    if len(parts) != 6 or parts[0] != "scrypt":
        return None
    try:
        n, r, p = int(parts[1]), int(parts[2]), int(parts[3])
        salt = bytes.fromhex(parts[4])
        digest = bytes.fromhex(parts[5])
    except (TypeError, ValueError):
        return None
    if n < 2 or r < 1 or p < 1 or not salt or not digest:
        return None
    return n, r, p, salt, digest


def verify_code(code: str | None, stored: str | None) -> bool:
    """Constant-time check of ``code`` against a stored hash.

    ``stored`` being absent/empty/malformed still costs one scrypt pass (the
    process-wide dummy), so response time does not reveal which streams have a
    code. Returns False in that case -- "no code" never means "any code".
    """
    parsed = _parse_hash(stored) if stored else None
    if parsed is None:
        # Burn the same work a real verify does; compare against the dummy so
        # the branch itself cannot be optimised away.
        hmac.compare_digest(_DUMMY_DIGEST, _DUMMY_DIGEST)
        return False

    n, r, p, salt, expected = parsed
    try:
        actual = hashlib.scrypt(
            (code or "").encode("utf-8"),
            salt=salt,
            n=n,
            r=r,
            p=p,
            dklen=len(expected),
        )
    except (TypeError, ValueError):
        return False
    return hmac.compare_digest(actual, expected)


def code_is_protected(stored: str | None) -> bool:
    """True iff the stream has a usable code hash."""
    return _parse_hash(stored) is not None if stored else False


# --- Code-session cookie ------------------------------------------------------


@dataclass(frozen=True)
class CodeSession:
    """A verified code-session cookie. The DB is still consulted before use."""

    stream_id: str
    code_version: int
    expiry: int


def secret_configured() -> bool:
    return bool(config.TIKBOX_STREAMCODE_SECRET)


def _secret() -> bytes | None:
    value = config.TIKBOX_STREAMCODE_SECRET
    return value.encode("utf-8") if value else None


def _ttl() -> int:
    return int(config.STREAMCODE_TTL_SECONDS or SESSION_TTL_SECONDS)


def _mac(secret: bytes, stream_id: str, version: str, expiry: str) -> str:
    message = (
        _DOMAIN
        + stream_id.encode("utf-8")
        + b"|"
        + version.encode("ascii")
        + b"|"
        + expiry.encode("ascii")
    )
    return hmac.new(secret, message, hashlib.sha256).hexdigest()


def mint_code_session(
    stream_id: str, code_version: int, *, now: float | None = None
) -> str:
    """Sign a cookie value for ``stream_id`` at ``code_version``.

    Raises 503 when ``TIKBOX_STREAMCODE_SECRET`` is unset: there is no fallback
    secret, because a fallback is exactly the coupling domain separation exists
    to prevent.
    """
    secret = _secret()
    if secret is None:
        raise HTTPException(status_code=503, detail="Stream code auth is not configured")
    issued = int(now if now is not None else time.time())
    expiry = str(issued + _ttl())
    version = str(int(code_version))
    mac = _mac(secret, stream_id, version, expiry)
    return f"{stream_id}|{version}|{expiry}|{mac}"


def verify_code_session(
    value: str | None, *, now: float | None = None
) -> CodeSession | None:
    """True-ish parse of a code-session cookie, or None.

    Unset secret means nothing can verify (503 is raised on the mint side, which
    is the only way a cookie comes into existence), so this returns None rather
    than inventing a second status code here.
    """
    secret = _secret()
    if secret is None or not value:
        return None
    parts = value.split("|")
    if len(parts) != 4:
        return None
    stream_id, version, expiry, mac = parts
    if not stream_id or not version.isdigit() or not expiry.isdigit():
        return None
    expected = _mac(secret, stream_id, version, expiry)
    if not hmac.compare_digest(expected, mac):
        return None
    expires_at = int(expiry)
    current = int(now if now is not None else time.time())
    if expires_at <= current:
        return None
    return CodeSession(stream_id=stream_id, code_version=int(version), expiry=expires_at)


def set_code_cookie(response: Response, token: str) -> None:
    response.set_cookie(
        key=COOKIE_NAME,
        value=token,
        max_age=_ttl(),
        httponly=True,
        samesite="lax",
        path="/",
    )


def clear_code_cookie(response: Response) -> None:
    response.delete_cookie(key=COOKIE_NAME, path="/")


# --- Overlay keys -------------------------------------------------------------


def _sha256_hex(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def mint_overlay_key(
    stream_id: str,
    *,
    purpose: str = "overlay",
    created_by: str | None = None,
    now: float | None = None,
) -> str:
    """Mint a 32-byte overlay token, store its hash, return the token once.

    Any previously active key for the stream is revoked in the same statement
    batch; rotating an overlay key is "mint and paste into OBS", not a second
    route that has to remember to revoke.
    """
    token = secrets.token_hex(32)
    stamp = float(now if now is not None else time.time())
    with closing(get_connection()) as conn:
        conn.execute(
            "UPDATE stream_overlay_keys SET revoked_at = ? "
            "WHERE stream_id = ? AND revoked_at IS NULL",
            (stamp, stream_id),
        )
        conn.execute(
            "INSERT INTO stream_overlay_keys "
            "(stream_id, token_sha256, purpose, created_at, created_by) "
            "VALUES (?, ?, ?, ?, ?)",
            (stream_id, _sha256_hex(token), purpose, stamp, created_by),
        )
        conn.commit()
    return token


#: How long the previous token keeps working after a rotation, so an OBS source
#: that reloads mid-rotation does not go dark with a 403. Explicit revocation
#: (``revoke_overlay_key``) has no grace: it stops the key immediately.
OVERLAY_ROTATION_GRACE_SECONDS = 5 * 60


def rotate_overlay_key(
    stream_id: str,
    *,
    grace_seconds: int = OVERLAY_ROTATION_GRACE_SECONDS,
    created_by: str | None = None,
    now: float | None = None,
) -> str:
    """Mint a replacement token and keep the old one valid for a grace window.

    The new row carries ``previous_token_sha256``/``previous_valid_until``; the
    old row is revoked at the same instant, so ``verify_overlay_key`` accepts
    the old token only through the grace lookup and stops accepting it as soon
    as the window closes. Returns the new token (never stored in clear).
    """
    token = secrets.token_hex(32)
    stamp = float(now if now is not None else time.time())
    with closing(get_connection()) as conn:
        previous = conn.execute(
            "SELECT token_sha256 FROM stream_overlay_keys "
            "WHERE stream_id = ? AND purpose = 'overlay' AND revoked_at IS NULL "
            "ORDER BY id DESC LIMIT 1",
            (stream_id,),
        ).fetchone()
        conn.execute(
            "UPDATE stream_overlay_keys SET revoked_at = ? "
            "WHERE stream_id = ? AND revoked_at IS NULL",
            (stamp, stream_id),
        )
        conn.execute(
            "INSERT INTO stream_overlay_keys "
            "(stream_id, token_sha256, purpose, created_at, created_by, "
            "previous_token_sha256, previous_valid_until) "
            "VALUES (?, ?, 'overlay', ?, ?, ?, ?)",
            (
                stream_id,
                _sha256_hex(token),
                stamp,
                created_by,
                previous["token_sha256"] if previous is not None else None,
                (stamp + grace_seconds) if previous is not None else None,
            ),
        )
        conn.commit()
    return token


def verify_overlay_key(
    token: str | None,
    *,
    purpose: str = "overlay",
    now: float | None = None,
    mark_used: bool = False,
    ip: str | None = None,
    user_agent: str | None = None,
) -> str | None:
    """Return the stream this token names, or None.

    Checks the live ``token_sha256`` first, then the previous token while its
    rotation grace window is open. A revoked row (``revoked_at``) never matches.
    """
    if not token:
        return None
    stamp = float(now if now is not None else time.time())
    digest = _sha256_hex(token)
    with closing(get_connection()) as conn:
        row = conn.execute(
            "SELECT id, stream_id FROM stream_overlay_keys "
            "WHERE token_sha256 = ? AND purpose = ? AND revoked_at IS NULL",
            (digest, purpose),
        ).fetchone()
        if row is None:
            row = conn.execute(
                "SELECT id, stream_id FROM stream_overlay_keys "
                "WHERE previous_token_sha256 = ? AND purpose = ? "
                "AND revoked_at IS NULL AND previous_valid_until IS NOT NULL "
                "AND previous_valid_until >= ?",
                (digest, purpose, stamp),
            ).fetchone()
        if row is None:
            return None
        if mark_used:
            conn.execute(
                "UPDATE stream_overlay_keys SET last_used_at = ?, last_used_ip = ?, "
                "last_used_ua = ? WHERE id = ?",
                (stamp, ip, user_agent, row["id"]),
            )
            conn.commit()
        return row["stream_id"]


def revoke_overlay_key(stream_id: str, *, now: float | None = None) -> int:
    """Revoke every live key for a stream; returns how many rows changed."""
    stamp = float(now if now is not None else time.time())
    with closing(get_connection()) as conn:
        cur = conn.execute(
            "UPDATE stream_overlay_keys SET revoked_at = ? "
            "WHERE stream_id = ? AND revoked_at IS NULL",
            (stamp, stream_id),
        )
        conn.commit()
        return cur.rowcount or 0


# --- Failure limiter ----------------------------------------------------------


def _prune(conn, scope: str, ident: str, now: float) -> None:
    conn.execute(
        "DELETE FROM stream_access_failures WHERE scope = ? AND ident = ? AND at < ?",
        (scope, ident, now - RATE_WINDOW_SECONDS),
    )


def failure_count(scope: str, ident: str, *, now: float | None = None) -> int:
    stamp = float(now if now is not None else time.time())
    with closing(get_connection()) as conn:
        row = conn.execute(
            "SELECT COUNT(*) AS n FROM stream_access_failures "
            "WHERE scope = ? AND ident = ? AND at >= ?",
            (scope, ident, stamp - RATE_WINDOW_SECONDS),
        ).fetchone()
    return int(row["n"]) if row is not None else 0


def backoff_seconds(scope: str, ident: str, *, now: float | None = None) -> float:
    """Seconds this bucket must wait before another attempt is accepted.

    0 while the bucket is inside its 5-failure budget. Past it the delay doubles
    per extra failure, capped at 60 s. No permanent lockout: once the window
    slides past the failures, the bucket is clean again.
    """
    count = failure_count(scope, ident, now=now)
    excess = count - RATE_MAX_FAILURES
    if excess <= 0:
        return 0.0
    return float(min(RATE_CAP_SECONDS, 2 ** excess))


def retry_after(scope: str, ident: str, *, now: float | None = None) -> float:
    """Seconds until the oldest failure in the window expires, capped."""
    stamp = float(now if now is not None else time.time())
    if backoff_seconds(scope, ident, now=stamp) <= 0:
        return 0.0
    with closing(get_connection()) as conn:
        row = conn.execute(
            "SELECT MIN(at) AS oldest FROM stream_access_failures "
            "WHERE scope = ? AND ident = ? AND at >= ?",
            (scope, ident, stamp - RATE_WINDOW_SECONDS),
        ).fetchone()
    oldest = float(row["oldest"]) if row and row["oldest"] is not None else stamp
    return float(min(RATE_CAP_SECONDS, max(0.0, oldest + RATE_WINDOW_SECONDS - stamp)))


def window_remaining(scope: str, ident: str, *, now: float | None = None) -> float:
    """Seconds until this bucket's oldest counted failure leaves the window.

    Unlike :func:`retry_after` this ignores the exponential gate, so a caller
    that refuses on ``failure_count >= RATE_MAX_FAILURES`` still gets an
    honest "try again in n" instead of a zero.
    """
    stamp = float(now if now is not None else time.time())
    with closing(get_connection()) as conn:
        row = conn.execute(
            "SELECT MIN(at) AS oldest FROM stream_access_failures "
            "WHERE scope = ? AND ident = ? AND at >= ?",
            (scope, ident, stamp - RATE_WINDOW_SECONDS),
        ).fetchone()
    if row is None or row["oldest"] is None:
        return 0.0
    return float(min(RATE_CAP_SECONDS, max(0.0, float(row["oldest"]) + RATE_WINDOW_SECONDS - stamp)))


def note_failure(scope: str, ident: str, *, now: float | None = None) -> float:
    """Record one failure and return the delay now in force for this bucket."""
    stamp = float(now if now is not None else time.time())
    with closing(get_connection()) as conn:
        _prune(conn, scope, ident, stamp)
        conn.execute(
            "INSERT INTO stream_access_failures (scope, ident, at) VALUES (?, ?, ?)",
            (scope, ident, stamp),
        )
        conn.commit()
    return backoff_seconds(scope, ident, now=stamp)


def clear_failures(scope: str, ident: str) -> None:
    with closing(get_connection()) as conn:
        conn.execute(
            "DELETE FROM stream_access_failures WHERE scope = ? AND ident = ?",
            (scope, ident),
        )
        conn.commit()
