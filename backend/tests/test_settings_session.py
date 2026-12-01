"""Phase 5a: owner session cookie, without moving the bearer path.

Every refusal case asserts the status *and* that nothing was minted. The
tampered and expired cases are proven directly against ``require_operator``,
with an injected clock for expiry, so the suite never waits.
"""

import logging
import re

import pytest
from fastapi import Depends, FastAPI
from fastapi.testclient import TestClient

from backend.app import auth, config
from backend.app.auth import require_admin, require_operator
from backend.app.main import app

OWNER = "owner@example.test"
SECRET = "unit-test-session-secret-0123456789"
ADMIN = "test-admin-token-0123456789"


def _cookie_headers(response) -> list[str]:
    return response.headers.get_list("set-cookie")


def _single_cookie(response, name: str) -> str:
    matches = [h for h in _cookie_headers(response) if h.startswith(f"{name}=")]
    assert len(matches) == 1, f"expected one {name} Set-Cookie, got {matches}"
    return matches[0]


def _probe_app() -> FastAPI:
    """Tiny app whose only job is to exercise the real dependency."""
    probe = FastAPI()

    @probe.get("/probe", dependencies=[Depends(require_operator)])
    async def get_probe():
        return {"ok": True}

    @probe.post("/probe", dependencies=[Depends(require_operator)])
    async def post_probe():
        return {"ok": True}

    return probe


def _probe_client() -> TestClient:
    # https so the Secure cookies are not dropped by the client cookie jar.
    return TestClient(_probe_app(), base_url="https://testserver")


@pytest.fixture
def configured(monkeypatch):
    monkeypatch.setattr(config, "TIKBOX_OWNER_EMAIL", OWNER, raising=False)
    monkeypatch.setattr(config, "TIKBOX_SESSION_SECRET", SECRET, raising=False)


@pytest.fixture
def settings_client():
    with TestClient(app, base_url="https://testserver") as client:
        yield client


def _mint_for_test(now: int | None = None, lifetime: int = auth.SESSION_LIFETIME_SECONDS):
    return auth.mint_session(SECRET, OWNER, lifetime=lifetime, now=now)


# --- mint and authenticate ----------------------------------------------------

def test_valid_header_mints_and_authenticates(configured, settings_client):
    response = settings_client.get("/settings", headers={"X-Auth-Request-Email": OWNER})
    assert response.status_code == 200

    session_cookie = _single_cookie(response, auth.SESSION_COOKIE)
    csrf_cookie = _single_cookie(response, auth.CSRF_COOKIE)
    for flag in ("HttpOnly", "Secure", "SameSite=lax", "Path=/", "Max-Age=43200"):
        assert flag in session_cookie, (flag, session_cookie)
    assert "HttpOnly" not in csrf_cookie
    assert "Secure" in csrf_cookie

    value = session_cookie.split(";", 1)[0].split("=", 1)[1]
    assert auth.verify_session(value, SECRET, OWNER)

    with _probe_client() as probe:
        ok = probe.get("/probe", cookies={auth.SESSION_COOKIE: value})
    assert ok.status_code == 200


def test_owner_match_is_case_insensitive_and_stripped(configured, settings_client):
    response = settings_client.get(
        "/settings", headers={"X-Auth-Request-Email": f"  {OWNER.upper()}  "}
    )
    assert response.status_code == 200
    assert _single_cookie(response, auth.SESSION_COOKIE)


# --- mint refusals: flat 403, nothing set -------------------------------------

def test_wrong_email_forbidden_and_mints_nothing(configured, settings_client):
    response = settings_client.get(
        "/settings", headers={"X-Auth-Request-Email": "intruder@example.test"}
    )
    assert response.status_code == 403
    assert _cookie_headers(response) == []


def test_missing_email_header_forbidden(configured, settings_client):
    response = settings_client.get("/settings")
    assert response.status_code == 403
    assert _cookie_headers(response) == []


