"""Integration-client tests that never need the live apps.

Every live-only check is marked ``TIKBOX_LIVE_TESTS=1`` so this suite is green
on a machine without OBS, JockeyBox, ShockBox or ShutterBox.
"""

import asyncio
import base64
import hashlib
import json
import os
import socket

import pytest

from backend.app import config
from backend.app.actions_engine import (
    ActionsEngine,
    SongQueueManager,
    validate_entity_ids,
    validate_ha_target,
    validate_webhook_url,
)
from backend.app.livebox.jockeybox_client import (
    JockeyBoxClient,
    JockeyBoxError,
    cue_path,
    transport_path,
)
from backend.app.livebox.shockbox_client import ShockBoxClient, ShockBoxError
from backend.app.livebox.shutterbox_client import ShutterBoxClient, ShutterBoxOffline
from backend.app.obs_client import (
    ObsClient,
    ObsRequestError,
    ObsUnavailable,
    build_auth_string,
)

LIVE = os.getenv("TIKBOX_LIVE_TESTS") == "1"
live_only = pytest.mark.skipif(not LIVE, reason="needs the live app (TIKBOX_LIVE_TESTS=1)")


# ---------------------------------------------------------------- SSRF guard


def test_webhook_rejects_loopback(monkeypatch):
    def fake_getaddrinfo(host, port, **kwargs):
        assert host == "127.0.0.1"
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("127.0.0.1", 0))]

    monkeypatch.setattr(socket, "getaddrinfo", fake_getaddrinfo)
    with pytest.raises(ValueError, match="blocked address"):
        validate_webhook_url("https://127.0.0.1/hook")


def test_webhook_rejects_link_local_metadata(monkeypatch):
    def fake_getaddrinfo(host, port, **kwargs):
        assert host == "169.254.169.254"
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("169.254.169.254", 0))]

    monkeypatch.setattr(socket, "getaddrinfo", fake_getaddrinfo)
    with pytest.raises(ValueError, match="blocked address"):
        validate_webhook_url("https://169.254.169.254/latest/meta-data/")


def _aaaa(host, address):
    return [(socket.AF_INET6, socket.SOCK_STREAM, 6, "", (address, 0, 0, 0))]


def test_webhook_rejects_ipv4_mapped_loopback_aaaa(monkeypatch):
    """::ffff:127.0.0.1 is not inside ::1/128; it must be unwrapped and refused."""
    monkeypatch.setattr(
        socket, "getaddrinfo", lambda h, p, **kw: _aaaa(h, "::ffff:127.0.0.1")
    )
    with pytest.raises(ValueError, match="blocked address"):
        validate_webhook_url("https://mapped-loopback.test/hook")


def test_webhook_rejects_ipv4_mapped_metadata_aaaa(monkeypatch):
    monkeypatch.setattr(
        socket, "getaddrinfo", lambda h, p, **kw: _aaaa(h, "::ffff:169.254.169.254")
    )
    with pytest.raises(ValueError, match="blocked address"):
        validate_webhook_url("https://mapped-metadata.test/latest/meta-data/")


def test_webhook_rejects_ipv6_link_local(monkeypatch):
    monkeypatch.setattr(socket, "getaddrinfo", lambda h, p, **kw: _aaaa(h, "fe80::1"))
    with pytest.raises(ValueError, match="blocked address"):
        validate_webhook_url("https://link-local.test/hook")


def test_webhook_rejects_carrier_grade_nat(monkeypatch):
    """100.64.0.0/10 is not RFC1918 but is still not a public destination."""
    monkeypatch.setattr(
        socket, "getaddrinfo", lambda h, p, **kw: [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("100.64.1.2", 0))]
    )
    with pytest.raises(ValueError, match="blocked address"):
        validate_webhook_url("https://cgnat.test/hook")


def test_webhook_rejects_plain_http():
    with pytest.raises(ValueError, match="https"):
        validate_webhook_url("http://example.com/hook")


