"""The visitor-facing login surface: a stream code, or the TikTok door.

This module owns the two routes a visitor without an operator session uses to
get read-only access to one stream:

* ``GET /stream/login`` -- the page. It offers "Continue with TikTok" (the
  existing AuthBotLive flow, now at ``/stream/login/tiktok``) and a static
  stream-code form.
* ``POST /stream/login/code`` -- verify the code against the scrypt hash and
  the SQLite failure limiter, then mint the ``tikbox_streamcode`` cookie.
* ``GET /stream/logout`` -- drop every cookie this surface can mint.

The page is deliberately cookieless: rendering it must not depend on a cookie
the visitor may not have, and it must not set one before the code is accepted.
So its CSRF token is a signed, expiring stateless value (HMAC with the stream
code secret over stream id, nonce and expiry), not the operator's
double-submit cookie -- there is no cookie here for double-submit to compare.

Failure text is one string for every cause -- unknown stream, disabled stream,
no code set, wrong code -- because the alternative is an oracle that tells an
attacker which rooms exist and which are protected.
"""

from __future__ import annotations

import hashlib
import hmac
import html
import json
import math
import secrets
import time
from contextlib import closing
from urllib.parse import parse_qs, quote

from fastapi import APIRouter, Query, Request
from fastapi.responses import HTMLResponse, RedirectResponse, Response

from .. import config, i18n, streamaccess
from ..db import get_connection

router = APIRouter(tags=["stream-access"], include_in_schema=False)

LOGIN_PATH = "/stream/login"
FALLBACK_NEXT = "/stream"

#: Longest ``next`` accepted. Same ceiling the streamer page uses.
NEXT_MAX_CHARS = 512

#: Lifetime of the login form's signed token. Long enough for a slow typist,
#: short enough that a leaked page source is not a lasting capability.
CSRF_TTL_SECONDS = 10 * 60

_LOGIN_CSRF_DOMAIN = b"streamcode\x00logincsrf\x00v1\x00"

GENERIC_FAILURE = "That code did not work."


# ---------------------------------------------------------------------------
# Login-form CSRF: signed, stateless, no cookie
# ---------------------------------------------------------------------------


def _csrf_secret() -> bytes | None:
    value = config.TIKBOX_STREAMCODE_SECRET
    return value.encode("utf-8") if value else None


def _csrf_mac(secret: bytes, stream_id: str, nonce: str, expiry: str) -> str:
    message = (
        _LOGIN_CSRF_DOMAIN
        + stream_id.encode("utf-8")
        + b"|"
        + nonce.encode("ascii")
        + b"|"
        + expiry.encode("ascii")
    )
    return hmac.new(secret, message, hashlib.sha256).hexdigest()


def mint_login_csrf(stream_id: str, *, now: float | None = None) -> str:
    """``<nonce>.<expiry>.<mac>``, or "" when no secret is configured."""
    secret = _csrf_secret()
    if secret is None:
        return ""
    stamp = int(now if now is not None else time.time())
    nonce = secrets.token_hex(16)
    expiry = str(stamp + CSRF_TTL_SECONDS)
    return f"{nonce}.{expiry}.{_csrf_mac(secret, stream_id, nonce, expiry)}"


def verify_login_csrf(token: str | None, stream_id: str, *, now: float | None = None) -> bool:
    secret = _csrf_secret()
    if secret is None or not token:
        return False
    parts = token.split(".")
    if len(parts) != 3:
        return False
    nonce, expiry, mac = parts
    if not nonce or not expiry.isdigit():
        return False
    current = int(now if now is not None else time.time())
    if int(expiry) <= current:
        return False
    expected = _csrf_mac(secret, stream_id, nonce, expiry)
    return hmac.compare_digest(expected, mac)


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def sanitize_next(raw: str | None) -> str:
    """Return ``raw`` only if it is a same-origin relative path, else ``/stream``.

    ``next`` is attacker-chosen and ends up in a ``Location`` header, so a
    single leading ``/`` is required while ``//host``, ``scheme://`` and any
    backslash are refused -- all of those leave the origin. Control characters
    are dropped first so a smuggled CR/LF cannot split the header.
    """
    if not raw:
        return FALLBACK_NEXT
    cleaned = "".join(ch for ch in raw if ch.isprintable())
    if len(cleaned) > NEXT_MAX_CHARS:
        return FALLBACK_NEXT
    if not cleaned.startswith("/") or cleaned.startswith("//"):
        return FALLBACK_NEXT
    if "\\" in cleaned or "://" in cleaned:
        return FALLBACK_NEXT
    return cleaned


def _stream_label(stream_id: str) -> str:
    """Display name for the page, but never a signal about protection state.

    A stream that does not exist, or is disabled, is described generically:
    the login page is public, so it must not answer "does this stream exist?".
    """
    if not stream_id:
        return "this stream"
    try:
        with closing(get_connection()) as conn:
            row = conn.execute(
                "SELECT display_name, enabled FROM streams WHERE id = ?", (stream_id,)
            ).fetchone()
    except Exception:  # noqa: BLE001 - the page must still render
        return "this stream"
    if row is None or not row["enabled"]:
        return "this stream"
    return str(row["display_name"])


