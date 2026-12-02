"""Authentication and the trust boundary for the TikBox backend.

Two credentials exist, on purpose:

* ``TIKBOX_ADMIN_TOKEN``  -- operator/Stream Deck credential for the mutating
  HTTP API. Delivered as ``Authorization: Bearer <token>``.
* ``TIKBOX_INGEST_TOKEN`` -- the Node ingest daemon's handshake token. Delivered
  as ``Authorization: Bearer <token>`` on the ``/ingest`` WebSocket upgrade.
  The ``ws`` Node client can set handshake headers, so there is no need for a
  query-string carrier -- and such a carrier is exactly what put the token in
  uvicorn's access log on every reconnect. The query-string path is removed,
  not deprecated; a valid token in ``?token=`` is refused with WS_1008 before
  ``accept()``.

A third, deliberately narrow credential exists for the simulator routes only:
``TIKBOX_SIMULATOR_TOKEN``, accepted by :func:`require_simulator` and by nothing
else. It cannot reach an admin route, and it is disabled (not empty-open) when
unset.

Both checks compare with :func:`hmac.compare_digest` and **fail closed**: if the
expected token is not configured, every protected route is refused. There is no
"unset means open" path anywhere in this module.

NETWORK BOUNDARY -- READ BEFORE "FIXING" A BROWSER-SOURCE ROUTE
---------------------------------------------------------------
OBS loads the ``/overlays/*`` pages and the TTS audio stream in a CEF browser
source, which has no way to attach an ``Authorization`` header. Those routes are
therefore left unauthenticated *by design* and the real boundary sits at the
network layer: uvicorn binds ``127.0.0.1`` only (see ``package.json``), and a
reverse proxy terminates auth in front of the backend. Do not "fix" a
browser-source route by requiring a header -- it will simply break the overlay.
"""

import hashlib
import hmac
import logging
import time

from fastapi import Header, HTTPException, Request

from . import config

logger = logging.getLogger("tikbox.auth")


def _constant_time_equals(provided: str, expected: str) -> bool:
    """Constant-time string comparison; no early exit, no length oracle leak
    beyond what ``compare_digest`` inherently exposes."""
    return hmac.compare_digest(provided or "", expected or "")


def bearer_token(authorization: str | None) -> str:
    """Extract the token from an ``Authorization: Bearer <token>`` value.

    Returns ``""`` when the header is absent or not a Bearer credential, so a
    caller that treats "empty" as "missing" fails closed.
    """
    raw = (authorization or "").strip()
    return raw[7:].strip() if raw[:7].lower() == "bearer " else ""


async def require_admin(authorization: str = Header("")) -> None:
    """HTTP dependency: require a valid ``Authorization: Bearer <admin token>``.

    Fails closed. Rejections are logged as "missing token" / "bad token" only --
    the token and the raw header value are never logged.
    """
    expected = config.TIKBOX_ADMIN_TOKEN
    if not expected:
        # Fail closed: no configured admin token means no authenticated access.
        logger.warning("Admin auth rejected: admin token not configured (fail closed)")
        raise HTTPException(status_code=401, detail="Authentication required")

    token = bearer_token(authorization)

    if not token:
        logger.warning("Admin auth rejected: missing token")
        raise HTTPException(status_code=401, detail="Authentication required")

    if not _constant_time_equals(token, expected):
        logger.warning("Admin auth rejected: bad token")
        raise HTTPException(status_code=401, detail="Authentication required")


async def require_simulator(authorization: str = Header("")) -> None:
    """HTTP dependency for the /api/simulator routes ONLY: admin or simulator token.

    Accepting the admin token first keeps every existing caller working and is
    the same decision :func:`require_admin` makes. The simulator token
    (``TIKBOX_SIMULATOR_TOKEN``) is checked here and nowhere else --
    ``require_admin`` never looks at it, so a token issued to another team
    cannot reach a stream deletion, a clear route, or any other admin route.

    Fails closed: an unset/empty simulator token disables the scoped branch
    instead of accepting an empty credential, and an unset admin token grants
    nothing on its own.
    """
    admin = config.TIKBOX_ADMIN_TOKEN
    simulator = config.TIKBOX_SIMULATOR_TOKEN

    token = bearer_token(authorization)
    if not token:
        logger.warning("Simulator auth rejected: missing token")
        raise HTTPException(status_code=401, detail="Authentication required")

    if admin and _constant_time_equals(token, admin):
        return
    if simulator and _constant_time_equals(token, simulator):
        return

    logger.warning("Simulator auth rejected: bad token")
    raise HTTPException(status_code=401, detail="Authentication required")


def verify_ingest_token(provided: str) -> bool:
    """Return True iff ``provided`` matches the configured ingest token.

    Fails closed when the token is unset. Used directly in the ``/ingest``
    WebSocket handler so the rejection happens *before* ``websocket.accept()``.
    """
    expected = config.TIKBOX_INGEST_TOKEN
    if not expected:
        logger.warning("Ingest auth rejected: ingest token not configured (fail closed)")
        return False
    if not provided:
        logger.warning("Ingest auth rejected: missing token")
        return False
    if not _constant_time_equals(provided, expected):
        logger.warning("Ingest auth rejected: bad token")
        return False
    return True