def test_webhook_rejects_lookalike_host(monkeypatch):
    """A public-looking name that resolves to a private address is refused."""
    def fake_getaddrinfo(host, port, **kwargs):
        assert host == "hooks.cdn-lookalike.test"
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("10.1.2.3", 0))]

    monkeypatch.setattr(socket, "getaddrinfo", fake_getaddrinfo)
    with pytest.raises(ValueError, match="blocked address"):
        validate_webhook_url("https://hooks.cdn-lookalike.test/x")


def test_webhook_rejects_credentials_in_url():
    with pytest.raises(ValueError, match="credentials"):
        validate_webhook_url("https://user:pass@example.com/hook")


def test_webhook_accepts_allowlisted_host(monkeypatch):
    def boom(*args, **kwargs):  # allowlisted hosts must not be resolved
        raise AssertionError("allowlisted host was resolved")

    monkeypatch.setattr(socket, "getaddrinfo", boom)
    host, pinned = validate_webhook_url(
        "https://hooks.example.com/hook", allow_hosts=["hooks.example.com"]
    )
    assert host == "hooks.example.com"
    assert pinned == []


def test_webhook_accepts_public_host_and_pins(monkeypatch):
    def fake_getaddrinfo(host, port, **kwargs):
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", 0))]

    monkeypatch.setattr(socket, "getaddrinfo", fake_getaddrinfo)
    host, pinned = validate_webhook_url("https://example.com/hook")
    assert host == "example.com"
    assert pinned == ["93.184.216.34"]


@pytest.mark.asyncio
async def test_engine_webhook_action_rejects_loopback():
    engine = ActionsEngine()
    result = await engine.execute_action(
        "webhook", {"url": "https://127.0.0.1/steal", "payload": {"a": 1}}
    )
    assert result["status"] == "rejected"
    assert "blocked" in result["error"]


# ------------------------------------------------------- Home Assistant guard


def test_ha_allows_known_domain_and_service():
    assert validate_ha_target("light", "turn_on") == ("light", "turn_on")
    assert validate_ha_target("notify", "mobile_app_alex") == ("notify", "mobile_app_alex")


@pytest.mark.parametrize(
    "domain,service",
    [
        ("../light", "turn_on"),
        ("light", "../turn_off"),
        ("light/../script", "turn_on"),
        ("camera", "turn_on"),
        ("shell_command", "rm"),
        ("light", "turn_on; rm -rf /"),
    ],
)
def test_ha_rejects_injection_and_unknown_domains(domain, service):
    with pytest.raises(ValueError):
        validate_ha_target(domain, service)


def test_ha_entity_id_validation():
    validate_entity_ids({"entity_id": "light.stream_room"})
    validate_entity_ids({"entity_id": ["light.a", "switch.b"]})
    with pytest.raises(ValueError):
        validate_entity_ids({"entity_id": "light.stream_room; DROP TABLE"})


@pytest.mark.asyncio
async def test_engine_ha_action_rejects_unknown_domain():
    engine = ActionsEngine()
    result = await engine.execute_action(
        "homeassistant", {"domain": "shell_command", "service": "reboot"}
    )
    assert result["status"] == "rejected"


# --------------------------------------------------------------- JockeyBox


def test_jockeybox_paths_match_the_real_router():
    assert cue_path("a", 1, "recall") == "/cue/a/1/recall"
    assert cue_path("B", "q", "capture") == "/cue/b/q/capture"
    assert cue_path("a", "quick", "recall") == "/cue/a/q/recall"
    assert transport_path("b") == "/transport/b/playpause"
    with pytest.raises(JockeyBoxError):
        cue_path("c", 1, "recall")
    with pytest.raises(JockeyBoxError):
        cue_path("a", 9, "recall")
    with pytest.raises(JockeyBoxError):
        cue_path("a", 1, "next")


class _FakeResponse:
    status = 200

    async def text(self):
        return '{"ok":true}'

    async def json(self, content_type=None):
        return {"ok": True}

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False


