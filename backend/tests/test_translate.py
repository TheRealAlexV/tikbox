"""Tests for the TikBox translation backend.

The engine is never reached: ``FakeSession`` stands in for ``aiohttp`` and the
real ``translate._get_session`` is monkeypatched, so every assertion about call
counts is about *our* caching / single-flight / breaker behaviour.
"""

import asyncio
import json
import time

import aiohttp
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from backend.app import translate
from backend.app.routers import translate as translate_router


# --- Fake upstream ------------------------------------------------------------
class FakeResponse:
    def __init__(self, status, payload, delay=0.0):
        self.status = status
        self._payload = payload
        self._delay = delay

    async def json(self):
        if self._delay:
            await asyncio.sleep(self._delay)
        return self._payload

    async def text(self):
        if isinstance(self._payload, str):
            return self._payload
        return json.dumps(self._payload)

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc_info):
        return False


class FakeSession:
    """Minimal aiohttp session double.

    ``translate_handler(q, source, target) -> str`` and
    ``detect_handler(q) -> list[dict]`` let a test shape the upstream answer;
    ``down`` raises a connection error the way a dead engine would.
    """

    def __init__(self, translate_handler=None, detect_handler=None, down=False, delay=0.0):
        self.translate_handler = translate_handler or (
            lambda q, source, target: f"{target}:{q}"
        )
        self.detect_handler = detect_handler or (
            lambda q: [{"confidence": 95.0, "language": "en"}]
        )
        self.down = down
        self.delay = delay
        self.calls = []
        self.translate_calls = 0
        self.detect_calls = 0

    def _raise_if_down(self, url):
        if self.down:
            raise aiohttp.ClientConnectionError(f"connection refused: {url}")

    def post(self, url, json=None, timeout=None):
        self.calls.append((url, json))
        if url.endswith("/detect"):
            self.detect_calls += 1
            self._raise_if_down(url)
            return FakeResponse(200, self.detect_handler(json["q"]), delay=self.delay)
        if url.endswith("/translate"):
            self.translate_calls += 1
            self._raise_if_down(url)
            payload = self.translate_handler(json["q"], json["source"], json["target"])
            body = {"translatedText": payload} if isinstance(payload, str) else payload
            return FakeResponse(200, body, delay=self.delay)
        raise AssertionError(f"unexpected upstream URL {url}")

    def get(self, url, timeout=None):
        self.calls.append((url, None))
        self._raise_if_down(url)
        return FakeResponse(200, [{"code": "en", "name": "English"}])

    async def close(self):
        pass


@pytest.fixture(autouse=True)
def _clean_state():
    translate.reset_state()
    translate_router.reset_limiter()
    translate_router._limiter.clock = time.monotonic
    yield
    translate.reset_state()
    translate_router.reset_limiter()


@pytest.fixture
def fake_session(monkeypatch):
    session = FakeSession()

    async def _fake_get_session():
        return session

    monkeypatch.setattr(translate, "_get_session", _fake_get_session)
    return session


@pytest.fixture
def api_client():
    app = FastAPI()
    app.include_router(translate_router.router)
    return TestClient(app)


# --- Batch behaviour ----------------------------------------------------------
def test_batch_of_20_preserves_order(api_client, fake_session):
    texts = [f"message {i}" for i in range(20)]
    response = api_client.post(
        "/api/translate", json={"texts": texts, "target": "es", "source": "en"}
    )
    assert response.status_code == 200, response.text
    body = response.json()
    assert [item["original"] for item in body["results"]] == texts
    assert [item["translated"] for item in body["results"]] == [f"es:{t}" for t in texts]
    assert body["engine"] == "libretranslate"
    assert body["degraded"] is False


def test_per_item_failure_is_isolated(api_client, fake_session):
    def handler(q, source, target):
        if "boom" in q:
            raise aiohttp.ClientConnectionError("upstream died")
        return f"ok:{q}"

    fake_session.translate_handler = handler
    response = api_client.post(
        "/api/translate",
        json={"texts": ["first", "boom", "third"], "target": "es", "source": "en"},
    )
    assert response.status_code == 200, response.text
    results = response.json()["results"]
    assert [item["original"] for item in results] == ["first", "boom", "third"]
    assert results[0]["translated"] == "ok:first"
    assert results[1]["translated"] is None
    assert results[1]["error"] == "upstream_error"
    assert results[2]["translated"] == "ok:third"


