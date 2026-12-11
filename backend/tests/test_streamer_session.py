"""Streamer session, grant resolution and OAuth state store.

The session is the security core of the streamer surface, so these tests pin
the properties an attack would have to break: the MAC is domain-separated, the
operator cookie cannot be replayed as a streamer cookie, expiry is enforced,
the grant is read from the database on every request, and an unconfigured
secret refuses with 503 instead of a traceback.
"""

from __future__ import annotations

import hashlib
import hmac
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

import httpx
import pytest
from fastapi import Depends, FastAPI
from fastapi.testclient import TestClient

from backend.app import authbotlive_oauth, config, streamer_auth
from backend.app.db import get_connection
from backend.app.streamer_auth import (
    COOKIE_NAME,
    SESSION_TTL_SECONDS,
    StreamPrincipal,
    mint_streamer_session,
    require_streamer,
    verify_streamer_session,
)

SECRET = "a" * 64
OPERATOR_SECRET = "b" * 64
OPEN_ID = "user_open_id_123"


@pytest.fixture
def streamer_secret(monkeypatch):
    monkeypatch.setattr(config, "TIKBOX_STREAMER_SESSION_SECRET", SECRET)
    return SECRET


def _streamer_app() -> FastAPI:
    app = FastAPI()

    @app.get("/who")
    async def who(principal: StreamPrincipal = Depends(require_streamer)):
        return {"open_id": principal.open_id, "stream_id": principal.stream_id}

    return app


def _grant(open_id: str = OPEN_ID, stream_id: str = "default") -> None:
    with get_connection() as conn:
        conn.execute(
            "INSERT OR REPLACE INTO stream_owners (open_id, stream_id, granted_at, granted_by) "
            "VALUES (?, ?, 0, 'test')",
            (open_id, stream_id),
        )
        conn.commit()


def _revoke(open_id: str = OPEN_ID) -> None:
    with get_connection() as conn:
        conn.execute("DELETE FROM stream_owners WHERE open_id = ?", (open_id,))
        conn.commit()


# --- cookie validity ----------------------------------------------------------


def test_minted_cookie_verifies_to_open_id(streamer_secret):
    value = mint_streamer_session(OPEN_ID)
    assert verify_streamer_session(value) == OPEN_ID


def test_one_flipped_byte_fails(streamer_secret):
    value = mint_streamer_session(OPEN_ID)
    flipped = value[:-1] + ("0" if value[-1] != "0" else "1")
    assert verify_streamer_session(flipped) is None


def test_expired_cookie_fails(streamer_secret):
    now = 1_000_000.0
    value = mint_streamer_session(OPEN_ID, now=now)
    assert verify_streamer_session(value, now=now + SESSION_TTL_SECONDS) is None
    assert verify_streamer_session(value, now=now + SESSION_TTL_SECONDS - 1) == OPEN_ID


def test_unconfigured_secret_verifies_nothing(monkeypatch):
    monkeypatch.setattr(config, "TIKBOX_STREAMER_SESSION_SECRET", "")
    assert verify_streamer_session(f"{OPEN_ID}|9999999999|deadbeef") is None


# --- domain separation --------------------------------------------------------


def test_prefix_less_signature_with_operator_secret_fails(monkeypatch):
    """Same secret value in both slots must still not cross cookie families."""
    monkeypatch.setattr(config, "TIKBOX_STREAMER_SESSION_SECRET", OPERATOR_SECRET)
    exp = 9999999999
    prefix_less = hmac.new(
        OPERATOR_SECRET.encode(), f"{OPEN_ID}|{exp}".encode(), hashlib.sha256
    ).hexdigest()
    assert verify_streamer_session(f"{OPEN_ID}|{exp}|{prefix_less}") is None


def test_operator_session_cookie_is_not_a_streamer_session(monkeypatch):
    """A real tikbox_session value replayed as tikbox_streamer is refused."""
    from backend.app.auth import mint_session

    monkeypatch.setattr(config, "TIKBOX_STREAMER_SESSION_SECRET", OPERATOR_SECRET)
    operator_value, _expiry = mint_session(OPERATOR_SECRET, "owner@example.com")
    assert verify_streamer_session(operator_value) is None


# --- per-request grant lookup -------------------------------------------------


def test_require_streamer_403_without_grant(streamer_secret):
    _revoke()
    with TestClient(_streamer_app()) as client:
        res = client.get("/who", headers={"Cookie": f"{COOKIE_NAME}={mint_streamer_session(OPEN_ID)}"})
    assert res.status_code == 403


