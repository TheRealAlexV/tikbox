"""Authentication regression guard.

The security property these tests enforce is a trust boundary, not prompt
hardening: every mutating HTTP route must refuse an unauthenticated caller, and
the ``/ingest`` WebSocket must refuse a bad handshake token *before* accept.

The route list is read from ``app.routes`` rather than hard-coded, so a newly
added mutating route cannot silently escape the gate -- if someone adds a POST
without ``Depends(require_admin)``, ``test_every_mutating_route_requires_admin_token``
fails and names the offender.
"""

import inspect
import logging
import os
import re
from pathlib import Path

import pytest
from fastapi.routing import APIRoute
from fastapi.testclient import TestClient
from starlette.websockets import WebSocketDisconnect

from backend.app import auth as auth_module
from backend.app import config
from backend.app.db import get_connection
from backend.app.main import app

ADMIN_TOKEN = "test-admin-token-0123456789"
INGEST_TOKEN = "test-ingest-token-abcdefghij"


@pytest.fixture
def client():
    # raise_server_exceptions=False so an authenticated route that 500s on an
    # empty body surfaces as a status code instead of exploding the assertion.
    with TestClient(app, raise_server_exceptions=False) as c:
        yield c


@pytest.fixture
def admin_token(monkeypatch):
    monkeypatch.setattr(config, "TIKBOX_ADMIN_TOKEN", ADMIN_TOKEN, raising=False)
    return ADMIN_TOKEN


@pytest.fixture
def ingest_token(monkeypatch):
    monkeypatch.setattr(config, "TIKBOX_INGEST_TOKEN", INGEST_TOKEN, raising=False)
    return INGEST_TOKEN


# Routes that legitimately stay open even though they accept a mutating method.
OPEN_MUTATING_ROUTES = {
    # Credential-verification endpoint: it *is* the auth check. Requiring the
    # admin token to verify a token would be circular and break login.
    ("POST", "/api/auth/verify"),
}

_MUTATING_METHODS = {"POST", "PUT", "PATCH", "DELETE"}


def _iter_api_routes(routes):
    """Yield every APIRoute, recursing into included routers.

    This FastAPI version keeps ``include_router`` results as nested
    ``_IncludedRouter`` objects instead of flattening them, so a flat scan of
    ``app.routes`` would see zero APIRoutes and make every assertion vacuous.
    """
    for route in routes:
        if isinstance(route, APIRoute):
            yield route
            continue
        nested = getattr(route, "original_router", None)
        if nested is not None:
            yield from _iter_api_routes(nested.routes)
            continue
        sub = getattr(route, "routes", None)
        if sub:
            yield from _iter_api_routes(sub)


def _mutating_routes():
    """(method, path) for every mutating APIRoute registered on the app."""
    return [
        (method, route.path)
        for route in _iter_api_routes(app.routes)
        for method in sorted(route.methods & _MUTATING_METHODS)
    ]


def _concrete(path: str) -> str:
    """Replace ``{param}`` placeholders with a dummy path segment."""
    return re.sub(r"\{[^}]+\}", "test", path)


def _auth_headers(token: str) -> dict:
    return {"Authorization": f"Bearer {token}"}


# ---------------------------------------------------------------------------
# The regression guard: every mutating route, enumerated from the app itself.
# ---------------------------------------------------------------------------

def test_route_enumeration_finds_mutating_routes():
    # Guard against the enumeration silently matching nothing (which would make
    # every assertion below vacuous).
    routes = _mutating_routes()
    assert len(routes) > 10
    paths = {p for _, p in routes}
    assert "/api/actions/trigger" in paths
    assert "/api/points/{user_id}/adjust" in paths


def test_every_mutating_route_requires_admin_token(admin_token, client):
    missing = []
    for method, path in _mutating_routes():
        if (method, path) in OPEN_MUTATING_ROUTES:
            continue
        resp = client.request(method, _concrete(path), json={})
        if resp.status_code != 401:
            missing.append((method, path, resp.status_code))
    assert not missing, f"mutating routes did not require a token: {missing}"