class _FakeSession:
    closed = False

    def __init__(self):
        self.calls = []

    def request(self, method, url, **kwargs):
        self.calls.append((method, url, kwargs))
        return _FakeResponse()

    async def close(self):
        self.closed = True


@pytest.mark.asyncio
async def test_jockeybox_request_carries_token_and_real_route():
    client = JockeyBoxClient(base_url="http://127.0.0.1:17890", token="tok-123")
    client._resolved = "http://127.0.0.1:17890"
    client._session = _FakeSession()

    await client.recall("a", 2)
    await client.play_pause("b")
    await client.set_sync("tempo", True)
    await client.add_sound(url="https://youtu.be/x")

    method, url, kwargs = client._session.calls[0]
    assert (method, url) == ("POST", "http://127.0.0.1:17890/cue/a/2/recall")
    assert kwargs["headers"]["X-JockeyBox-Token"] == "tok-123"
    assert client._session.calls[1][1].endswith("/transport/b/playpause")
    assert client._session.calls[2][1].endswith("/transport/sync/tempo")
    assert client._session.calls[2][2]["json"] == {"enabled": True}
    assert client._session.calls[3][1].endswith("/sounds/add")


@pytest.mark.asyncio
async def test_song_queue_manager_uses_real_jockeybox_route(monkeypatch, tmp_path):
    manager = SongQueueManager(jockeybox_url="http://127.0.0.1:17890", db_path=str(tmp_path / "q.db"))
    from backend.app.db import init_db

    init_db(str(tmp_path / "q.db"))

    calls = []

    async def fake_add_sound(self, path=None, url=None):
        calls.append(("add_sound", path, url))
        return {"ok": True}

    monkeypatch.setattr(JockeyBoxClient, "add_sound", fake_add_sound)
    monkeypatch.setattr(JockeyBoxClient, "close", lambda self: asyncio.sleep(0))

    result = await manager.add_request("u1", "viewer", "song")
    assert calls and calls[0][0] == "add_sound"
    assert result["jockeybox_synced"] is True


# ---------------------------------------------------------------- ShockBox


@pytest.mark.asyncio
async def test_shockbox_live_payload_validation():
    client = ShockBoxClient()
    with pytest.raises(ShockBoxError):
        await client.live("notifications", {"message": "invented field"})
    with pytest.raises(ShockBoxError):
        await client.live("notifications", {"origin": "tikbox"})
    with pytest.raises(ShockBoxError):
        await client.live("wall", {"spec": {}})


@pytest.mark.asyncio
async def test_shockbox_request_bodies_match_the_routes(monkeypatch):
    client = ShockBoxClient(base_url="http://127.0.0.1:8972")
    seen = []

    async def fake_request(method, path, payload=None):
        seen.append((method, path, payload))
        return {"ok": True}

    monkeypatch.setattr(client, "_request", fake_request)
    await client.wall_cmd("ratio.force", {"mode": "16:9"})
    await client.notify_live(pool_id="gift")
    await client.dialog_live(any_message=True)

    assert seen[0] == ("POST", "/api/wall/cmd", {"cmd": "ratio.force", "args": {"mode": "16:9"}})
    assert seen[1][1] == "/api/notifications/live"
    assert seen[1][2]["poolId"] == "gift"
    assert seen[2][1] == "/api/dialogs/live"
    assert seen[2][2]["any"] is True


# -------------------------------------------------------------- ShutterBox


def test_shutterbox_urls_carry_the_token():
    client = ShutterBoxClient(token="abc123")
    assert client.ws_url_with_token() == "ws://127.0.0.1:47821/?token=abc123"
    assert client.http_url_with_token() == "http://127.0.0.1:47822/?token=abc123"


@pytest.mark.asyncio
async def test_shutterbox_absent_pipe_fails_typed_and_fast():
    client = ShutterBoxClient(pipe_path="/nonexistent/tikbox-test.pipe", retry_delays=(0.0,))
    with pytest.raises(ShutterBoxOffline):
        await asyncio.wait_for(client.pipe({"cmd": "next"}), timeout=5)


