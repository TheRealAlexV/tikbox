"""Euler live-analytics OAuth: storage hardening, refresh, cache, payload shape.

Nothing here touches the network. ``euler_oauth._request`` and
``euler_analytics._request`` are the only transport seams, and every test that
needs an HTTP answer replaces one of them with a scripted fake. The four things
worth pinning:

* the grant file is 0600 inside a 0700 directory, and no route ever returns a
  token;
* a 401 costs exactly one refresh, a refresh failure is ``needs_reauth`` (not a
  retry loop), and a token within 60 s of expiry is refreshed before use;
* the 60 s cache means a second call in the same minute never hits upstream;
* the payload's misspelled ``views_by_setion`` is accepted, while a payload
  missing ``traffic_info.total`` produces a structured error listing the keys
  that are present.
"""

import json
import os
import stat
import time
import uuid

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from backend.app import config, euler_analytics, euler_oauth
from backend.app.db import get_connection
from backend.app.routers import euler as euler_router

ADMIN = "test-admin-token-euler-0123456789"
AUTH = {"Authorization": f"Bearer {ADMIN}"}


class FakeResponse:
    """The slice of ``httpx.Response`` these modules actually read."""

    def __init__(self, status=200, body=None, text=None):
        self.status_code = status
        self._body = body
        if text is not None:
            self.text = text
        else:
            self.text = json.dumps(body) if body is not None else ""

    def json(self):
        if self._body is None:
            raise ValueError("no json")
        return self._body


def _grant(now=None, **overrides):
    now = time.time() if now is None else now
    record = {
        "access_token": "access-token-AAA",
        "refresh_token": "refresh-token-RRR",
        "expires_at": now + 3600,
        "account": "Test Creator",
        "needs_reauth": False,
        "obtained_at": now,
        "refresh_expires_at": now + 30 * 24 * 3600,
    }
    record.update(overrides)
    return record


def _details_body(misspelled=True, traffic_total=True):
    data = {
        "traffic_conversion": {
            "unique_viewers": 1234,
            "impression_viewers": 987,
            "gifters": 42,
        },
        "detailed_metrics": {"viewers": {"follower": 700, "non_follower": 534}},
    }
    if traffic_total:
        data["traffic_info"] = {
            "total": {
                "following": 10,
                "live_recomm": 20,
                "others": 30,
                "share": 40,
                "video_recomm": 50,
            }
        }
    else:
        data["traffic_info"] = {"legacy_total": {"following": 1}}
    if misspelled:
        data["views_by_setion"] = [{"start": 0, "end": 60, "count": 5}]
    else:
        data["views_by_section"] = [{"start": 0, "end": 60, "count": 5}]
    return {"data": data}


@pytest.fixture(autouse=True)
def _isolated_state(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "STREAM_KEYS_DIR", str(tmp_path / "stream-keys"), raising=False)
    monkeypatch.setattr(euler_oauth, "CLIENT_ID", "test-client-id", raising=False)
    monkeypatch.setattr(euler_oauth, "CLIENT_SECRET", "", raising=False)
    monkeypatch.setattr(euler_oauth, "_states", {}, raising=False)
    euler_analytics.clear_cache()
    yield
    euler_analytics.clear_cache()


@pytest.fixture
def client(monkeypatch):
    """A minimal app carrying only the Euler router.

    ``main.py`` is registered by the release lane, not here, so the routes are
    mounted on a throwaway FastAPI app instead of mutating the shared one. The
    real auth dependency (``require_operator_401``) is kept, so the gate is
    exercised rather than bypassed.
    """
    monkeypatch.setattr(config, "TIKBOX_ADMIN_TOKEN", ADMIN, raising=False)
    mini = FastAPI()
    mini.include_router(euler_router.router)
    with TestClient(mini) as c:
        yield c


@pytest.fixture
def stream_id():
    sid = f"eu-{uuid.uuid4().hex[:10]}"
    handle = f"@{sid}"
    with get_connection() as conn:
        conn.execute(
            "INSERT OR IGNORE INTO streams "
            "(id, display_name, streamer_handle, enabled, sort_order, created_at, updated_at, "
            "last_room_id, last_room_id_at) "
            "VALUES (?, ?, ?, 1, 900, 0, 0, '7300000000000000001', 0)",
            (sid, sid, handle),
        )
    yield sid, handle
    with get_connection() as conn:
        conn.execute("DELETE FROM streams WHERE id = ?", (sid,))


# --- storage ------------------------------------------------------------------

def test_grant_file_is_0600_in_a_0700_directory():
    euler_oauth.save(_grant())
    directory = os.path.dirname(euler_oauth.store_path())
    assert stat.S_IMODE(os.stat(directory).st_mode) == 0o700
    assert stat.S_IMODE(os.stat(euler_oauth.store_path()).st_mode) == 0o600

    # A drifted mode is repaired on the next write, not trusted.
    os.chmod(euler_oauth.store_path(), 0o644)
    euler_oauth.save(_grant())
    assert stat.S_IMODE(os.stat(euler_oauth.store_path()).st_mode) == 0o600