def test_every_mutating_route_accepts_admin_token(admin_token, client):
    rejected = []
    for method, path in _mutating_routes():
        if (method, path) in OPEN_MUTATING_ROUTES:
            continue
        resp = client.request(
            method, _concrete(path), json={}, headers=_auth_headers(admin_token)
        )
        if resp.status_code == 401:
            rejected.append((method, path))
    assert not rejected, f"valid admin token was rejected on: {rejected}"


@pytest.mark.parametrize(
    "method,path,body",
    [
        # A representative happy path: with a valid token these return 200, not
        # just "not 401". Routes that need richer bodies are covered by the
        # "accepts admin token" assertion above.
        ("POST", "/api/simulator/gift", {}),
        ("POST", "/api/overlay/clear", {}),
        ("POST", "/api/actions/wheel/spin", {}),
        ("POST", "/api/tts/mute", {"muted": True}),
    ],
)
def test_gated_route_returns_200_with_valid_token(admin_token, client, method, path, body):
    resp = client.request(method, path, json=body, headers=_auth_headers(admin_token))
    assert resp.status_code == 200, f"{method} {path} -> {resp.status_code}: {resp.text}"


# ---------------------------------------------------------------------------
# Wrong / malformed / missing credentials.
# ---------------------------------------------------------------------------

def test_wrong_token_is_rejected(admin_token, client):
    resp = client.post("/api/overlay/clear", headers=_auth_headers("not-the-token"))
    assert resp.status_code == 401


@pytest.mark.parametrize(
    "header",
    [
        "",                     # present but empty
        "Bearer",               # scheme with no token
        "Bearer   ",            # scheme and only whitespace
        "Basic dXNlcjpwYXNz",   # wrong scheme
        "token-without-scheme", # raw token, not Bearer
    ],
)
def test_malformed_authorization_header_is_rejected(admin_token, client, header):
    resp = client.post("/api/overlay/clear", headers={"Authorization": header})
    assert resp.status_code == 401


def test_missing_authorization_header_is_rejected(admin_token, client):
    assert client.post("/api/overlay/clear").status_code == 401


# ---------------------------------------------------------------------------
# Fail closed: token unset means refuse, never open.
# ---------------------------------------------------------------------------

def test_fail_closed_when_admin_token_unset(monkeypatch, client):
    monkeypatch.setattr(config, "TIKBOX_ADMIN_TOKEN", "", raising=False)
    rejected = []
    for method, path in _mutating_routes():
        if (method, path) in OPEN_MUTATING_ROUTES:
            continue
        # Even a caller *presenting* a token must be refused when none is set.
        resp = client.request(
            method, _concrete(path), json={}, headers=_auth_headers("anything")
        )
        if resp.status_code != 401:
            rejected.append((method, path, resp.status_code))
    assert not rejected, f"routes were open while admin token unset: {rejected}"


# ---------------------------------------------------------------------------
# Constant-time comparison.
# ---------------------------------------------------------------------------

def test_constant_time_compare_is_used(monkeypatch, admin_token, client):
    # Source-level: the comparator must be hmac.compare_digest, not ==.
    assert "hmac.compare_digest" in inspect.getsource(auth_module)

    calls = {"n": 0}
    real = __import__("hmac").compare_digest

    def spy(a, b):
        calls["n"] += 1
        return real(a, b)

    monkeypatch.setattr(auth_module.hmac, "compare_digest", spy)
    client.post("/api/overlay/clear", headers=_auth_headers(admin_token))
    assert calls["n"] >= 1, "require_admin did not use hmac.compare_digest"


# ---------------------------------------------------------------------------
# The token must never leak into logs.
# ---------------------------------------------------------------------------

def test_token_never_appears_in_logs(admin_token, client, caplog):
    secret_supplied = "SUPERSECRET-DO-NOT-LOG-9f8e7d"
    with caplog.at_level(logging.DEBUG):
        resp = client.post("/api/overlay/clear", headers=_auth_headers(secret_supplied))
    assert resp.status_code == 401
    # Neither the presented value nor the configured value may be logged.
    assert secret_supplied not in caplog.text
    assert ADMIN_TOKEN not in caplog.text
    # And a rejection was actually logged (so the assertion above is meaningful).
    assert "bad token" in caplog.text.lower()


