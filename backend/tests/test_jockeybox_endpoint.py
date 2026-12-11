"""JockeyBox endpoint-file discovery and token precedence.

The app publishes ``{port, token, pid, startedUtc}`` to
``%APPDATA%\\JockeyBox\\api-endpoint.json`` and rewrites it on token rotation.
Before this, the client sent an empty token, got 401, and swept 17890..17900
before every poll. These tests pin the replacement behaviour.
"""

import json

import aiohttp
import pytest

import backend.app.livebox.jockeybox_client as jc


class _Resp:
    def __init__(self, status, body="{}"):
        self.status = status
        self._body = body

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc_info):
        return False

    async def text(self):
        return self._body

    async def json(self, content_type=None):
        return json.loads(self._body)


class _Session:
    """aiohttp-shaped session; ``responder(method, url, headers)`` decides."""

    closed = False

    def __init__(self, responder=None):
        self.calls = []
        self._responder = responder or (lambda method, url, headers: (200, "{}"))

    def _answer(self, method, url, headers):
        self.calls.append((method, url, (headers or {}).get("X-JockeyBox-Token")))
        status, body = self._responder(method, url, headers or {})
        return _Resp(status, body)

    def get(self, url, headers=None):
        return self._answer("GET", url, headers)

    def request(self, method, url, json=None, headers=None):
        return self._answer(method, url, headers)

    async def close(self):
        pass


@pytest.fixture(autouse=True)
def _clean_boundary(monkeypatch):
    monkeypatch.delenv("TIKBOX_JOCKEYBOX_TOKEN", raising=False)
    monkeypatch.delenv("TIKBOX_JOCKEYBOX_ENDPOINT_TTL", raising=False)
    monkeypatch.setattr(jc.config, "JOCKEYBOX_TOKEN", "")
    monkeypatch.setattr(jc, "_endpoint_value", None)
    monkeypatch.setattr(jc, "_endpoint_checked", False)
    monkeypatch.setattr(jc, "_endpoint_checked_at", 0.0)
    monkeypatch.setattr(jc, "_resolved_bases", {})
    monkeypatch.setattr(jc, "_last_logged_source", None)


def _write_endpoint(path, port=17897, token="filetok-abc"):
    path.write_text(
        json.dumps(
            {"port": port, "token": token, "pid": 4321, "startedUtc": "2026-12-10T00:00:00Z"}
        ),
        encoding="utf-8",
    )


def _pin_session(monkeypatch, session):
    async def _fake_get_session(self):
        return session

    monkeypatch.setattr(jc.JockeyBoxClient, "_get_session", _fake_get_session)


@pytest.mark.asyncio
async def test_endpoint_file_supplies_port_and_token(tmp_path, monkeypatch, caplog):
    endpoint = tmp_path / "api-endpoint.json"
    _write_endpoint(endpoint)
    monkeypatch.setenv("TIKBOX_JOCKEYBOX_ENDPOINT", str(endpoint))
    session = _Session()
    _pin_session(monkeypatch, session)

    client = jc.JockeyBoxClient()
    await client.recall("a", 2)

    assert session.calls == [("POST", "http://127.0.0.1:17897/cue/a/2/recall", "filetok-abc")]
    assert client.token == "filetok-abc"
    assert client._token_source == "endpoint file"
    # No probe was needed: the file names the port.
    assert not any(url.endswith("/cues") for _, url, _ in session.calls)
    assert "filetok-abc" not in caplog.text, "the token must never be logged"


@pytest.mark.asyncio
async def test_env_token_wins_over_endpoint_file(tmp_path, monkeypatch):
    endpoint = tmp_path / "api-endpoint.json"
    _write_endpoint(endpoint)
    monkeypatch.setenv("TIKBOX_JOCKEYBOX_ENDPOINT", str(endpoint))
    monkeypatch.setenv("TIKBOX_JOCKEYBOX_TOKEN", "envtok-xyz")
    session = _Session()
    _pin_session(monkeypatch, session)

    client = jc.JockeyBoxClient()
    await client.get_state()

    assert session.calls == [("GET", "http://127.0.0.1:17897/state", "envtok-xyz")]
    assert client._token_source == "env"


@pytest.mark.asyncio
async def test_missing_endpoint_file_keeps_the_port_scan(tmp_path, monkeypatch):
    monkeypatch.setenv("TIKBOX_JOCKEYBOX_ENDPOINT", str(tmp_path / "absent.json"))

    def responder(method, url, headers):
        if url.endswith("/cues"):
            return (200, "{}") if ":17892" in url else (404, "no")
        return (200, "{}")

    session = _Session(responder)
    _pin_session(monkeypatch, session)

    client = jc.JockeyBoxClient()
    state = await client.get_state()

    assert state == {}
    probed = [url for _, url, _ in session.calls if url.endswith("/cues")]
    assert probed == [
        "http://127.0.0.1:17890/cues",
        "http://127.0.0.1:17891/cues",
        "http://127.0.0.1:17892/cues",
    ]
    assert session.calls[-1][1] == "http://127.0.0.1:17892/state"