def test_401_character_item_is_rejected_with_a_clear_error(api_client, fake_session):
    response = api_client.post(
        "/api/translate", json={"texts": ["x" * 401], "target": "es", "source": "en"}
    )
    assert response.status_code == 400, response.text
    detail = response.json()["detail"]
    assert detail["error"] == "text_too_long"
    assert detail["index"] == 0
    assert detail["length"] == 401
    assert detail["max"] == 400
    assert fake_session.translate_calls == 0


@pytest.mark.asyncio
async def test_400_character_cap_is_enforced_in_the_client():
    with pytest.raises(translate.TextTooLong):
        await translate.translate("x" * 401, source="en", target="es")


def test_batch_total_cap(api_client, fake_session):
    # 11 x 400 = 4400 > 4000, and each item is individually legal.
    response = api_client.post(
        "/api/translate",
        json={"texts": ["x" * 400] * 11, "target": "es", "source": "en"},
    )
    assert response.status_code == 400, response.text
    assert response.json()["detail"]["error"] == "batch_too_long"


# --- Detection ----------------------------------------------------------------
@pytest.mark.asyncio
async def test_detect_low_confidence_is_unknown():
    session = FakeSession(detect_handler=lambda q: [{"confidence": 25.0, "language": "es"}])
    assert await translate.detect("hmm", session=session) == "unknown"


@pytest.mark.asyncio
async def test_detect_normalises_percent_confidence():
    session = FakeSession(detect_handler=lambda q: [{"confidence": 90.0, "language": "zh-Hans"}])
    assert await translate.detect("你好", session=session) == "zh"


@pytest.mark.asyncio
async def test_detect_failure_is_unknown_not_a_guess():
    session = FakeSession(down=True)
    assert await translate.detect("hello", session=session) == "unknown"


@pytest.mark.asyncio
async def test_auto_falls_back_to_engine_detection_when_detect_is_unsure():
    session = FakeSession(
        detect_handler=lambda q: [{"confidence": 20.0, "language": "es"}],
        translate_handler=lambda q, source, target: "Hello friend",
    )
    item = await translate.translate(
        "hola amigo", source="auto", target="en", session=session
    )
    assert session.detect_calls == 1
    assert session.translate_calls == 1
    assert session.calls[-1][1]["source"] == "auto"  # engine does its own detect
    assert item["translated"] == "Hello friend"
    assert item["source"] == "auto"
    assert item["quality"] == "good"
    assert "error" not in item


def test_failed_fallback_item_reports_null_not_good(api_client, fake_session):
    fake_session.detect_handler = lambda q: [{"confidence": 10.0, "language": "es"}]
    fake_session.translate_handler = lambda q, source, target: {}
    response = api_client.post(
        "/api/translate", json={"texts": ["hola amigo"], "target": "en"}
    )
    assert response.status_code == 200, response.text
    item = response.json()["results"][0]
    assert item["translated"] is None
    assert item["quality"] is None
    assert item["error"] == "upstream_error"


# --- Cache and single-flight --------------------------------------------------
@pytest.mark.asyncio
async def test_cache_hit_does_not_call_upstream():
    session = FakeSession()
    first = await translate.translate("hola", source="es", target="en", session=session)
    second = await translate.translate("hola", source="es", target="en", session=session)
    assert session.translate_calls == 1
    assert first["cached"] is False
    assert second["cached"] is True
    assert second["translated"] == first["translated"]