# ---------------------------------------------------------------------------
# Scoped simulator token: simulator routes yes, admin routes no.
#
# This credential exists so a second team can drive /api/simulator without
# holding TIKBOX_ADMIN_TOKEN, which would also unlock stream deletion and the
# clear routes. The negative half (rejected on admin routes) is the whole point
# of the change and is asserted explicitly, not implied.
# ---------------------------------------------------------------------------

SIMULATOR_TOKEN = "test-simulator-token-fedcba9876"


@pytest.fixture
def simulator_token(monkeypatch):
    monkeypatch.setattr(config, "TIKBOX_SIMULATOR_TOKEN", SIMULATOR_TOKEN, raising=False)
    return SIMULATOR_TOKEN


SIMULATOR_ROUTES = [
    ("POST", "/api/simulator/gift", {"gift_name": "Rose", "combo_count": 5}),
    ("POST", "/api/simulator/chat", {"comment": "hello"}),
    ("POST", "/api/simulator/events/batch", {"preset": "gift", "count": 1}),
]

# Admin-only routes the scoped token must never open. Two different kinds on
# purpose: a stream mutation and two clear routes.
ADMIN_ONLY_ROUTES = [
    ("DELETE", "/api/streams/default", {}),
    ("POST", "/api/overlay/clear", {}),
    ("POST", "/api/tts/queue/clear", {}),
]


def test_admin_token_still_works_on_simulator_routes(admin_token, client):
    """No regression for existing callers: the admin token is unchanged there."""
    resp = client.post(
        "/api/simulator/gift",
        json={"gift_name": "Rose", "combo_count": 5},
        headers=_auth_headers(admin_token),
    )
    assert resp.status_code == 200, resp.text


@pytest.mark.parametrize("method,path,body", SIMULATOR_ROUTES)
def test_simulator_token_works_on_simulator_routes(
    simulator_token, admin_token, client, method, path, body
):
    resp = client.request(method, path, json=body, headers=_auth_headers(simulator_token))
    assert resp.status_code == 200, f"{method} {path} -> {resp.status_code}: {resp.text}"


@pytest.mark.parametrize("method,path,body", ADMIN_ONLY_ROUTES)
def test_simulator_token_rejected_on_admin_routes(
    simulator_token, admin_token, client, method, path, body
):
    resp = client.request(method, path, json=body, headers=_auth_headers(simulator_token))
    assert resp.status_code in (401, 403), f"{method} {path} -> {resp.status_code}"

# The clear route lives on the simulator router but is not a simulator action:
# it deletes rows. It must be admin-gated even though its siblings are not.
#
# The hole this guards: ``events`` is written only by the simulator, so a real
# viewer's points row never has a matching event row. Clear's "no activity left"
# check therefore finds zero for every real viewer, and a fabricated simulated
# event naming that viewer made them a deletion candidate. Two simulator-token
# calls erased a real balance.
CLEAR_STREAM = "auth-clear-scope"
# The admin test owns a second stream: the refused-clear test above leaves a
# simulated event behind on CLEAR_STREAM (that is the point of it), so sharing
# one stream would make the exact counts below depend on test order.
CLEAR_STREAM_ADMIN = "auth-clear-scope-admin"

def _seed_real_viewer(user_id: str, points: int = 1250, stream: str = CLEAR_STREAM) -> None:
    with get_connection() as conn:
        conn.execute(
            "INSERT OR IGNORE INTO streams "
            "(id, display_name, streamer_handle, enabled, sort_order, created_at, updated_at) "
            "VALUES (?, ?, ?, 1, 0, 1700000000, 1700000000)",
            (stream, stream, f"@{stream}"),
        )
        conn.execute(
            "INSERT OR REPLACE INTO user_points "
            "(stream_id, user_id, username, display_name, points, total_diamonds_gifted, last_seen, source) "
            "VALUES (?, ?, ?, ?, ?, 40, 1700000000, 'sim')",
            (stream, user_id, user_id, user_id, points),
        )
        conn.commit()

def _points_row(user_id: str, stream: str = CLEAR_STREAM):
    with get_connection() as conn:
        return conn.execute(
            "SELECT points FROM user_points WHERE stream_id = ? AND user_id = ?",
            (stream, user_id),
        ).fetchone()

