"""EulerStream TikTok OAuth: the live-analytics grant.

TikBox already carries an Euler *API key* for signing; that key cannot see the
creator's own analytics. Euler's analytics endpoint is owner-scoped
(``/webcast/anchors/me/...``), so it needs a token bound to the TikTok account
that scanned the QR code. That is an ordinary authorization-code flow:

1. ``GET https://www.eulerstream.com/tiktok/oauth/authorize`` with
   ``client_id``, ``redirect_uri``, ``response_type=code``,
   ``scope=webcast:live_analytics`` and ``state``.
2. The operator scans the QR code with the TikTok app and lands on
   ``redirect_uri`` with ``code`` and the same ``state``.
3. ``POST https://api.eulerstream.com/tiktok/oauth/token`` (Euler also answers on
   ``tiktok.eulerstream.com``; the second host is a fallback, see
   :data:`TOKEN_HOSTS`) exchanges the code.

Lifetimes, from Euler's own docs:

* access token 1 hour;
* refresh token 30 days and **not renewable** -- after 30 days the operator must
  scan again. Nothing here can extend that, by design;
* the scope set is fixed at authorization and cannot be widened by a refresh,
  so a token minted before ``webcast:live_analytics`` was requested is useless
  for analytics; re-authorize instead.

The token never leaves this module as text: no route returns it, no log line
contains it, and :func:`mask` is the only thing diagnostics may print.
"""

from __future__ import annotations

import json
import logging
import os
import secrets
import time
from typing import Any, Optional
from urllib.parse import urlencode

import httpx

from . import config

logger = logging.getLogger("tikbox.euler.oauth")

AUTHORIZE_URL = "https://www.eulerstream.com/tiktok/oauth/authorize"

#: Euler's token endpoint, in the order we try it. The first entry is the host
#: the rest of TikBox already signs against; the second is the alias Euler's
#: docs also name. A host that refuses is skipped, and the failure we raise
#: carries the last host's own error body.
TOKEN_HOSTS = ("https://api.eulerstream.com", "https://tiktok.eulerstream.com")
TOKEN_PATH = "/tiktok/oauth/token"

SCOPE = "webcast:live_analytics"

#: Euler's documented access-token lifetime; used when the response omits
#: ``expires_in`` (it should not, but an absent field must not mean "forever").
DEFAULT_EXPIRES_IN = 3600

#: Refresh this many seconds before the access token actually expires, so a
#: request that starts just under the wire does not carry a dead token.
EXPIRY_SKEW_SECONDS = 60

#: Read once at import from ``config`` (which reads the environment). Tests and
#: the CLI may assign these directly; nothing else caches them.
CLIENT_ID = config.EULER_OAUTH_CLIENT_ID
CLIENT_SECRET = config.EULER_OAUTH_CLIENT_SECRET

# --- state store (browser flow) ----------------------------------------------
# The CLI enforces state from its own process. The route flow needs a place to
# remember the state it minted until a callback consumes it, and it must be
# single-use and short-lived: the authorize-start route is operator-only, but
# the value travels through a browser and may be replayed.
STATE_TTL_SECONDS = 10 * 60
STATE_MAX_ENTRIES = 100

_states: dict[str, float] = {}


class EulerOAuthError(RuntimeError):
    """An authorize/exchange failure, carrying Euler's own error body.

    ``body`` is Euler's response text (or the transport error), never a token:
    a 4xx from the token endpoint has no token to leak, and the success path
    never constructs this class.
    """

    def __init__(self, message: str, status: int | None = None, body: str = "") -> None:
        self.status = status
        self.body = (body or "")[:500]
        detail = f"{message} (status={status})" if status is not None else message
        if self.body:
            detail = f"{detail}: {self.body}"
        super().__init__(detail)


class NeedsReauthError(EulerOAuthError):
    """The refresh token is dead: the operator must scan the QR code again."""


# --- storage ------------------------------------------------------------------

def store_path() -> str:
    """``<STREAM_KEYS_DIR>/oauth/euler-live-analytics.json``."""
    return os.path.join(config.STREAM_KEYS_DIR, "oauth", "euler-live-analytics.json")


def store_dir() -> str:
    return os.path.join(config.STREAM_KEYS_DIR, "oauth")