def test_mask_never_reveals_more_than_four_characters():
    assert euler_oauth.mask("super-secret-token-1234") == "****1234"
    assert "super" not in euler_oauth.mask("super-secret-token-1234")
    assert euler_oauth.mask(None) == "<none>"


def test_authorize_url_carries_the_fixed_scope():
    url = euler_oauth.authorize_url("the-state", "http://127.0.0.1:8983/callback")
    assert url.startswith("https://www.eulerstream.com/tiktok/oauth/authorize?")
    assert "scope=webcast%3Alive_analytics" in url
    assert "response_type=code" in url
    assert "state=the-state" in url
    assert "client_id=test-client-id" in url


@pytest.mark.asyncio
async def test_exchange_persists_immediately_and_reports_the_host(monkeypatch):
    seen = []

    async def fake_request(method, url, **kwargs):
        seen.append((method, url, kwargs["data"]))
        return FakeResponse(
            200,
            {
                "access_token": "A1",
                "refresh_token": "R1",
                "expires_in": 3600,
                "display_name": "Creator",
            },
        )

    monkeypatch.setattr(euler_oauth, "_request", fake_request)

    grant = await euler_oauth.exchange("the-code", "http://127.0.0.1:8983/callback")
    assert seen[0][0] == "POST"
    assert seen[0][1] == "https://api.eulerstream.com/tiktok/oauth/token"
    assert seen[0][2]["grant_type"] == "authorization_code"
    assert seen[0][2]["code"] == "the-code"
    assert grant["token_host"] == "https://api.eulerstream.com"
    assert grant["expires_at"] > time.time() + 3000

    stored = euler_oauth.load()
    assert stored["access_token"] == "A1"
    assert stored["account"] == "Creator"


@pytest.mark.asyncio
async def test_exchange_error_carries_eulers_own_body(monkeypatch):
    async def fake_request(method, url, **kwargs):
        return FakeResponse(
            422,
            {
                "code": 422,
                "message": "Validation Error",
                "detail": {"body.client_secret": {"message": "Required"}},
            },
        )

    monkeypatch.setattr(euler_oauth, "_request", fake_request)

    with pytest.raises(euler_oauth.EulerOAuthError) as excinfo:
        await euler_oauth.exchange("bad-code", "http://127.0.0.1:8983/callback")
    assert excinfo.value.status == 422
    assert "Validation Error" in str(excinfo.value)
    assert "the-code" not in str(excinfo.value)


# --- routes -------------------------------------------------------------------

def test_status_never_returns_a_token(client):
    record = _grant()
    euler_oauth.save(record)
    response = client.get("/api/euler/status", headers=AUTH)
    assert response.status_code == 200
    body = response.json()
    assert "access-token-AAA" not in response.text
    assert "refresh-token-RRR" not in response.text
    assert body == {
        "configured": True,
        "authorized": True,
        "expires_at": record["expires_at"],
        "account": "Test Creator",
        "needs_reauth": False,
    }


def test_status_requires_the_operator(client):
    # No bearer and no cookie: require_operator_401 says 401, not the cookie
    # path's 403, because there is no session to renew.
    assert client.get("/api/euler/status").status_code == 401


def test_analytics_route_normalises_and_hides_the_token(client, stream_id, monkeypatch):
    sid, handle = stream_id
    euler_oauth.save(_grant())
    calls = []

    async def fake_request(method, url, **kwargs):
        calls.append((method, url, kwargs.get("headers", {})))
        return FakeResponse(200, _details_body())

    monkeypatch.setattr(euler_analytics, "_request", fake_request)

    response = client.get(f"/api/euler/analytics?stream={sid}", headers=AUTH)
    assert response.status_code == 200
    assert "access-token-AAA" not in response.text
    assert response.json() == {
        "traffic": {
            "following": 10,
            "live_recomm": 20,
            "others": 30,
            "share": 40,
            "video_recomm": 50,
        },
        "conversion": {"unique_viewers": 1234, "impression_viewers": 987, "gifters": 42},
        "viewers": {"follower": 700, "non_follower": 534},
        "raw_misspelled_section": True,
    }
    assert calls[0][1].endswith(
        "/webcast/anchors/me/rooms/7300000000000000001/details"
    )
    assert calls[0][2]["x-oauth-token"] == "access-token-AAA"
    assert "x-cookie-header" not in calls[0][2]


def test_analytics_route_reports_unknown_stream(client):
    assert (
        client.get("/api/euler/analytics?stream=does-not-exist", headers=AUTH).status_code == 404
    )


def test_authorize_start_is_operator_only_and_mints_state(client):
    assert client.post("/api/euler/authorize-start").status_code == 401
    response = client.post("/api/euler/authorize-start", headers=AUTH)
    assert response.status_code == 200
    body = response.json()
    assert body["authorize_url"].startswith("https://www.eulerstream.com/tiktok/oauth/authorize?")
    assert euler_oauth.consume_state(body["state"]) is True
    assert euler_oauth.consume_state(body["state"]) is False