def test_simulator_token_cannot_delete_a_real_viewers_points(
    simulator_token, client
):
    """Red before the fix: the token reached clear and erased a real balance."""
    real = "auth_clear_real_viewer"
    _seed_real_viewer(real)
    try:
        # Step 1: fabricate an event naming the real viewer (allowed, and it credits
        # points -- that is the simulator's job).
        resp = client.post(
            "/api/simulator/gift",
            json={
                "username": "Impostor",
                "user_id": real,
                "gift_name": "Rose",
                "combo_count": 1,
                "stream_id": CLEAR_STREAM,
            },
            headers=_auth_headers(simulator_token),
        )
        assert resp.status_code == 200, resp.text

        # Step 2: clear that stream. Must be refused, and the row must survive.
        resp = client.post(
            "/api/simulator/events/clear",
            params={"stream": CLEAR_STREAM},
            headers=_auth_headers(simulator_token),
        )
        assert resp.status_code in (401, 403), (
            f"simulator token reached the destructive clear route: "
            f"{resp.status_code} {resp.text}"
        )
        row = _points_row(real)
        assert row is not None, "real viewer's points row was deleted by the simulator token"
    finally:
        with get_connection() as conn:
            conn.execute("DELETE FROM streams WHERE id = ?", (CLEAR_STREAM,))
            conn.commit()

def test_admin_token_still_clears_simulated_events(
    admin_token, simulator_token, client
):
    """The operator path is unchanged: admin clears, and only simulated rows go."""
    real = "auth_clear_real_untouched"
    _seed_real_viewer(real, points=777, stream=CLEAR_STREAM_ADMIN)
    _seed_real_viewer("auth_clear_sim_viewer", points=0, stream=CLEAR_STREAM_ADMIN)
    try:
        resp = client.post(
            "/api/simulator/gift",
            json={
                "username": "DemoViewer",
                "user_id": "auth_clear_sim_viewer",
                "gift_name": "Rose",
                "combo_count": 1,
                "stream_id": CLEAR_STREAM_ADMIN,
            },
            headers=_auth_headers(simulator_token),
        )
        assert resp.status_code == 200, resp.text

        resp = client.post(
            "/api/simulator/events/clear",
            params={"stream": CLEAR_STREAM_ADMIN},
            headers=_auth_headers(admin_token),
        )
        assert resp.status_code == 200, resp.text
        body = resp.json()
        assert body["events_deleted"] == 1
        assert body["user_points_deleted"] == 1
        assert _points_row("auth_clear_sim_viewer", stream=CLEAR_STREAM_ADMIN) is None
        kept = _points_row(real, stream=CLEAR_STREAM_ADMIN)
        assert kept is not None and kept["points"] == 777
    finally:
        with get_connection() as conn:
            conn.execute("DELETE FROM streams WHERE id = ?", (CLEAR_STREAM_ADMIN,))
            conn.commit()


def test_simulator_token_disabled_when_unset(admin_token, client, monkeypatch):
    """Unset means OFF, never 'empty token accepted'."""
    monkeypatch.setattr(config, "TIKBOX_SIMULATOR_TOKEN", "", raising=False)
    assert (
        client.post(
            "/api/simulator/gift", json={}, headers=_auth_headers(SIMULATOR_TOKEN)
        ).status_code
        == 401
    )
    assert (
        client.post(
            "/api/simulator/gift", json={}, headers=_auth_headers(admin_token)
        ).status_code
        == 200
    )
    # An empty bearer value is not a credential either.
    assert (
        client.post(
            "/api/simulator/gift", json={}, headers={"Authorization": "Bearer "}
        ).status_code
        == 401
    )


@pytest.mark.parametrize(
    "header",
    [
        None,                            # no Authorization header at all
        "Bearer",                        # scheme, no token
        "Bearer " + SIMULATOR_TOKEN[:-1],  # truncated
        "Bearer " + SIMULATOR_TOKEN + "x",  # wrong (superset)
        "Bearer totally-different-token",   # wrong
        SIMULATOR_TOKEN,                 # raw, not Bearer
    ],
)
def test_simulator_route_rejects_bad_credentials(admin_token, client, monkeypatch, header):
    monkeypatch.setattr(config, "TIKBOX_SIMULATOR_TOKEN", SIMULATOR_TOKEN, raising=False)
    headers = {} if header is None else {"Authorization": header}
    assert client.post("/api/simulator/gift", json={}, headers=headers).status_code == 401