def _stream_row(stream_id: str):
    if not stream_id:
        return None
    with closing(get_connection()) as conn:
        return conn.execute(
            "SELECT id, enabled, access_code_hash, code_version FROM streams WHERE id = ?",
            (stream_id,),
        ).fetchone()


def _client_ip(request: Request) -> str:
    return request.client.host if request.client else ""


# ---------------------------------------------------------------------------
# Page
# ---------------------------------------------------------------------------

_LOGIN_CSS = """
    :root { --ink:#17161b; --soft:#55525c; --paper:#fbfaf7; --rule:#dedad2;
            --accent:#0b5466; --bad:#a3151f; }
    * { box-sizing: border-box; }
    body { margin:0; padding:2.5rem 1.25rem 4rem; background:var(--paper);
           color:var(--ink); font-family:ui-sans-serif,-apple-system,"Segoe UI",Roboto,
           "Helvetica Neue",Arial,sans-serif; line-height:1.5; }
    main { max-width: 30rem; margin: 0 auto; }
    h1 { font-size: 1.5rem; margin: 0 0 .5rem; }
    .lede { color: var(--soft); margin: 0 0 1.5rem; }
    .opt { border: 1px solid var(--rule); border-radius: 8px; padding: 1rem;
           margin: 0 0 1rem; background: #fff; }
    .opt h2 { font-size: 1rem; margin: 0 0 .35rem; }
    .opt p { margin: 0 0 .75rem; color: var(--soft); font-size: .92rem; }
    .btn { display: inline-block; padding: .5rem .9rem; border-radius: 6px;
           border: 1px solid var(--accent); background: var(--accent); color: #fff;
           text-decoration: none; font: inherit; cursor: pointer; }
    .btn-quiet { background: #fff; color: var(--accent); }
    label { display: block; font-weight: 600; margin: 0 0 .3rem; }
    input[type=text], input[type=password] { width: 100%; padding: .5rem .6rem;
           border: 1px solid var(--rule); border-radius: 6px; font: inherit; }
    .err { border-left: 3px solid var(--bad); background: #fbeeee; padding: .6rem .8rem;
           margin: 0 0 1rem; color: var(--bad); }
    .note { color: var(--soft); font-size: .9rem; margin: 1.25rem 0 0; }
    .note strong { color: var(--ink); }
    :focus-visible { outline: 3px solid var(--accent); outline-offset: 2px; }
"""


def _login_page(
    *,
    stream_id: str,
    next_path: str,
    label: str,
    error: str | None = None,
    status_code: int = 200,
    extra_headers: dict[str, str] | None = None,
    lang: str = i18n.DEFAULT_LANG,
) -> HTMLResponse:
    secret_ready = streamaccess.secret_configured()
    token = mint_login_csrf(stream_id) if secret_ready else ""
    tiktok_href = LOGIN_PATH + "/tiktok?next=" + quote(next_path, safe="")
    error_html = (
        f'<p class="err" role="alert" data-i18n="login.failed">{html.escape(error)}</p>'
        if error
        else ""
    )
    if secret_ready:
        code_form = f"""    <form class="opt" method="post" action="{LOGIN_PATH}/code">
      <h2 data-i18n="login.code.h">Stream access code</h2>
      <p data-i18n="login.code.p">Ask the operator for this stream's code.</p>
      <input type="hidden" name="csrf" value="{html.escape(token, quote=True)}">
      <input type="hidden" name="stream" value="{html.escape(stream_id, quote=True)}">
      <input type="hidden" name="next" value="{html.escape(next_path, quote=True)}">
      <label for="code" data-i18n="login.code.label">Stream access code</label>
      <input id="code" name="code" type="password" autocomplete="off" spellcheck="false" required>
      <p style="margin:.75rem 0 0"><button class="btn" type="submit" data-i18n="login.code.btn">Sign in with code</button></p>
    </form>"""
    else:
        code_form = """    <div class="opt">
      <h2 data-i18n="login.code.h">Stream access code</h2>
      <p data-i18n="login.code.off">Stream access codes are not configured on this server.</p>
    </div>"""

    # The English sentence stays here, and the translation handle sits beside
    # it: the server never localises text itself, so a client that asks for
    # nothing gets exactly what it got before this page learned languages. The
    # browser swaps the sentence for the chosen one before the first paint.
    # A real stream name is the streamer's, so it is not translated; the
    # fallback phrase is ours, so it carries its own handle.
    # ``label`` is the stream's display name when there is one, and the phrase
    # "this stream" when there is not; only the phrase is ours to translate.
    named = label.strip().lower() != "this stream"
    stream_html = (
        f"<strong>{html.escape(label)}</strong>"
        if named
        else '<strong data-i18n="login.this_stream">this stream</strong>'
    )
    lede_vars = html.escape(json.dumps({"stream": stream_html}), quote=True)
    body = f"""<!DOCTYPE html>
<html {i18n.html_attrs(lang)}>
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<meta name="color-scheme" content="light">
<meta name="robots" content="noindex">
<title data-i18n="login.title">TikBox - stream access</title>
<style>{_LOGIN_CSS}</style>
{i18n.head(lang)}
</head>
<body>
{i18n.mount()}
<main>
  <h1 data-i18n="login.h1">Stream access</h1>
  <p class="lede" data-i18n-html="login.lede" data-v="{lede_vars}">Sign in for read-only access to <strong{'' if named else ' data-i18n="login.this_stream"'}>{html.escape(label)}</strong>.</p>
  {error_html}
  <div class="opt">
    <h2 data-i18n="login.tiktok.h">Continue with TikTok</h2>
    <p data-i18n="login.tiktok.p">Proves who you are to the streamer page.</p>
    <a class="btn btn-quiet" href="{html.escape(tiktok_href, quote=True)}" data-i18n="login.tiktok.btn">Continue with TikTok</a>
  </div>
{code_form}
  <p class="note" data-i18n-html="login.note">Once signed in you have <strong>no access to settings, API keys or other streams</strong>.</p>
</main>
</body>
</html>"""
    headers = {"Cache-Control": "no-store"}
    if extra_headers:
        headers.update(extra_headers)
    return HTMLResponse(body, status_code=status_code, headers=headers)