def save(record: dict) -> None:
    """Persist the grant: dir 0700, file 0600, written at 0600 from creation.

    Same discipline as ``routers/streams.py::_write_key_file``: ``os.open`` with
    the mode so the file is never briefly world-readable between create and
    chmod, then ``os.chmod`` to repair a pre-existing file whose mode drifted.
    The write is atomic (temp file + rename) so a crash mid-write cannot leave a
    half-parsed grant that would read as "not authorized".
    """
    directory = store_dir()
    os.makedirs(directory, exist_ok=True)
    os.chmod(directory, 0o700)
    path = store_path()
    tmp = f"{path}.tmp"
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(record, handle, sort_keys=True)
        os.chmod(tmp, 0o600)
        os.replace(tmp, path)
    except BaseException:
        try:
            os.remove(tmp)
        except FileNotFoundError:
            pass
        raise
    os.chmod(path, 0o600)


def load() -> Optional[dict]:
    """The stored grant, or ``None`` when no file exists or it is unreadable.

    An unparseable file is treated as "not authorized" and logged without its
    contents: a corrupt grant must not be reported as a live one.
    """
    try:
        with open(store_path(), "r", encoding="utf-8") as handle:
            record = json.load(handle)
    except FileNotFoundError:
        return None
    except (OSError, ValueError):
        logger.warning("Euler OAuth grant file is unreadable; treating as not authorized")
        return None
    return record if isinstance(record, dict) else None


def mask(value: Optional[str]) -> str:
    """Diagnostics-only rendering: last four characters, never the token."""
    if not value:
        return "<none>"
    text = str(value)
    if len(text) <= 4:
        return "****"
    return f"****{text[-4:]}"


# --- state --------------------------------------------------------------------

def _purge_states(now: float) -> None:
    for key in [k for k, exp in _states.items() if exp < now]:
        _states.pop(key, None)


def issue_state(now: float | None = None) -> str:
    """Mint a single-use, server-remembered state value."""
    now = now if now is not None else time.time()
    _purge_states(now)
    while len(_states) >= STATE_MAX_ENTRIES:
        # Drop the soonest-expiring entry rather than growing without bound.
        oldest = min(_states, key=lambda k: _states[k])
        _states.pop(oldest, None)
    state = secrets.token_urlsafe(32)
    _states[state] = now + STATE_TTL_SECONDS
    return state


def consume_state(state: str, now: float | None = None) -> bool:
    """True iff ``state`` was minted here, is unexpired, and is now spent."""
    now = now if now is not None else time.time()
    _purge_states(now)
    expiry = _states.pop(state, None)
    return expiry is not None and expiry >= now


def authorize_url(state: str, redirect_uri: str, client_id: str | None = None) -> str:
    """The URL the operator opens (and the CLI renders as a QR code)."""
    params = {
        "client_id": client_id or CLIENT_ID,
        "redirect_uri": redirect_uri,
        "response_type": "code",
        "scope": SCOPE,
        "state": state,
    }
    return f"{AUTHORIZE_URL}?{urlencode(params)}"


# --- HTTP ---------------------------------------------------------------------
# One seam, so the tests can stub the whole transport without a network.

async def _request(method: str, url: str, **kwargs: Any) -> httpx.Response:
    async with httpx.AsyncClient(timeout=10) as client:
        return await client.request(method, url, **kwargs)


def _grant_from_body(body: dict) -> dict:
    """Normalise Euler's token response into our stored shape.

    Euler wraps some responses in ``data``; both flavours are accepted. The
    account display name is optional -- a grant without one is still usable, it
    just cannot say whose TikTok account scanned.
    """
    data = body.get("data") if isinstance(body.get("data"), dict) else body
    access = data.get("access_token") or body.get("access_token")
    refresh = data.get("refresh_token") or body.get("refresh_token")
    if not access:
        raise EulerOAuthError("token response carried no access_token", None, json.dumps(body)[:500])

    try:
        expires_in = int(data.get("expires_in") or body.get("expires_in") or DEFAULT_EXPIRES_IN)
    except (TypeError, ValueError):
        expires_in = DEFAULT_EXPIRES_IN
    expires_in = max(60, min(expires_in, 24 * 3600))

    account = None
    for source in (data, body, data.get("user") if isinstance(data.get("user"), dict) else {},
                   body.get("user") if isinstance(body.get("user"), dict) else {}):
        if not isinstance(source, dict):
            continue
        for key in ("display_name", "username", "unique_id", "nickname"):
            value = source.get(key)
            if isinstance(value, str) and value.strip():
                account = value.strip()
                break
        if account:
            break

    return {
        "access_token": access,
        "refresh_token": refresh,
        "expires_at": time.time() + expires_in,
        "account": account,
        "needs_reauth": False,
        "obtained_at": time.time(),
        "refresh_expires_at": (time.time() + 30 * 24 * 3600) if refresh else None,
    }