# ---------------------------------------------------------------------------
# /ingest: reject before accept.
# ---------------------------------------------------------------------------

def test_ingest_rejects_missing_token(ingest_token, client):
    with pytest.raises(WebSocketDisconnect):
        with client.websocket_connect("/ingest") as ws:
            pass


def test_ingest_rejects_wrong_token(ingest_token, client):
    with pytest.raises(WebSocketDisconnect):
        with client.websocket_connect(
            "/ingest", headers={"Authorization": "Bearer wrong-token"}
        ) as ws:
            pass


def test_ingest_fails_closed_when_token_unset(monkeypatch, client):
    monkeypatch.setattr(config, "TIKBOX_INGEST_TOKEN", "", raising=False)
    with pytest.raises(WebSocketDisconnect):
        with client.websocket_connect(
            "/ingest", headers={"Authorization": "Bearer anything"}
        ) as ws:
            pass


def test_ingest_accepts_bearer_header(ingest_token, client):
    # No exception == the handshake was accepted. The token rides in the
    # Authorization header, never in the URL.
    with client.websocket_connect(
        "/ingest", headers={"Authorization": f"Bearer {ingest_token}"}
    ) as ws:
        pass


def test_ingest_refuses_query_string_token(ingest_token, client):
    """The query-string path is removed, not deprecated.

    A *valid* token in ``?token=`` with no header must still be refused with
    WS_1008 before accept(): a second accepted channel is the leak. Asserting
    the close code (not just that it closed) pins the pre-accept rejection.
    """
    with pytest.raises(WebSocketDisconnect) as excinfo:
        with client.websocket_connect(f"/ingest?token={ingest_token}") as ws:
            pass
    assert excinfo.value.code == 1008


def test_viewers_frame_requires_the_ingest_token(ingest_token, client):
    """The viewers path rides /ingest, so it inherits that gate exactly.

    A public caller must not be able to write a viewer count, and the refusal is
    the same pre-accept 1008 as an event frame -- not a per-frame check after
    the socket is already open.
    """
    import json

    frame = {
        "type": "viewers",
        "stream_id": "auth-viewers-probe",
        "viewers": 99999,
        "total_users": 1,
        "anonymous": 0,
        "timestamp": 1796876945.4,
    }
    for headers in ({}, {"Authorization": "Bearer " + ADMIN_TOKEN}):
        with pytest.raises(WebSocketDisconnect) as excinfo:
            with client.websocket_connect("/ingest", headers=headers) as ws:
                ws.send_text(json.dumps(frame))
        assert excinfo.value.code == 1008

    with get_connection() as conn:
        row = conn.execute(
            "SELECT viewers FROM stream_viewers WHERE stream_id = ?",
            ("auth-viewers-probe",),
        ).fetchone()
    assert row is None


# ---------------------------------------------------------------------------
# Deliberately-open browser-source routes still serve without a token.
# ---------------------------------------------------------------------------

@pytest.mark.parametrize(
    "path",
    ["/overlays", "/overlays/", "/overlays/alerts", "/overlays/common.css", "/overlays/overlay-client.js"],
)
def test_overlay_pages_open_without_token(client, path):
    resp = client.get(path)
    assert resp.status_code == 200, f"{path} -> {resp.status_code}"


def test_overlay_settings_get_open_without_token(client):
    assert client.get("/api/overlay/settings").status_code == 200


def test_tts_audio_get_is_not_admin_gated(admin_token, client):
    # The audio stream is fetched by the browser source with no header; a
    # missing buffer must be 404, never 401 (which would mean it got gated).
    resp = client.get("/api/v1/tts/audio/does-not-exist")
    assert resp.status_code == 404


def test_ingest_status_requires_admin_token(admin_token, client):
    """Operator state (handle, connection timing) is not anonymous."""
    assert client.get("/api/ingest/status").status_code == 401
    resp = client.get("/api/ingest/status", headers=_auth_headers(admin_token))
    assert resp.status_code == 200

