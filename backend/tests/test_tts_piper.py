"""Tier 1 (local Piper) behaviour: provisioning, offline use and honest fallback.

These tests never touch the network: the fetch path is exercised against a
monkeypatched urlopen, and everything else runs with TIKBOX_TTS_OFFLINE=1 and a
temporary cache directory. The one test that needs real speech skips when the
provisioned model is absent from data/piper.
"""

import asyncio
import io
import struct
import wave

import pytest
from fastapi import Response

from backend.app import tts_engine
from backend.app.routers import tts as tts_router
from backend.app.tts_engine import (
    DEFAULT_VOICE,
    PIPER_MODELS,
    PIPER_VOICE_MAP,
    VOICES,
    PiperUnavailable,
    TTSEngine,
    download_verified,
    piper_voice_model_id,
    synthesize_with_piper,
)


def _wav_stats(data: bytes):
    with wave.open(io.BytesIO(data), "rb") as wf:
        frames, rate = wf.getnframes(), wf.getframerate()
        raw = wf.readframes(frames)
    samples = struct.unpack("<%dh" % (len(raw) // 2), raw)
    crossings = sum(1 for a, b in zip(samples, samples[1:]) if (a < 0) != (b < 0))
    return {
        "bytes": len(data),
        "duration": frames / rate,
        "rate": rate,
        "zcr": crossings / max(1, len(samples)),
    }


def test_every_public_voice_maps_to_a_piper_model_id():
    assert set(PIPER_VOICE_MAP) == set(VOICES)
    # piper_en is the default and must resolve to a pinned, provisionable model.
    assert piper_voice_model_id("piper_en") == "en_US-lessac-medium"
    assert piper_voice_model_id(DEFAULT_VOICE) in PIPER_MODELS
    assert piper_voice_model_id(None) in PIPER_MODELS
    # Unknown keys fall back to the default voice rather than passing through.
    assert piper_voice_model_id("not-a-voice") == piper_voice_model_id(DEFAULT_VOICE)


def test_download_refuses_a_hash_mismatch(tmp_path, monkeypatch):
    payload = b"piper artefact"
    monkeypatch.setattr(
        tts_engine.urllib.request, "urlopen",
        lambda url, timeout=None: io.BytesIO(payload),
    )
    dest = tmp_path / "model.onnx"
    with pytest.raises(PiperUnavailable, match="sha256 mismatch"):
        download_verified("https://example.invalid/model.onnx", dest, "0" * 64)
    assert not dest.exists()
    assert not dest.with_name("model.onnx.part").exists()

    good = __import__("hashlib").sha256(payload).hexdigest()
    download_verified("https://example.invalid/model.onnx", dest, good)
    assert dest.read_bytes() == payload
    assert dest.with_name("model.onnx.sha256").read_text().strip() == good

    # Second call is served from the cache sidecar, with no fetch at all.
    def explode(*args, **kwargs):
        raise AssertionError("cached artefact must not be re-fetched")

    monkeypatch.setattr(tts_engine.urllib.request, "urlopen", explode)
    download_verified("https://example.invalid/model.onnx", dest, good)


def test_offline_mode_never_downloads(tmp_path, monkeypatch):
    monkeypatch.setenv("TIKBOX_TTS_OFFLINE", "1")
    monkeypatch.setattr(tts_engine, "PIPER_CACHE_DIR", tmp_path / "piper")
    monkeypatch.setattr(
        tts_engine.urllib.request, "urlopen",
        lambda *a, **k: (_ for _ in ()).throw(AssertionError("network used")),
    )
    with pytest.raises(PiperUnavailable):
        synthesize_with_piper("hello", "piper_en", 1.0)


def test_engine_falls_back_to_the_tone_and_says_so(tmp_path, monkeypatch):
    monkeypatch.setenv("TIKBOX_TTS_OFFLINE", "1")
    monkeypatch.setattr(tts_engine, "PIPER_CACHE_DIR", tmp_path / "piper")
    engine = TTSEngine(db_path=str(tmp_path / "probe.db"))

    result = asyncio.run(engine.synthesize("hello there", voice="piper_en"))

    assert result["status"] == "success"
    assert result["tier"] == "synthetic_tone"
    assert engine.audio_tier(result["audio_id"]) == "synthetic_tone"
    audio = engine.audio_cache[result["audio_id"]]
    assert _wav_stats(audio)["bytes"] == len(tts_engine.generate_synthetic_pcm_wav("hello there"))


def test_route_surfaces_the_tier_in_a_header(tmp_path, monkeypatch):
    monkeypatch.setenv("TIKBOX_TTS_OFFLINE", "1")
    monkeypatch.setattr(tts_engine, "PIPER_CACHE_DIR", tmp_path / "piper")
    engine = TTSEngine(db_path=str(tmp_path / "probe.db"))
    monkeypatch.setattr(tts_router, "tts_engine_instance", engine)

    response = Response()
    payload = asyncio.run(tts_router.synthesize_text(
        tts_router.SynthesizeRequest(text="hello", voice="piper_en"), response
    ))

    assert payload["tier"] == "synthetic_tone"
    assert response.headers["X-TTS-Tier"] == "synthetic_tone"


def _provisioned_model_available() -> bool:
    spec = PIPER_MODELS.get(piper_voice_model_id(DEFAULT_VOICE))
    if not spec:
        return False
    model = tts_engine.PIPER_CACHE_DIR / "voices" / f"{piper_voice_model_id(DEFAULT_VOICE)}.onnx"
    return model.is_file() and (tts_engine.PIPER_CACHE_DIR / "piper" / "piper").is_file()


@pytest.mark.skipif(
    not _provisioned_model_available(),
    reason="piper model not provisioned under data/piper (first use fetches it)",
)
def test_real_speech_is_not_the_tone_and_scales_with_text(monkeypatch):
    monkeypatch.setenv("TIKBOX_TTS_OFFLINE", "1")
    short_text = "Hello everyone."
    long_text = (
        "Hello everyone, welcome back to the stream, today we are checking that local "
        "speech synthesis scales with the length of the text."
    )

    short = _wav_stats(synthesize_with_piper(short_text, "piper_en", 1.0))
    long = _wav_stats(synthesize_with_piper(long_text, "piper_en", 1.0))

    assert short["rate"] == 22050 and long["rate"] == 22050
    assert long["duration"] > short["duration"] * 2
    # Speech has a far higher zero-crossing rate than the 160 Hz tone.
    tone = _wav_stats(tts_engine.generate_synthetic_pcm_wav(long_text))
    assert long["zcr"] > tone["zcr"] * 2
    assert long["bytes"] != tone["bytes"]