def test_require_streamer_resolves_grant_and_revocation_is_immediate(streamer_secret):
    _grant()
    try:
        cookie = {"Cookie": f"{COOKIE_NAME}={mint_streamer_session(OPEN_ID)}"}
        with TestClient(_streamer_app()) as client:
            res = client.get("/who", headers=cookie)
            assert res.status_code == 200
            assert res.json() == {"open_id": OPEN_ID, "stream_id": "default"}

            # Delete the grant after the cookie was minted: the next request
            # must not keep honouring the cookie.
            _revoke()
            res = client.get("/who", headers=cookie)
            assert res.status_code == 403
    finally:
        _revoke()


def test_require_streamer_503_when_secret_unset(monkeypatch):
    monkeypatch.setattr(config, "TIKBOX_STREAMER_SESSION_SECRET", "")
    _grant()
    try:
        with TestClient(_streamer_app()) as client:
            res = client.get("/who", headers={"Cookie": f"{COOKIE_NAME}=anything"})
        assert res.status_code == 503
    finally:
        _revoke()


def test_mint_without_secret_is_503_not_traceback(monkeypatch):
    from fastapi import HTTPException

    monkeypatch.setattr(config, "TIKBOX_STREAMER_SESSION_SECRET", "")
    with pytest.raises(HTTPException) as excinfo:
        mint_streamer_session(OPEN_ID)
    assert excinfo.value.status_code == 503


# --- OAuth state store --------------------------------------------------------


@pytest.fixture(autouse=True)
def _clean_state():
    authbotlive_oauth.reset_state_store()
    yield
    authbotlive_oauth.reset_state_store()


def test_state_is_single_use():
    state = authbotlive_oauth.issue_state()
    assert authbotlive_oauth.consume_state(state) is True
    assert authbotlive_oauth.consume_state(state) is False


def test_state_expires():
    now = 1_000_000.0
    state = authbotlive_oauth.issue_state(now=now)
    assert (
        authbotlive_oauth.consume_state(
            state, now=now + authbotlive_oauth.STATE_TTL_SECONDS + 1
        )
        is False
    )


def test_state_store_stays_bounded():
    for _ in range(5000):
        authbotlive_oauth.issue_state()
    assert authbotlive_oauth.state_store_size() <= authbotlive_oauth.STATE_MAX_ENTRIES


def test_unknown_state_rejected():
    assert authbotlive_oauth.consume_state("never-issued") is False
    assert authbotlive_oauth.consume_state(None) is False


# --- AuthBotLive broker -------------------------------------------------------

BROKER = "https://authbotlive.example"
SERVICE_KEY = "service-key-0123456789"


class _FakeResponse:
    def __init__(self, status_code: int, body: object = None):
        self.status_code = status_code
        self._body = body

    def json(self):
        if isinstance(self._body, Exception):
            raise self._body
        return self._body


class _FakeClient:
    """Stands in for httpx.AsyncClient; records the one POST it receives."""

    def __init__(self, outcome):
        self.outcome = outcome
        self.calls: list[tuple[str, dict]] = []

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False

    async def post(self, url, **kwargs):
        self.calls.append((url, kwargs))
        if isinstance(self.outcome, Exception):
            raise self.outcome
        return self.outcome


def _fake_broker(monkeypatch, outcome):
    client = _FakeClient(outcome)
    monkeypatch.setattr(
        authbotlive_oauth.httpx, "AsyncClient", lambda *a, **k: client
    )
    monkeypatch.setattr(config, "TIKBOX_AUTHBOTLIVE_URL", BROKER)
    monkeypatch.setattr(config, "TIKBOX_AUTHBOTLIVE_SERVICE_KEY", SERVICE_KEY)
    return client


@pytest.mark.asyncio
async def test_successful_exchange_mints_cookie_with_open_id(monkeypatch):
    client = _fake_broker(
        monkeypatch,
        _FakeResponse(
            200,
            {
                "open_id": "broker_open_id_9",
                "union_id": "u",
                "display_name": "Alex",
                "avatar_url": "https://cdn.example/a.png",
            },
        ),
    )
    identity = await authbotlive_oauth.complete_login("one-time-code")
    assert identity == {
        "open_id": "broker_open_id_9",
        "display_name": "Alex",
        "avatar_url": "https://cdn.example/a.png",
    }
    url, kwargs = client.calls[0]
    assert url == BROKER + "/api/oauth/exchange"
    assert kwargs["json"] == {"code": "one-time-code", "client_id": "tikbox"}
    assert kwargs["headers"]["Authorization"] == f"Bearer {SERVICE_KEY}"

    # That open_id is what the cookie carries.
    monkeypatch.setattr(config, "TIKBOX_STREAMER_SESSION_SECRET", SECRET)
    cookie = mint_streamer_session(identity["open_id"])
    assert verify_streamer_session(cookie) == "broker_open_id_9"


@pytest.mark.asyncio
async def test_broker_401_mints_nothing(monkeypatch):
    _fake_broker(monkeypatch, _FakeResponse(401, {"error": "bad_service_key"}))
    assert await authbotlive_oauth.complete_login("code") is None