# ------------------------------------------------------------- dev fallback
# ``/api/auth/verify`` is deliberately unauthenticated (it IS the check), so the
# dev fallback it carries must not exist on a deployed box. It used to accept
# tok_dev_* / dev-secret-token as role=admin everywhere, gated only on
# ``not IS_PRODUCTION`` -- and ``IS_PRODUCTION`` is False when TIKBOX_ENV is
# absent, so the bypass was live by default and refused only because a deployed
# box happened to set TIKBOX_ENV. The gate now requires an explicit opt-in
# (``TIKBOX_DEV_TOKENS=1``) *and* non-production. conftest.py sets the opt-in for
# the suite so the branch is reachable; each test flips it per case.

async def _no_authbot(_token):
    return None


@pytest.mark.parametrize("token", ["dev-secret-token", "tok_dev_anything"])
def test_dev_tokens_are_not_credentials_without_opt_in(client, monkeypatch, token):
    """Regression lock: absence of the opt-in refuses, on a dev box."""
    from backend.app.routers import auth as auth_router

    monkeypatch.setattr(config, "IS_PRODUCTION", False, raising=False)
    monkeypatch.setattr(config, "DEV_TOKENS_ENABLED", False, raising=False)
    monkeypatch.setattr(auth_router.authbot_client, "verify_token", _no_authbot, raising=False)

    res = client.post("/api/auth/verify", json={"token": token})

    assert res.status_code == 200
    body = res.json()
    assert body["valid"] is False, f"{token!r} authenticated with no opt-in"
    assert body["error"] == "Invalid token"
    assert body["role"] != "admin"


@pytest.mark.parametrize("token", ["dev-secret-token", "tok_dev_anything"])
def test_dev_tokens_work_with_opt_in_outside_production(client, monkeypatch, token):
    from backend.app.routers import auth as auth_router

    monkeypatch.setattr(config, "IS_PRODUCTION", False, raising=False)
    monkeypatch.setattr(config, "DEV_TOKENS_ENABLED", True, raising=False)
    monkeypatch.setattr(auth_router.authbot_client, "verify_token", _no_authbot, raising=False)

    res = client.post("/api/auth/verify", json={"token": token})

    assert res.status_code == 200
    body = res.json()
    assert body["valid"] is True
    assert body["role"] == "admin"


@pytest.mark.parametrize("token", ["dev-secret-token", "tok_dev_anything"])
def test_dev_tokens_are_not_credentials_in_production(client, monkeypatch, token):
    """The production gate holds on its own: opting in cannot re-enable it."""
    from backend.app.routers import auth as auth_router

    monkeypatch.setattr(config, "IS_PRODUCTION", True, raising=False)
    monkeypatch.setattr(config, "DEV_TOKENS_ENABLED", True, raising=False)
    monkeypatch.setattr(auth_router.authbot_client, "verify_token", _no_authbot, raising=False)

    res = client.post("/api/auth/verify", json={"token": token})

    assert res.status_code == 200
    body = res.json()
    assert body["valid"] is False, f"{token!r} authenticated in production"
    assert body["role"] != "admin"


def test_dev_tokens_flag_defaults_to_off_when_env_absent():
    """Absence must mean refusal at the source, not just at the gate.

    ``config`` reads the env at import, so the only honest check is a fresh
    interpreter with TIKBOX_DEV_TOKENS unset. AuthBot and the DB are never
    touched by importing config alone.
    """
    import subprocess
    import sys

    backend_dir = Path(__file__).resolve().parents[1]
    env = {k: v for k, v in os.environ.items() if k != "TIKBOX_DEV_TOKENS"}
    env["TIKBOX_DB_PATH"] = os.environ["TIKBOX_TEST_DB_PATH"]

    out = subprocess.run(
        [sys.executable, "-c", "import app.config as c; print(int(c.DEV_TOKENS_ENABLED))"],
        cwd=str(backend_dir),
        env=env,
        capture_output=True,
        text=True,
        timeout=60,
    )

    assert out.returncode == 0, out.stderr
    assert out.stdout.strip() == "0", "dev tokens must be OFF when the env var is absent"