def test_unset_owner_email_forbidden(monkeypatch, settings_client):
    monkeypatch.setattr(config, "TIKBOX_OWNER_EMAIL", "", raising=False)
    monkeypatch.setattr(config, "TIKBOX_SESSION_SECRET", SECRET, raising=False)
    response = settings_client.get("/settings", headers={"X-Auth-Request-Email": OWNER})
    assert response.status_code == 403
    assert _cookie_headers(response) == []


def test_unset_secret_forbidden(monkeypatch, settings_client):
    monkeypatch.setattr(config, "TIKBOX_OWNER_EMAIL", OWNER, raising=False)
    monkeypatch.setattr(config, "TIKBOX_SESSION_SECRET", "", raising=False)
    response = settings_client.get("/settings", headers={"X-Auth-Request-Email": OWNER})
    assert response.status_code == 403
    assert _cookie_headers(response) == []


# --- cookie authentication refusals -------------------------------------------

def test_tampered_signature_forbidden(configured):
    value, _ = _mint_for_test()
    expiry, signature = value.split(".")
    flipped = "0" if signature[-1] != "0" else "1"
    tampered = f"{expiry}.{signature[:-1]}{flipped}"
    assert not auth.verify_session(tampered, SECRET, OWNER)
    with _probe_client() as probe:
        response = probe.get("/probe", cookies={auth.SESSION_COOKIE: tampered})
    assert response.status_code == 403
    assert response.json() == {"detail": "Forbidden"}


def test_malformed_cookie_forbidden(configured):
    with _probe_client() as probe:
        for bad in ("", "garbage", "123.not-hex", "abc.def.ghi", "0." + "a" * 64):
            response = probe.get("/probe", cookies={auth.SESSION_COOKIE: bad})
            assert response.status_code == 403, bad


def test_expired_cookie_forbidden(configured, monkeypatch):
    expired, expiry = _mint_for_test(now=1_000_000, lifetime=10)
    assert auth.verify_session(expired, SECRET, OWNER, now=1_000_000)
    monkeypatch.setattr(auth, "_now", lambda: expiry)
    assert not auth.verify_session(expired, SECRET, OWNER)
    with _probe_client() as probe:
        response = probe.get("/probe", cookies={auth.SESSION_COOKIE: expired})
    assert response.status_code == 403


def test_cookie_signed_for_other_email_forbidden(configured):
    value, _ = auth.mint_session(SECRET, "someone-else@example.test")
    with _probe_client() as probe:
        response = probe.get("/probe", cookies={auth.SESSION_COOKIE: value})
    assert response.status_code == 403


# --- bearer path is untouched --------------------------------------------------

def test_bearer_still_works_with_no_cookie_and_no_owner(monkeypatch):
    monkeypatch.setattr(config, "TIKBOX_ADMIN_TOKEN", ADMIN, raising=False)
    monkeypatch.setattr(config, "TIKBOX_OWNER_EMAIL", "", raising=False)
    monkeypatch.setattr(config, "TIKBOX_SESSION_SECRET", "", raising=False)

    with _probe_client() as probe:
        assert probe.get("/probe", headers={"Authorization": f"Bearer {ADMIN}"}).status_code == 200
        assert probe.get("/probe").status_code == 403

    # Real mutating route, real require_admin. The conftest override is removed
    # for the duration so this exercises the production gate.
    override = app.dependency_overrides.pop(require_admin, None)
    try:
        with TestClient(app) as client:
            response = client.post(
                "/api/simulator/events/clear",
                headers={"Authorization": f"Bearer {ADMIN}"},
            )
        assert response.status_code == 200
    finally:
        if override is not None:
            app.dependency_overrides[require_admin] = override


def test_bearer_does_not_need_csrf_on_mutation(monkeypatch):
    monkeypatch.setattr(config, "TIKBOX_ADMIN_TOKEN", ADMIN, raising=False)
    with _probe_client() as probe:
        response = probe.post("/probe", headers={"Authorization": f"Bearer {ADMIN}"})
    assert response.status_code == 200


# --- CSRF double-submit for cookie-auth mutations -----------------------------

def test_cookie_mutation_without_csrf_forbidden(configured):
    value, _ = _mint_for_test()
    with _probe_client() as probe:
        response = probe.post("/probe", cookies={auth.SESSION_COOKIE: value})
    assert response.status_code == 403


