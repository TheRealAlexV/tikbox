"""The visitor login surface: stream code, generic failures, limiter, logout.

Every failure test asserts the same sentence, because the privacy property is
that a caller cannot learn which of "unknown stream", "disabled stream", "no
code" and "wrong code" it hit. The limiter is exercised through the real
SQLite table, not a mock.
"""

import re

import pytest
from fastapi.testclient import TestClient

from backend.app import config, db, streamaccess
from backend.app.main import app

STREAMCODE_SECRET = "unit-test-streamcode-secret-0123456789"
OWNER = "owner@example.test"
SESSION_SECRET = "unit-test-session-secret-0123456789"
CODE = "open-sesame"
GENERIC = "That code did not work."


@pytest.fixture(autouse=True)
def configured(monkeypatch):
    monkeypatch.setattr(config, "TIKBOX_STREAMCODE_SECRET", STREAMCODE_SECRET, raising=False)
    monkeypatch.setattr(config, "TIKBOX_OWNER_EMAIL", OWNER, raising=False)
    monkeypatch.setattr(config, "TIKBOX_SESSION_SECRET", SESSION_SECRET, raising=False)
    monkeypatch.setattr(config, "STREAMCODE_TTL_SECONDS", 8 * 60 * 60, raising=False)


@pytest.fixture(autouse=True)
def clean():
    def wipe():
        with db.get_connection() as conn:
            conn.execute("DELETE FROM stream_access_failures")
            conn.execute("DELETE FROM streams WHERE id <> 'default'")

    wipe()
    with db.get_connection() as conn:
        conn.execute(
            "INSERT INTO streams (id, display_name, streamer_handle, enabled, "
            "sort_order, created_at, updated_at) VALUES "
            "('alpha', 'Alpha Room', 'alphahandle', 1, 10, 1, 1)"
        )
        conn.execute(
            "INSERT INTO streams (id, display_name, streamer_handle, enabled, "
            "sort_order, created_at, updated_at) VALUES "
            "('off', 'Disabled Room', 'offhandle', 0, 11, 1, 1)"
        )
        conn.execute(
            "INSERT INTO streams (id, display_name, streamer_handle, enabled, "
            "sort_order, created_at, updated_at) VALUES "
            "('bare', 'Bare Room', 'barehandle', 1, 12, 1, 1)"
        )
        conn.commit()
    yield
    wipe()


@pytest.fixture
def client(configured):
    with TestClient(app, base_url="https://testserver") as c:
        yield c


def _set_code(stream_id: str, code: str = CODE) -> None:
    with db.get_connection() as conn:
        conn.execute(
            "UPDATE streams SET access_code_hash = ?, "
            "code_version = COALESCE(code_version, 0) + 1 WHERE id = ?",
            (streamaccess.hash_code(code), stream_id),
        )
        conn.commit()


def _csrf(client: TestClient, stream_id: str = "alpha") -> str:
    page = client.get("/stream/login", params={"stream": stream_id})
    assert page.status_code == 200
    match = re.search(r'name="csrf" value="([^"]+)"', page.text)
    assert match, "the login form must carry its signed CSRF token"
    return match.group(1)


def _post(client: TestClient, stream_id: str, code: str, *, csrf: str | None = None,
          next_path: str = "/stream"):
    return client.post(
        "/stream/login/code",
        data={
            "stream": stream_id,
            "code": code,
            "csrf": _csrf(client, stream_id) if csrf is None else csrf,
            "next": next_path,
        },
        follow_redirects=False,
    )


def test_login_page_offers_both_options_and_names_the_stream(client):
    body = client.get("/stream/login", params={"stream": "alpha"}).text
    assert "read-only access to" in body
    assert "Alpha Room" in body
    assert "Continue with TikTok" in body
    assert "Stream access code" in body
    assert 'action="/stream/login/code"' in body
    assert "no access to settings, API keys or other streams" in body


def test_correct_code_sets_a_cookie_and_lands_on_next(client):
    _set_code("alpha")
    response = _post(client, "alpha", CODE, next_path="/stream/events")
    assert response.status_code == 302
    assert response.headers["location"] == "/stream/events"
    assert streamaccess.COOKIE_NAME in response.headers.get("set-cookie", "")


def test_wrong_code_gets_the_generic_message(client):
    _set_code("alpha")
    response = _post(client, "alpha", "not-the-code")
    assert response.status_code == 401
    assert GENERIC in response.text
    assert streamaccess.COOKIE_NAME not in response.headers.get("set-cookie", "")


def test_disabled_stream_gets_the_same_generic_message(client):
    _set_code("off")
    response = _post(client, "off", CODE)
    assert response.status_code == 401
    assert GENERIC in response.text
    # No tell-tale words that would distinguish this cause.
    assert "disabled" not in response.text.lower()


def test_stream_without_a_code_gets_the_same_shape(client):
    response = _post(client, "bare", CODE)
    assert response.status_code == 401
    assert GENERIC in response.text
    assert "no code" not in response.text.lower()


def test_unknown_stream_gets_the_same_generic_message(client):
    response = _post(client, "does-not-exist", CODE)
    assert response.status_code == 401
    assert GENERIC in response.text


def test_limiter_answers_429_after_five_failures(client):
    _set_code("alpha")
    for _ in range(streamaccess.RATE_MAX_FAILURES):
        assert _post(client, "alpha", "wrong").status_code == 401
    limited = _post(client, "alpha", "wrong")
    assert limited.status_code == 429
    assert "Too many attempts. Try again in" in limited.text
    assert re.search(r"Too many attempts\. Try again in \d+ seconds\.", limited.text)
    assert limited.headers.get("Retry-After", "").isdigit()
    # A correct code is refused too while the bucket is limited.
    assert _post(client, "alpha", CODE).status_code == 429


@pytest.mark.parametrize(
    "hostile",
    ["//evil.example/x", "https://evil.example/x", "\\\\evil.example\\x", "\\evil"],
)
def test_next_is_sanitised(client, hostile):
    _set_code("alpha")
    response = _post(client, "alpha", CODE, next_path=hostile)
    assert response.status_code == 302
    assert response.headers["location"] == "/stream"


def test_logout_clears_all_three_cookie_families(client):
    _set_code("alpha")
    logged_in = _post(client, "alpha", CODE)
    assert logged_in.status_code == 302
    client.cookies.set("tikbox_streamer", "stub")
    client.cookies.set("tikbox_session", "stub")
    client.cookies.set("tikbox_csrf", "stub")

    response = client.get("/stream/logout", follow_redirects=False)
    assert response.status_code == 302
    assert response.headers["location"] == "/stream/login"
    cleared = "\n".join(response.headers.get_list("set-cookie"))
    for name in (
        streamaccess.COOKIE_NAME,
        "tikbox_streamer",
        "tikbox_session",
        "tikbox_csrf",
    ):
        assert name in cleared, f"{name} must be cleared by logout"


def test_login_page_renders_without_a_streamcode_secret(client, monkeypatch):
    monkeypatch.setattr(config, "TIKBOX_STREAMCODE_SECRET", "", raising=False)
    body = client.get("/stream/login", params={"stream": "alpha"}).text
    assert "Stream access codes are not configured on this server." in body
    assert 'action="/stream/login/code"' not in body