# -------------------------------------------------------------------- OBS


class _FakeObsSocket:
    def __init__(self):
        self.sent = []
        self.closed = False

    async def send_json(self, data):
        self.sent.append(data)

    async def close(self):
        self.closed = True


def test_obs_auth_hash_pipeline():
    password, salt, challenge = "hunter2", "c2FsdA==", "Y2hhbGxlbmdl"
    secret = base64.b64encode(hashlib.sha256((password + salt).encode()).digest()).decode()
    expected = base64.b64encode(hashlib.sha256((secret + challenge).encode()).digest()).decode()
    assert build_auth_string(password, salt, challenge) == expected
    # A different password must not produce the same value.
    assert build_auth_string("wrong", salt, challenge) != expected


@pytest.mark.asyncio
async def test_obs_request_response_correlation_and_error():
    client = ObsClient(url="ws://127.0.0.1:4455", password="")
    fake = _FakeObsSocket()
    client._ws = fake
    client._identified = True

    task = asyncio.create_task(client.request("GetCurrentProgramScene"))
    for _ in range(5):
        await asyncio.sleep(0)
    request_id = fake.sent[0]["d"]["requestId"]
    assert fake.sent[0]["d"]["requestType"] == "GetCurrentProgramScene"

    client._handle_frame(
        json.dumps(
            {
                "op": 7,
                "d": {
                    "requestType": "GetCurrentProgramScene",
                    "requestId": request_id,
                    "requestStatus": {"result": True, "code": 100},
                    "responseData": {"currentProgramSceneName": "Live"},
                },
            }
        )
    )
    assert await task == {"currentProgramSceneName": "Live"}

    bad = asyncio.create_task(client.request("SetCurrentProgramScene", {"sceneName": "NoSuchScene"}))
    for _ in range(5):
        await asyncio.sleep(0)
    bad_id = fake.sent[-1]["d"]["requestId"]
    client._handle_frame(
        json.dumps(
            {
                "op": 7,
                "d": {
                    "requestType": "SetCurrentProgramScene",
                    "requestId": bad_id,
                    "requestStatus": {"result": False, "code": 600, "comment": "No source was found"},
                },
            }
        )
    )
    with pytest.raises(ObsRequestError) as exc_info:
        await bad
    assert exc_info.value.code == 600
    assert "No source was found" in str(exc_info.value)


@pytest.mark.asyncio
async def test_obs_shutdown_closes_cleanly():
    client = ObsClient(url="ws://127.0.0.1:4455")
    fake = _FakeObsSocket()
    client._ws = fake
    client._identified = True

    pending = asyncio.create_task(client.request("GetSceneList"))
    for _ in range(5):
        await asyncio.sleep(0)

    await client.close()

    with pytest.raises(ObsUnavailable):
        await pending
    assert client._ws is None
    assert client.identified is False
    assert fake.closed is True

    # A closed client refuses new work instead of reconnecting.
    with pytest.raises(ObsUnavailable):
        await client.request("GetSceneList")


# ------------------------------------------------------------- live checks


@live_only
@pytest.mark.asyncio
async def test_obs_live_read_only_probe():
    client = ObsClient()
    try:
        scene = await client.get_current_program_scene()
        assert isinstance(scene, str) and scene
        with pytest.raises(ObsRequestError):
            await client.set_current_program_scene("TikBox__definitely_not_a_scene__")
    finally:
        await client.close()


@live_only
@pytest.mark.asyncio
async def test_jockeybox_live_cues():
    client = JockeyBoxClient()
    try:
        assert await client.get_cues()
    finally:
        await client.close()


@live_only
@pytest.mark.asyncio
async def test_shockbox_live_health():
    client = ShockBoxClient()
    try:
        assert await client.health()
    finally:
        await client.close()


@live_only
@pytest.mark.asyncio
async def test_shutterbox_live_pipe():
    client = ShutterBoxClient()
    assert await client.pipe({"cmd": "next"})