@pytest.mark.asyncio
async def test_detection_drift_does_not_split_the_in_process_key():
    session = FakeSession()
    first = await translate.translate(
        "hello there", source="auto", target="es", session=session
    )
    # Same text, different detection: must be the same LRU entry, and the hit
    # must not spend another /detect round trip either.
    session.detect_handler = lambda q: [{"confidence": 95.0, "language": "fr"}]
    second = await translate.translate(
        "hello there", source="auto", target="es", session=session
    )
    assert first["cached"] is False
    assert second["cached"] is True
    assert session.translate_calls == 1
    assert session.detect_calls == 1


@pytest.mark.asyncio
async def test_explicit_source_is_part_of_the_in_process_key():
    session = FakeSession(
        translate_handler=lambda q, source, target: f"{target}:{source}:{q}"
    )
    auto = await translate.translate("hola", source="auto", target="en", session=session)
    explicit = await translate.translate(
        "hola", source="es", target="en", session=session
    )
    again = await translate.translate("hola", source="auto", target="en", session=session)
    assert explicit["cached"] is False, "declared source is a different question"
    assert explicit["translated"] != auto["translated"]
    assert again["cached"] is True
    assert again["translated"] == auto["translated"]
    assert session.translate_calls == 2


@pytest.mark.asyncio
async def test_single_flight_collapses_ten_identical_requests():
    session = FakeSession(delay=0.05)
    results = await asyncio.gather(
        *[
            translate.translate("same line", source="en", target="es", session=session)
            for _ in range(10)
        ]
    )
    assert session.translate_calls == 1
    assert len({item["translated"] for item in results}) == 1


# --- Emoji preservation -------------------------------------------------------
def test_emoji_survive_a_stub_that_drops_them(api_client, fake_session):
    fake_session.translate_handler = lambda q, source, target: "Bonjour tout le monde"
    text = "Hello world 😀🎉❤️"
    response = api_client.post(
        "/api/translate", json={"texts": [text], "target": "fr", "source": "en"}
    )
    assert response.status_code == 200, response.text
    item = response.json()["results"][0]
    assert item["original"] == text
    for emoji in ("😀", "🎉", "❤️"):
        assert emoji in item["translated"]
    assert fake_session.translate_calls == 1


def test_emoji_only_message_is_not_sent_upstream(api_client, fake_session):
    response = api_client.post(
        "/api/translate", json={"texts": ["😀🎉"], "target": "en"}
    )
    assert response.status_code == 200, response.text
    item = response.json()["results"][0]
    assert item["translated"] == "😀🎉"
    assert item["source"] == "unknown"
    assert item["passthrough"] is True
    assert item["cached"] is True
    assert fake_session.translate_calls == 0
    assert fake_session.detect_calls == 0


# --- Passthrough: short chat never reaches the engine --------------------------
@pytest.mark.parametrize(
    "text",
    ["gg", "谢谢", "123", "🔥🔥😂", "@user", "https://tik" "tok.com/x", "?!", "..."],
)
def test_passthrough_forms_never_call_upstream(api_client, fake_session, text):
    response = api_client.post(
        "/api/translate", json={"texts": [text], "target": "en"}
    )
    assert response.status_code == 200, response.text
    item = response.json()["results"][0]
    assert item["translated"] == text
    assert item["original"] == text
    assert item["passthrough"] is True
    assert item["quality"] == "good"
    assert item["cached"] is True
    assert fake_session.translate_calls == 0
    assert fake_session.detect_calls == 0


def test_passthrough_does_not_swallow_real_messages():
    assert translate.is_passthrough("gg") is True
    assert translate.is_passthrough("谢谢") is True
    assert translate.is_passthrough("@user") is True
    assert translate.is_passthrough("https://tik" "tok.com/x") is True
    assert translate.is_passthrough("hola") is False
    assert translate.is_passthrough("hola amigos") is False
    assert translate.is_passthrough("你好世界") is False


def test_batch_mixes_passthrough_and_real_messages_in_order(api_client, fake_session):
    texts = ["gg", "hola amigos", "🔥🔥😂", "你好世界", "@user"]
    response = api_client.post("/api/translate", json={"texts": texts, "target": "en"})
    assert response.status_code == 200, response.text
    results = response.json()["results"]
    assert [item["original"] for item in results] == texts
    assert [bool(item.get("passthrough")) for item in results] == [
        True, False, True, False, True
    ]
    assert [item["translated"] for item in results] == [
        "gg", "en:hola amigos", "🔥🔥😂", "en:你好世界", "@user"
    ]
    assert fake_session.translate_calls == 2