# --- refresh ------------------------------------------------------------------

@pytest.mark.asyncio
async def test_401_triggers_exactly_one_refresh_then_success(monkeypatch):
    euler_oauth.save(_grant())
    refreshes = []

    async def fake_token_request(form):
        refreshes.append(form["grant_type"])
        return _grant(access_token="access-token-NEW", expires_at=9_999_999_999.0), "https://api.eulerstream.com"

    monkeypatch.setattr(euler_oauth, "_token_request", fake_token_request)

    seen_tokens = []

    async def fake_details(room_id, token):
        seen_tokens.append(token)
        if token == "access-token-AAA":
            raise euler_analytics.AuthFailure(401)
        return _details_body()

    monkeypatch.setattr(euler_analytics, "fetch_details", fake_details)

    result = await euler_analytics.get_analytics("room-1")
    assert result["traffic"]["following"] == 10
    assert refreshes == ["refresh_token"]
    assert seen_tokens == ["access-token-AAA", "access-token-NEW"]
    assert euler_oauth.load()["access_token"] == "access-token-NEW"


@pytest.mark.asyncio
async def test_refresh_failure_flags_needs_reauth_and_does_not_loop(monkeypatch):
    euler_oauth.save(_grant())
    attempts = []

    async def fake_token_request(form):
        attempts.append(form)
        raise euler_oauth.EulerOAuthError("refresh refused", 400, '{"error":"invalid_grant"}')

    monkeypatch.setattr(euler_oauth, "_token_request", fake_token_request)

    async def fake_details(room_id, token):  # pragma: no cover - must not be reached
        raise AssertionError("details must not be called when refresh is required")

    monkeypatch.setattr(euler_analytics, "fetch_details", fake_details)

    with pytest.raises(euler_oauth.NeedsReauthError):
        await euler_analytics.get_analytics("room-2", now=_grant()["expires_at"] + 10)

    assert len(attempts) == 1
    assert euler_oauth.status()["needs_reauth"] is True


@pytest.mark.asyncio
async def test_token_within_60_seconds_of_expiry_is_refreshed_first(monkeypatch):
    euler_oauth.save(_grant(expires_at=1_700_000_030.0))  # 30 s away
    refreshes = []

    async def fake_token_request(form):
        refreshes.append(form["grant_type"])
        return _grant(access_token="access-token-FRESH", expires_at=1_700_003_600.0), "api"

    monkeypatch.setattr(euler_oauth, "_token_request", fake_token_request)

    async def fake_details(room_id, token):
        return _details_body()

    monkeypatch.setattr(euler_analytics, "fetch_details", fake_details)

    await euler_analytics.get_analytics("room-3", now=1_700_000_000.0)
    assert refreshes == ["refresh_token"]


# --- cache --------------------------------------------------------------------

@pytest.mark.asyncio
async def test_cache_hit_does_not_call_upstream(monkeypatch):
    euler_oauth.save(_grant())
    hits = []

    async def fake_details(room_id, token):
        hits.append(room_id)
        return _details_body()

    monkeypatch.setattr(euler_analytics, "fetch_details", fake_details)

    now = 1_700_000_000.0
    first = await euler_analytics.get_analytics("room-4", now=now)
    second = await euler_analytics.get_analytics("room-4", now=now + 30)
    assert first == second
    assert hits == ["room-4"]

    await euler_analytics.get_analytics("room-4", now=now + 61)
    assert hits == ["room-4", "room-4"]


# --- payload shape ------------------------------------------------------------

def test_missing_traffic_info_total_is_a_structured_shape_error():
    payload = _details_body(traffic_total=False)
    with pytest.raises(euler_analytics.ShapeChangedError) as excinfo:
        euler_analytics.normalise(payload)
    assert excinfo.value.where == "data.traffic_info.total"
    assert "legacy_total" in excinfo.value.present
    assert "legacy_total" in str(excinfo.value)


def test_shape_error_route_lists_present_keys(client, stream_id, monkeypatch):
    sid, _ = stream_id
    euler_oauth.save(_grant())

    async def fake_details(room_id, token):
        return _details_body(traffic_total=False)

    monkeypatch.setattr(euler_analytics, "fetch_details", fake_details)

    response = client.get(f"/api/euler/analytics?stream={sid}", headers=AUTH)
    assert response.status_code == 502
    body = response.json()
    assert body["error"] == "shape_changed"
    assert body["where"] == "data.traffic_info.total"
    assert "legacy_total" in body["present"]


def test_misspelled_views_by_setion_is_accepted():
    result = euler_analytics.normalise(_details_body(misspelled=True))
    assert result["raw_misspelled_section"] is True
    assert result["conversion"]["unique_viewers"] == 1234


def test_correctly_spelled_section_is_also_accepted():
    result = euler_analytics.normalise(_details_body(misspelled=False))
    assert result["raw_misspelled_section"] is False