def test_cookie_mutation_with_wrong_csrf_forbidden(configured):
    value, _ = _mint_for_test()
    with _probe_client() as probe:
        response = probe.post(
            "/probe",
            cookies={auth.SESSION_COOKIE: value, auth.CSRF_COOKIE: "expected"},
            headers={"X-CSRF-Token": "different"},
        )
    assert response.status_code == 403


def test_cookie_mutation_with_correct_csrf_succeeds(configured):
    value, _ = _mint_for_test()
    csrf = "csrf-token-0123456789"
    with _probe_client() as probe:
        response = probe.post(
            "/probe",
            cookies={auth.SESSION_COOKIE: value, auth.CSRF_COOKIE: csrf},
            headers={"X-CSRF-Token": csrf},
        )
    assert response.status_code == 200


# --- the settings page itself -------------------------------------------------

def test_page_renders_every_section(configured, settings_client):
    body = settings_client.get(
        "/settings", headers={"X-Auth-Request-Email": OWNER}
    ).text
    for section in ("streams", "delivery", "budget", "economy", "security", "danger"):
        assert f'id="{section}"' in body, section
    # default is undeletable and every delete control for it is disabled,
    # never a button that would 400 on click.
    for tag in re.findall(r"<button[^>]*data-delete-stream=\"default\"[^>]*>", body):
        assert "disabled" in tag, tag
    assert "default cannot be deleted" in body
    assert "?stream=default" in body


def test_page_data_requires_the_session_cookie(configured, settings_client):
    assert settings_client.get("/settings/data").status_code == 403
    settings_client.get("/settings", headers={"X-Auth-Request-Email": OWNER})
    response = settings_client.get("/settings/data")
    assert response.status_code == 200
    payload = response.json()
    assert payload["budget"]["cap"] >= 1
    assert [row["id"] for row in payload["streams"]] == ["default"]


# --- no secret material in logs ------------------------------------------------

def test_rejections_never_log_cookie_or_secret(configured, settings_client, caplog):
    value, _ = _mint_for_test()
    tampered = value[:-1] + ("0" if value[-1] != "0" else "1")
    with caplog.at_level(logging.WARNING):
        settings_client.get("/settings", headers={"X-Auth-Request-Email": "nope@example.test"})
        with _probe_client() as probe:
            probe.get("/probe", cookies={auth.SESSION_COOKIE: tampered})
    text = caplog.text
    assert SECRET not in text
    assert value not in text
    assert tampered not in text
    assert "rejected" in text

# --- a second page load must not rotate the CSRF token ------------------------

def _cookie_from(response, name: str) -> str:
    for header in _cookie_headers(response):
        if header.startswith(f"{name}="):
            return header.split(";", 1)[0].split("=", 1)[1]
    raise AssertionError(f"no {name} Set-Cookie in {_cookie_headers(response)}")


def test_second_settings_load_reuses_the_live_csrf_token(configured, settings_client):
    """Two tabs, one token: rotating it 403s a save from the tab that was first.

    The jar replays what the first load set, so a second GET models the second
    tab. The save after it uses the *first* response's token on purpose.
    """
    first = settings_client.get("/settings", headers={"X-Auth-Request-Email": OWNER})
    assert first.status_code == 200
    csrf = _cookie_from(first, auth.CSRF_COOKIE)
    assert csrf

    second = settings_client.get("/settings", headers={"X-Auth-Request-Email": OWNER})
    assert second.status_code == 200
    assert _cookie_from(second, auth.CSRF_COOKIE) == csrf, (
        "a second /settings load minted a new CSRF token; the first tab's save "
        "would now 403"
    )

    created = settings_client.post(
        "/api/streams",
        json={"id": "csrf-stable-probe", "streamer_handle": "@csrfprobe"},
        headers={"X-CSRF-Token": csrf},
    )
    assert created.status_code == 201, created.text
    settings_client.delete(
        "/api/streams/csrf-stable-probe", headers={"X-CSRF-Token": csrf}
    )