@router.get(LOGIN_PATH)
def login_page(
    request: Request,
    stream: str = Query(""),
    next: str = Query(""),
) -> HTMLResponse:
    stream_id = (stream or "").strip()
    return _login_page(
        stream_id=stream_id,
        next_path=sanitize_next(next),
        label=_stream_label(stream_id),
        lang=i18n.request_lang(request),
    )


@router.post(LOGIN_PATH + "/code")
async def login_with_code(request: Request) -> Response:
    raw = (await request.body()).decode("utf-8", "replace")
    form = parse_qs(raw, keep_blank_values=True)

    def one(name: str) -> str:
        values = form.get(name)
        return values[0] if values else ""

    stream_id = one("stream").strip()
    code = one("code")
    next_path = sanitize_next(one("next"))
    lang = i18n.request_lang(request)

    def fail(status_code: int) -> HTMLResponse:
        return _login_page(
            stream_id=stream_id,
            next_path=next_path,
            label=_stream_label(stream_id),
            error=GENERIC_FAILURE,
            status_code=status_code,
            lang=lang,
        )

    if not verify_login_csrf(one("csrf"), stream_id):
        # A missing/forged form token is not a code attempt, so it does not
        # feed the limiter -- but it gets the same generic text so the response
        # still tells a probing client nothing about the stream.
        return fail(403)

    client_ip = _client_ip(request)
    failures = max(
        streamaccess.failure_count(streamaccess.SCOPE_CODE, stream_id),
        streamaccess.failure_count(streamaccess.SCOPE_IP, client_ip),
    )
    gate = max(
        streamaccess.retry_after(streamaccess.SCOPE_CODE, stream_id),
        streamaccess.retry_after(streamaccess.SCOPE_IP, client_ip),
    )
    if failures >= streamaccess.RATE_MAX_FAILURES or gate > 0:
        delay = max(
            gate,
            streamaccess.window_remaining(streamaccess.SCOPE_CODE, stream_id),
            streamaccess.window_remaining(streamaccess.SCOPE_IP, client_ip),
        )
        seconds = max(1, int(math.ceil(delay)))
        return HTMLResponse(
            f"Too many attempts. Try again in {seconds} seconds.",
            status_code=429,
            headers={"Cache-Control": "no-store", "Retry-After": str(seconds)},
        )

    row = _stream_row(stream_id)
    usable = row is not None and bool(row["enabled"])
    stored = row["access_code_hash"] if usable else None
    # verify_code pays the same scrypt cost for a missing hash, so a stream
    # with no code, a disabled stream and a wrong code take equal time.
    ok = streamaccess.verify_code(code, stored)
    if not (ok and usable):
        streamaccess.note_failure(streamaccess.SCOPE_CODE, stream_id)
        streamaccess.note_failure(streamaccess.SCOPE_IP, client_ip)
        return fail(401)

    streamaccess.clear_failures(streamaccess.SCOPE_CODE, stream_id)
    streamaccess.clear_failures(streamaccess.SCOPE_IP, client_ip)
    session = streamaccess.mint_code_session(stream_id, int(row["code_version"] or 0))
    response = RedirectResponse(next_path, status_code=302)
    streamaccess.set_code_cookie(response, session)
    response.headers["Cache-Control"] = "no-store"
    return response


@router.get("/stream/logout")
def logout() -> RedirectResponse:
    """Drop every cookie family that can grant access to a stream page."""
    response = RedirectResponse(LOGIN_PATH, status_code=302)
    streamaccess.clear_code_cookie(response)
    response.delete_cookie(key="tikbox_streamer", path="/", httponly=True)
    response.delete_cookie(key="tikbox_session", path="/")
    response.delete_cookie(key="tikbox_csrf", path="/")
    response.headers["Cache-Control"] = "no-store"
    return response