async def _token_request(form: dict) -> tuple[dict, str]:
    """POST the form to the token endpoint. Returns ``(grant, host_that_answered)``.

    Hosts are tried in :data:`TOKEN_HOSTS` order; the last failure is raised with
    Euler's own body, so the caller sees Euler's reason instead of "could not
    reach a host".
    """
    if not CLIENT_ID:
        raise EulerOAuthError("EULER_OAUTH_CLIENT_ID is not configured")
    payload = dict(form)
    payload["client_id"] = CLIENT_ID
    if CLIENT_SECRET:
        payload["client_secret"] = CLIENT_SECRET

    last_error: EulerOAuthError | None = None
    for host in TOKEN_HOSTS:
        url = f"{host}{TOKEN_PATH}"
        try:
            response = await _request("POST", url, data=payload)
        except httpx.HTTPError as exc:
            last_error = EulerOAuthError(f"token endpoint unreachable at {host}", None, str(exc))
            continue
        if 200 <= response.status_code < 300:
            try:
                body = response.json()
            except ValueError:
                last_error = EulerOAuthError(
                    f"token endpoint at {host} returned non-JSON", response.status_code,
                    response.text,
                )
                continue
            if not isinstance(body, dict):
                last_error = EulerOAuthError(
                    f"token endpoint at {host} returned a non-object body",
                    response.status_code, response.text,
                )
                continue
            return _grant_from_body(body), host
        last_error = EulerOAuthError(
            f"token endpoint at {host} refused the exchange",
            response.status_code, response.text,
        )
        # 401/400 from the first host is Euler's answer, not a host problem, but
        # the alias may still be the one holding the client. Try it, then raise.
    assert last_error is not None
    raise last_error


async def exchange(code: str, redirect_uri: str) -> dict:
    """Exchange an authorization code for a grant and persist it immediately.

    Persisting here (not in the caller) is deliberate: a token that exists only
    in a local variable dies with the request, and the operator would have to
    scan again for no reason.
    """
    grant, host = await _token_request(
        {
            "grant_type": "authorization_code",
            "code": code,
            "redirect_uri": redirect_uri,
        }
    )
    grant["token_host"] = host
    save(grant)
    return grant


async def refresh(now: float | None = None) -> dict:
    """Exchange the refresh token and persist the result at once.

    Any failure means re-authorization, not a retry: Euler's refresh token is
    not renewable, so a loop here would burn the same dead token forever and
    hide the one action that fixes it (a new QR scan). The record is kept with
    ``needs_reauth`` set so ``/api/euler/status`` can say so.
    """
    record = load()
    if not record or not record.get("refresh_token"):
        raise NeedsReauthError("no refresh token stored; re-authorization required")

    try:
        grant, host = await _token_request(
            {"grant_type": "refresh_token", "refresh_token": record["refresh_token"]}
        )
    except EulerOAuthError as exc:
        record["needs_reauth"] = True
        record.pop("access_token", None)
        record["expires_at"] = 0
        try:
            save(record)
        except OSError:
            logger.warning("could not persist needs_reauth flag for Euler OAuth grant")
        raise NeedsReauthError(
            "refresh failed; re-authorization required", exc.status, exc.body
        ) from None

    # A refresh may omit the refresh token (Euler keeps the old one valid) and
    # can never widen the scope: whatever the grant says is what we get.
    if not grant.get("refresh_token"):
        grant["refresh_token"] = record["refresh_token"]
        grant["refresh_expires_at"] = record.get("refresh_expires_at")
    grant["token_host"] = host
    save(grant)
    return grant


# --- read helpers -------------------------------------------------------------

def is_expiring(record: dict | None, now: float | None = None) -> bool:
    """True when the access token is missing or within the expiry skew."""
    if not record:
        return True
    now = now if now is not None else time.time()
    try:
        expires_at = float(record.get("expires_at") or 0)
    except (TypeError, ValueError):
        return True
    return expires_at - EXPIRY_SKEW_SECONDS <= now


def needs_reauth(record: dict | None, now: float | None = None) -> bool:
    """True when nothing but a fresh QR scan can produce a working token."""
    if not record:
        return True
    if record.get("needs_reauth"):
        return True
    if not record.get("refresh_token"):
        return True
    now = now if now is not None else time.time()
    refresh_expires = record.get("refresh_expires_at")
    if refresh_expires:
        try:
            if float(refresh_expires) <= now:
                return True
        except (TypeError, ValueError):
            pass
    return False


def status(now: float | None = None) -> dict:
    """The public shape of the grant. Deliberately token-free."""
    record = load()
    return {
        "configured": bool(CLIENT_ID),
        "authorized": bool(record and record.get("access_token")),
        "expires_at": record.get("expires_at") if record else None,
        "account": record.get("account") if record else None,
        "needs_reauth": needs_reauth(record, now),
    }