# --- Browser session cookie ---------------------------------------------------
# The edge proxy passes the authenticated Google account as
# ``X-Auth-Request-Email``. ``/settings`` turns that into two cookies:
#
#   tikbox_session = "<expiry>.<hex signature>"   HttpOnly, Secure, SameSite=Lax
#   tikbox_csrf    = "<random token>"             readable, for double-submit
#
# signature = HMAC-SHA256(TIKBOX_SESSION_SECRET, owner_email + "|" + expiry)
# expiry    = unix seconds, bounded by SESSION_LIFETIME_SECONDS (12 hours).
#
# Every check fails closed: empty config, absent cookie, wrong shape, bad
# signature or expired expiry all mean "not authenticated". Cookie values and
# the secret are never logged; only the rejection reason.

SESSION_COOKIE = "tikbox_session"
CSRF_COOKIE = "tikbox_csrf"
SESSION_LIFETIME_SECONDS = 12 * 60 * 60
_SAFE_METHODS = frozenset({"GET", "HEAD", "OPTIONS"})


def _now() -> int:
    """Unix seconds. A function so tests can inject a clock without waiting."""
    return int(time.time())


def _canonical_email(email: str) -> str:
    return (email or "").strip().lower()


def _session_signature(secret: str, email: str, expiry: int) -> str:
    message = f"{_canonical_email(email)}|{int(expiry)}".encode("utf-8")
    return hmac.new(secret.encode("utf-8"), message, hashlib.sha256).hexdigest()


def mint_session(
    secret: str,
    email: str,
    lifetime: int = SESSION_LIFETIME_SECONDS,
    now: int | None = None,
) -> tuple[str, int]:
    """Return ``("expiry.signature", expiry)`` for the configured owner.

    Callers must already have validated the email against the owner config and
    confirmed ``secret`` is non-empty; this function does not check config.
    """
    expiry = (now if now is not None else _now()) + int(lifetime)
    signature = _session_signature(secret, email, expiry)
    return f"{expiry}.{signature}", expiry


def verify_session(
    value: str | None,
    secret: str,
    owner_email: str,
    now: int | None = None,
) -> bool:
    """True iff ``value`` is a live, untampered session cookie for the owner."""
    if not value or not secret or not _canonical_email(owner_email):
        return False
    parts = value.split(".")
    if len(parts) != 2:
        return False
    expiry_text, signature = parts
    if not expiry_text.isdigit():
        return False
    expiry = int(expiry_text)
    if expiry <= (now if now is not None else _now()):
        return False
    expected = _session_signature(secret, owner_email, expiry)
    return _constant_time_equals(signature, expected)


def _csrf_matches(provided: str, expected: str) -> bool:
    """Constant-time double-submit comparison; empty on either side fails."""
    if not provided or not expected:
        return False
    return hmac.compare_digest(provided, expected)


async def require_operator(request: Request, authorization: str = Header("")) -> None:
    """HTTP dependency: a valid admin bearer token OR a valid owner session.

    The bearer branch is the same decision as :func:`require_admin` and is
    reached first, so the Stream Deck plugin behaves exactly as it does today,
    with or without ``TIKBOX_OWNER_EMAIL`` configured. Only when no bearer token
    is present is the cookie considered. Cookie failures are a flat 403 with no
    hint about which check failed; bearer failures keep the existing 401.
    """
    token = bearer_token(authorization)
    if token:
        expected = config.TIKBOX_ADMIN_TOKEN
        if expected and _constant_time_equals(token, expected):
            return
        logger.warning("Operator auth rejected: bad token")
        raise HTTPException(status_code=401, detail="Authentication required")

    owner_email = config.TIKBOX_OWNER_EMAIL
    secret = config.TIKBOX_SESSION_SECRET
    if not _canonical_email(owner_email):
        logger.warning("Operator auth rejected: owner email not configured")
        raise HTTPException(status_code=403, detail="Forbidden")
    if not secret:
        logger.warning("Operator auth rejected: session secret not configured")
        raise HTTPException(status_code=403, detail="Forbidden")

    cookie = request.cookies.get(SESSION_COOKIE)
    if not verify_session(cookie, secret, owner_email):
        logger.warning("Operator auth rejected: missing or invalid session cookie")
        raise HTTPException(status_code=403, detail="Forbidden")

    if request.method not in _SAFE_METHODS:
        provided = request.headers.get("X-CSRF-Token", "")
        expected_csrf = request.cookies.get(CSRF_COOKIE, "")
        if not _csrf_matches(provided, expected_csrf):
            logger.warning("Operator auth rejected: CSRF token missing or mismatched")
            raise HTTPException(status_code=403, detail="Forbidden")
