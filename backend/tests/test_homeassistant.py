"""Home Assistant service calls must reach Home Assistant.

The router used to echo its own request body back as a fake success, so the two
Stream Deck keys that drive it did nothing. These tests stub the transport and
assert the exact request that leaves TikBox: URL, method, auth header, body and
timeout. A test that only asserted 200 on the old code would pass while nothing
was sent.
"""

import json

import aiohttp
import pytest
from fastapi.testclient import TestClient

from backend.app import config
from backend.app.main import app
from backend.app.routers import homeassistant as ha

client = TestClient(app)

HA_URL = "http://ha.test:8123"
HA_TOKEN = "ha-secret-token"


class FakeResponse:
    def __init__(self, status, payload):
        self.status = status
        self._payload = payload

    async def json(self):
        return self._payload

    async def text(self):
        return json.dumps(self._payload)

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False


class FakeSession:
    """Records the transport call instead of opening a socket."""

    calls = []
    reply = (200, [{"entity_id": "light.desk"}])

    def __init__(self, *args, **kwargs):
        pass

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False

    def post(self, url, **kwargs):
        type(self).calls.append((url, kwargs))
        return FakeResponse(*type(self).reply)

    def get(self, url, **kwargs):  # the route must never fall back to GET
        raise AssertionError(f"unexpected GET {url}")


@pytest.fixture
def ha_transport(monkeypatch):
    FakeSession.calls = []
    FakeSession.reply = (200, [{"entity_id": "light.desk"}])
    # Patch the aiohttp module the router uses, not a module attribute the old
    # echo-only router never had: the test must fail on its behaviour, not on a
    # fixture AttributeError.
    monkeypatch.setattr(aiohttp, "ClientSession", FakeSession)
    monkeypatch.setattr(config, "HA_URL", HA_URL, raising=False)
    monkeypatch.setattr(config, "HA_TOKEN", HA_TOKEN, raising=False)
    return FakeSession


def test_call_service_forwards_to_home_assistant(ha_transport):
    res = client.post(
        "/api/homeassistant/call_service",
        json={
            "domain": "light",
            "service": "turn_on",
            "entity_id": "light.desk",
            "service_data": {"brightness": 180},
        },
    )

    assert res.status_code == 200
    assert len(ha_transport.calls) == 1
    url, kwargs = ha_transport.calls[0]
    assert url == f"{HA_URL}/api/services/light/turn_on"
    assert kwargs["headers"]["Authorization"] == f"Bearer {HA_TOKEN}"
    assert kwargs["json"] == {"brightness": 180, "entity_id": "light.desk"}
    assert kwargs["timeout"].total == ha.HA_TIMEOUT_S
    assert res.json()["http_status"] == 200
    assert res.json()["response"] == [{"entity_id": "light.desk"}]


def test_toggle_uses_the_entity_domain(ha_transport):
    res = client.post("/api/homeassistant/toggle", json={"entity_id": "switch.smart_plug"})

    assert res.status_code == 200
    url, kwargs = ha_transport.calls[0]
    assert url == f"{HA_URL}/api/services/switch/toggle"
    assert kwargs["json"] == {"entity_id": "switch.smart_plug"}


def test_missing_token_is_a_503_not_a_fake_success(ha_transport, monkeypatch):
    monkeypatch.setattr(ha.config, "HA_TOKEN", "", raising=False)

    res = client.post("/api/homeassistant/toggle", json={"entity_id": "switch.smart_plug"})

    assert res.status_code == 503
    assert res.json()["detail"] == "Home Assistant is not configured"
    assert ha_transport.calls == []


@pytest.mark.parametrize(
    "body",
    [
        {"domain": "shell_command", "service": "run", "entity_id": "light.desk"},
        {"domain": "light", "service": "turn_on_forever", "entity_id": "light.desk"},
        {"domain": "light", "service": "turn_on", "entity_id": "../../etc/passwd"},
    ],
)
def test_disallowed_target_never_reaches_the_transport(ha_transport, body):
    res = client.post("/api/homeassistant/call_service", json=body)

    assert res.status_code == 400
    assert ha_transport.calls == []


def test_home_assistant_error_status_is_passed_through(ha_transport):
    ha_transport.reply = (400, {"message": "Service not found"})

    res = client.post(
        "/api/homeassistant/call_service",
        json={"domain": "light", "service": "turn_on", "entity_id": "light.desk"},
    )

    assert res.status_code == 400
    body = res.json()
    assert body["http_status"] == 400
    assert body["status"] == "error"
    assert body["response"] == {"message": "Service not found"}