@pytest.mark.asyncio
async def test_network_failure_mints_nothing(monkeypatch):
    _fake_broker(monkeypatch, httpx.ConnectError("connection refused"))
    assert await authbotlive_oauth.complete_login("code") is None


@pytest.mark.asyncio
async def test_replayed_code_is_failed_login_not_crash(monkeypatch):
    _fake_broker(monkeypatch, _FakeResponse(400, {"error": "code_replayed"}))
    assert await authbotlive_oauth.complete_login("code") is None


@pytest.mark.asyncio
async def test_non_json_and_missing_open_id_are_failures(monkeypatch):
    _fake_broker(monkeypatch, _FakeResponse(200, ValueError("not json")))
    assert await authbotlive_oauth.complete_login("code") is None

    _fake_broker(monkeypatch, _FakeResponse(200, {"display_name": "no id"}))
    assert await authbotlive_oauth.complete_login("code") is None


def test_unset_service_key_refuses_with_503(monkeypatch):
    from fastapi import HTTPException

    monkeypatch.setattr(config, "TIKBOX_AUTHBOTLIVE_SERVICE_KEY", "")
    assert authbotlive_oauth.is_configured() is False
    with pytest.raises(HTTPException) as excinfo:
        authbotlive_oauth.require_configured()
    assert excinfo.value.status_code == 503


@pytest.mark.asyncio
async def test_unset_service_key_exchanges_nothing(monkeypatch):
    client = _fake_broker(monkeypatch, _FakeResponse(200, {"open_id": "x"}))
    monkeypatch.setattr(config, "TIKBOX_AUTHBOTLIVE_SERVICE_KEY", "")
    assert await authbotlive_oauth.complete_login("code") is None
    assert client.calls == []


def test_authorize_url_targets_broker_not_tiktok(monkeypatch):
    monkeypatch.setattr(config, "TIKBOX_AUTHBOTLIVE_URL", BROKER)
    monkeypatch.setattr(
        config,
        "TIKBOX_STREAMER_REDIRECT_URI",
        "https://tikbox.therealexv.com/stream/callback",
    )
    url = authbotlive_oauth.build_authorize_url("st4te")
    assert url.startswith(BROKER + "/oauth/authorize?")
    assert "client_id=tikbox" in url
    assert "redirect_uri=https%3A%2F%2Ftikbox.therealexv.com%2Fstream%2Fcallback" in url
    assert "state=st4te" in url


# --- ?next= on the streamer login ---------------------------------------------
#
# ``next`` is query-string input that ends up in a Location header, so it is a
# redirect target an attacker chooses. These tests pin that only same-origin
# relative paths survive the round trip and that every rejection falls back to
# /stream silently -- no error page, no redirect off the site.

def _stream_login_app() -> FastAPI:
    from backend.app.routers import stream as stream_routes

    app = FastAPI()
    app.include_router(stream_routes.page_router)
    return app


@pytest.fixture
def login_ready(monkeypatch):
    monkeypatch.setattr(config, "TIKBOX_AUTHBOTLIVE_URL", BROKER)
    monkeypatch.setattr(config, "TIKBOX_AUTHBOTLIVE_SERVICE_KEY", SERVICE_KEY)
    monkeypatch.setattr(
        config,
        "TIKBOX_STREAMER_REDIRECT_URI",
        "https://tikbox.therealexv.com/stream/callback",
    )


def _state_from(location: str) -> str:
    query = urlsplit(location).query
    return parse_qs(query)["state"][0]


def test_relative_next_survives_the_login_round_trip(streamer_secret, login_ready, monkeypatch):
    async def fake_complete_login(code: str):
        return {"open_id": OPEN_ID, "display_name": "", "avatar_url": ""}

    monkeypatch.setattr(authbotlive_oauth, "complete_login", fake_complete_login)
    client = TestClient(_stream_login_app())

    start = client.get(
        "/stream/login/tiktok", params={"next": "/stream/events"}, follow_redirects=False
    )
    assert start.status_code == 302
    state = _state_from(start.headers["location"])

    done = client.get(
        f"/stream/callback?code=one&state={state}", follow_redirects=False
    )
    assert done.status_code == 302
    assert done.headers["location"] == "/stream/events"
    assert COOKIE_NAME in done.headers.get("set-cookie", "")


def test_page_hands_the_next_target_to_the_login(streamer_secret):
    client = TestClient(_stream_login_app())
    response = client.get(
        "/stream", params={"next": "/stream/events"}, follow_redirects=False
    )
    assert response.status_code == 302
    assert response.headers["location"] == "/stream/login?next=%2Fstream%2Fevents"