# --- Quality tiers ------------------------------------------------------------
@pytest.mark.parametrize(
    "target,expected",
    [("es", "good"), ("ja", "degraded"), ("ar", "degraded")],
)
def test_quality_flag_and_note(api_client, fake_session, target, expected):
    response = api_client.post(
        "/api/translate", json={"texts": ["hello"], "target": target, "source": "en"}
    )
    assert response.status_code == 200, response.text
    body = response.json()
    item = body["results"][0]
    assert item["quality"] == expected
    if expected == "degraded":
        assert item["note"] == translate.DEGRADED_NOTE
        assert body["degraded"] is True
    else:
        assert "note" not in item
        assert body["degraded"] is False


@pytest.mark.parametrize("source", ["ja", "ar"])
def test_degraded_source_is_flagged_even_when_the_target_is_good(
    api_client, fake_session, source
):
    # ja -> en invents text and ar -> en drops sentences; "good" would be a lie.
    response = api_client.post(
        "/api/translate", json={"texts": ["some message"], "target": "en", "source": source}
    )
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["results"][0]["quality"] == "degraded"
    assert body["results"][0]["note"] == translate.DEGRADED_NOTE
    assert body["degraded"] is True


@pytest.mark.asyncio
async def test_degraded_source_is_flagged_after_auto_detection():
    session = FakeSession(
        detect_handler=lambda q: [{"confidence": 95.0, "language": "ja"}]
    )
    item = await translate.translate("こんにちは", source="auto", target="en", session=session)
    assert item["source"] == "ja"
    assert item["quality"] == "degraded"
    assert item["note"] == translate.DEGRADED_NOTE


# --- Circuit breaker ----------------------------------------------------------
@pytest.mark.asyncio
async def test_breaker_opens_after_five_failures_and_closes_after_the_window():
    session = FakeSession(down=True)
    started = translate._breaker.clock()

    for _ in range(5):
        with pytest.raises(translate.UpstreamError):
            await translate.translate("hello", source="en", target="es", session=session)

    assert translate._breaker.is_open is True
    calls_when_open = session.translate_calls
    with pytest.raises(translate.EngineUnavailable):
        await translate.translate("hello", source="en", target="es", session=session)
    assert session.translate_calls == calls_when_open  # short-circuited, no upstream

    # Advance the injected clock past the 60 s window; the next call probes.
    translate._breaker.clock = lambda: started + translate.BREAKER_COOLDOWN_S + 1.0
    session.down = False
    recovered = await translate.translate(
        "hello", source="en", target="es", session=session
    )
    assert recovered["translated"] == "es:hello"
    assert translate._breaker.is_open is False


# --- Rate limit ---------------------------------------------------------------
def test_rate_limit_returns_429_with_retry_after(api_client, fake_session):
    translate_router._limiter.clock = lambda: 1000.0
    payload = {"texts": [""], "target": "en"}

    for _ in range(translate_router.RATE_LIMIT):
        assert api_client.post("/api/translate", json=payload).status_code == 200

    limited = api_client.post("/api/translate", json=payload)
    assert limited.status_code == 429
    assert limited.headers["Retry-After"] == "60"
    assert limited.json()["detail"]["error"] == "rate_limited"


def test_languages_endpoint_lists_ui_and_engine_vocabulary(api_client):
    response = api_client.get("/api/translate/languages")
    assert response.status_code == 200, response.text
    body = response.json()
    assert len(body["ui"]) == 10
    assert {item["code"] for item in body["ui"]} == {
        "en", "es", "pt", "fr", "de", "it", "ru", "hi", "id", "zh"
    }
    assert len(body["engine_languages"]) == 16
    assert body["degraded"] == ["ar", "ja"]
    zh = next(item for item in body["ui"] if item["code"] == "zh")
    assert zh["native"] == "中文"