@pytest.mark.asyncio
async def test_401_rereads_endpoint_and_recovers_on_rotated_token(tmp_path, monkeypatch):
    endpoint = tmp_path / "api-endpoint.json"
    _write_endpoint(endpoint, token="old-token")
    monkeypatch.setenv("TIKBOX_JOCKEYBOX_ENDPOINT", str(endpoint))

    def responder(method, url, headers):
        return (200, "{}") if headers.get("X-JockeyBox-Token") == "new-token" else (401, "bad token")

    session = _Session(responder)
    _pin_session(monkeypatch, session)

    client = jc.JockeyBoxClient()
    assert client.token == "old-token"

    # JockeyBox rotates its token and rewrites the file between polls.
    _write_endpoint(endpoint, token="new-token")

    state = await client.get_state()

    assert state == {}
    assert [h for _, _, h in session.calls] == ["old-token", "new-token"]
    assert client.token == "new-token"
    assert client._token_source == "endpoint file"


@pytest.mark.asyncio
async def test_healthy_base_is_remembered_across_client_instances(tmp_path, monkeypatch):
    """Each song-ticker tick builds a client; none of them may re-probe."""
    endpoint = tmp_path / "api-endpoint.json"
    _write_endpoint(endpoint)
    monkeypatch.setenv("TIKBOX_JOCKEYBOX_ENDPOINT", str(endpoint))
    session = _Session()
    _pin_session(monkeypatch, session)

    for _ in range(3):  # three ticks
        client = jc.JockeyBoxClient()
        await client.get_state()
        await client.close()

    assert [(m, u) for m, u, _ in session.calls] == [
        ("GET", "http://127.0.0.1:17897/state"),
    ] * 3
    assert not any(url.endswith("/cues") for _, url, _ in session.calls)


@pytest.mark.asyncio
async def test_token_rotation_is_picked_up_after_the_ttl(tmp_path, monkeypatch):
    endpoint = tmp_path / "api-endpoint.json"
    _write_endpoint(endpoint, token="first-token")
    monkeypatch.setenv("TIKBOX_JOCKEYBOX_ENDPOINT", str(endpoint))
    monkeypatch.setenv("TIKBOX_JOCKEYBOX_ENDPOINT_TTL", "0")
    session = _Session()
    _pin_session(monkeypatch, session)

    client = jc.JockeyBoxClient()
    await client.get_state()
    _write_endpoint(endpoint, token="rotated-token")
    await client.get_state()

    assert [h for _, _, h in session.calls] == ["first-token", "rotated-token"]


@pytest.mark.asyncio
async def test_no_endpoint_and_no_token_still_sends_empty_header(tmp_path, monkeypatch):
    """Previous behaviour when neither source exists: probe, then send ''."""
    monkeypatch.setenv("TIKBOX_JOCKEYBOX_ENDPOINT", str(tmp_path / "absent.json"))
    session = _Session()
    _pin_session(monkeypatch, session)

    client = jc.JockeyBoxClient()
    await client.get_state()

    assert client._token_source == "none"
    assert [h for _, _, h in session.calls][-1] == ""
    assert any(url.endswith("/cues") for _, url, _ in session.calls)


@pytest.mark.asyncio
async def test_appdata_file_is_found_when_no_explicit_path(tmp_path, monkeypatch):
    """Native Windows run: no override, the file sits under %APPDATA%."""
    monkeypatch.delenv("TIKBOX_JOCKEYBOX_ENDPOINT", raising=False)
    appdata = tmp_path / "AppData" / "Roaming"
    (appdata / "JockeyBox").mkdir(parents=True)
    _write_endpoint(appdata / "JockeyBox" / "api-endpoint.json", port=17901, token="appdata-tok")
    monkeypatch.setenv("APPDATA", str(appdata))
    session = _Session()
    _pin_session(monkeypatch, session)

    client = jc.JockeyBoxClient()
    await client.get_state()

    assert session.calls[-1][1] == "http://127.0.0.1:17901/state"
    assert session.calls[-1][2] == "appdata-tok"
    assert jc.endpoint_paths()[0] == str(appdata / "JockeyBox" / "api-endpoint.json")


@pytest.mark.asyncio
async def test_endpoint_base_failure_falls_back_to_scan(tmp_path, monkeypatch):
    """A stale file port must not wedge the client once the app moves."""
    endpoint = tmp_path / "api-endpoint.json"
    _write_endpoint(endpoint, port=17899)
    monkeypatch.setenv("TIKBOX_JOCKEYBOX_ENDPOINT", str(endpoint))

    def responder(method, url, headers):
        if ":17899/" in url:
            raise aiohttp.ClientConnectionError("connection refused")
        if url.endswith("/cues"):
            return (200, "{}") if ":17891" in url else (404, "no")
        return (200, "{}")

    session = _Session(responder)
    _pin_session(monkeypatch, session)

    client = jc.JockeyBoxClient()
    await client.get_state()

    assert session.calls[-1][1] == "http://127.0.0.1:17891/state"