@pytest.mark.parametrize(
    "hostile",
    [
        "//evil.com",
        "https://evil.com",
        "/\\evil.com",
        "/" + "a" * 600,
    ],
)
def test_unsafe_next_falls_back_to_stream(
    hostile, streamer_secret, login_ready, monkeypatch
):
    async def fake_complete_login(code: str):
        return {"open_id": OPEN_ID, "display_name": "", "avatar_url": ""}

    monkeypatch.setattr(authbotlive_oauth, "complete_login", fake_complete_login)
    client = TestClient(_stream_login_app())

    # The page will not even pass it on as a target.
    page = client.get("/stream", params={"next": hostile}, follow_redirects=False)
    assert page.status_code == 302
    assert page.headers["location"] == "/stream/login"

    # And the login ignores it if it is sent straight there.
    start = client.get("/stream/login/tiktok", params={"next": hostile}, follow_redirects=False)
    assert start.status_code == 302
    state = _state_from(start.headers["location"])
    done = client.get(
        f"/stream/callback?code=one&state={state}", follow_redirects=False
    )
    assert done.status_code == 302
    assert done.headers["location"] == "/stream"


# --- policy: TikBox never talks to TikTok -------------------------------------
#
# Policy, one sentence: TikBox never calls a TikTok API or OAuth endpoint (no
# token exchange, no user-info fetch, no authorize redirect); the one TikTok
# hostname allowed in the tree is a chat-sticker image-CDN allowlist, which is
# rendering, not an API call. Do not tighten the hostname rule back into a
# blanket ban -- that flags legitimate sticker images as a violation.

_SKIP_DIRS = {".git", ".venv", "node_modules", "__pycache__", "data", ".mypy_cache"}
_CODE_SUFFIXES = {
    ".py", ".js", ".mjs", ".cjs", ".ts", ".tsx", ".jsx",
    ".sh", ".bash", ".json", ".yml", ".yaml", ".toml", ".ini",
    ".env", ".example", ".conf",
}
#: The only file allowed to name a bare TikTok hostname (sticker CDN allowlist).
_EMOTE_ALLOWLIST_FILE = Path("ingest/src/connector.js")


def _iter_repo_text_files(root: Path, suffixes: set[str]):
    for path in root.rglob("*"):
        if not path.is_file() or any(part in _SKIP_DIRS for part in path.parts):
            continue
        if path.suffix not in suffixes and not path.name.startswith(".env"):
            continue
        try:
            yield path, path.read_text(encoding="utf-8", errors="ignore")
        except OSError:
            continue


def test_no_tiktok_api_endpoints_or_client_credentials():
    """No API/OAuth endpoint and no TikTok client credential anywhere.

    Spliced so this test does not itself contain the strings it forbids.
    """
    root = Path(__file__).resolve().parents[2]
    needles = (
        "open." + "tikto" + "kapis.com",
        "/v2/" + "oauth/",
        "/v2/" + "user/info/",
        "www." + "tik" + "tok.com" + "/v2/auth",
        "TIKBOX_TIK" + "TOK_CLIENT_KEY",
        "TIKBOX_TIK" + "TOK_CLIENT_SECRET",
    )
    offenders = {}
    for path, text in _iter_repo_text_files(root, _CODE_SUFFIXES):
        hits = [needle for needle in needles if needle in text]
        if hits:
            offenders[str(path.relative_to(root))] = hits
    assert offenders == {}, f"TikTok API/credential references: {offenders}"


def test_bare_tiktok_hostname_only_in_emote_allowlist():
    """A CDN hostname for chat stickers is not an API call; anything else is.

    ``*.html``/``*.css`` are out of scope: markup and ``img-src`` directives
    legitimately name image CDNs. Scripts, shell and config are in scope.
    """
    root = Path(__file__).resolve().parents[2]
    needle = "tik" + "tok.com"
    offenders = []
    for path, text in _iter_repo_text_files(
        root, {".py", ".js", ".mjs", ".cjs", ".sh", ".bash", ".json", ".toml", ".ini"}
    ):
        rel = path.relative_to(root)
        if rel == _EMOTE_ALLOWLIST_FILE:
            continue
        if needle in text:
            offenders.append(str(rel))
    assert offenders == [], f"TikTok hostname outside emote allowlist: {offenders}"


def test_no_api_endpoint_outside_emote_allowlist():
    """Inverse of the allowlist: nothing else may carry an API/OAuth path."""
    root = Path(__file__).resolve().parents[2]
    needles = ("tikto" + "kapis.com", "/v2/" + "oauth/")
    offenders = {}
    for path, text in _iter_repo_text_files(root, _CODE_SUFFIXES | {".md", ".html", ".css"}):
        rel = path.relative_to(root)
        if rel == _EMOTE_ALLOWLIST_FILE:
            continue
        hits = [needle for needle in needles if needle in text]
        if hits:
            offenders[str(rel)] = hits
    assert offenders == {}, f"TikTok endpoint outside the allowlist: {offenders}"


