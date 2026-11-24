"""
Security tests for the TTS trust boundary.

Each test pins a defect that let untrusted request data reach the voice engine:
moderation that reported success while speaking the slur, caller-supplied
privileges, unicode-evaded blacklists, unbounded input/cache and a free-form
voice string interpolated into SSML.
"""

import sqlite3

import pytest
from fastapi import HTTPException

import backend.app.routers.tts as tts_router
from backend.app.db import init_db
from backend.app.tts_engine import (
    BlacklistModerator,
    BlacklistRule,
    InvalidVoiceError,
    MAX_AUDIO_CACHE_ENTRIES,
    MAX_SYNTHESIS_CHARS,
    TTSEngine,
    clamp_speech_rate,
    normalize_text_for_moderation,
    resolve_viewer_privileges,
    truncate_for_synthesis,
)
from backend.app.routers.tts import (
    EnqueueTTSRequest,
    SynthesizeRequest,
    synthesize_text,
)


@pytest.fixture
def db_file(tmp_path):
    path = tmp_path / "tts_security.db"
    init_db(str(path))
    return str(path)


@pytest.fixture
def moderator(db_file):
    return BlacklistModerator(db_path=db_file)


@pytest.fixture
def engine(db_file):
    return TTSEngine(db_path=db_file)


# -----------------------------------------------------------------
# 1. Obfuscated slurs must never be spoken while moderation says "pass"
# -----------------------------------------------------------------

# (blacklist pattern, obfuscated variant that used to slip through)
OBFUSCATED_SLURS = [
    ("fuck", "f u c k"),
    ("fuck", "f.u.c.k"),
    ("fuck", "f\u200Buck"),      # zero-width space
    ("fuck", "\uff46\uff55\uff43\uff4b"),  # fullwidth f u c k
    ("fuck", "\u202efuck\u202c"),  # RTL override
    ("bitch", "b1tch"),          # leetspeak
]


def test_obfuscated_slurs_are_never_spoken(moderator):
    for pattern, _variant in OBFUSCATED_SLURS:
        moderator.add_rule(BlacklistRule(pattern=pattern, type="exact", action="bleep"))

    for pattern, variant in OBFUSCATED_SLURS:
        res = moderator.evaluate(variant)

        # A rule matched, so "no action" is itself a moderation failure.
        assert res.action in ("bleep", "mask", "skip"), (
            f"{variant!r} evaded moderation entirely (action={res.action!r})"
        )

        if res.passed:
            # Invariant: a pass must never return the original text for bleep/mask.
            assert res.filtered_text != variant, (
                f"{variant!r} reported passed=True but returned the original text"
            )
            assert pattern not in normalize_text_for_moderation(res.filtered_text), (
                f"{variant!r} still contains {pattern!r} after redaction: "
                f"{res.filtered_text!r}"
            )
        else:
            # Fail-closed drop is acceptable, but must not leave speakable text.
            assert res.action == "skip"
            assert res.filtered_text == ""


def test_cyrillic_homoglyph_is_caught(moderator):
    moderator.add_rule(BlacklistRule(pattern="fuck", type="exact", action="bleep"))

    res = moderator.evaluate("fu\u0441k")  # Cyrillic 's' lookalike

    assert res.passed is True
    assert res.action == "bleep"
    assert "fuck" not in normalize_text_for_moderation(res.filtered_text)


def test_redaction_invariant_holds_for_folded_match(moderator):
    """A match found only in the folded form must still be redacted."""
    moderator.add_rule(BlacklistRule(pattern="fuck", type="exact", action="mask"))

    res = moderator.evaluate("say f u c k now")

    assert res.passed is True
    assert res.action == "mask"
    assert res.filtered_text != "say f u c k now"
    assert "fuck" not in normalize_text_for_moderation(res.filtered_text)


# -----------------------------------------------------------------
# 2. Privileges are server-side only
# -----------------------------------------------------------------

def test_request_models_have_no_privilege_fields():
    synth_fields = set(SynthesizeRequest.model_fields)
    enqueue_fields = set(EnqueueTTSRequest.model_fields)

    assert "user_roles" not in synth_fields
    assert "diamonds_gifted" not in synth_fields
    assert "user_roles" not in enqueue_fields
    assert "diamonds_gifted" not in enqueue_fields

    # A body that tries to send them is ignored, not honoured.
    req = SynthesizeRequest(text="hi", user_roles=["admin"], diamonds_gifted=10 ** 6)
    assert not hasattr(req, "user_roles")
    assert not hasattr(req, "diamonds_gifted")


def test_unknown_viewer_gets_zero_privileges(db_file):
    assert resolve_viewer_privileges(None, db_file) == ([], 0)
    assert resolve_viewer_privileges("nobody", db_file) == ([], 0)


@pytest.mark.asyncio
async def test_unknown_viewer_cannot_bypass_exempt_rule(engine):
    engine.moderator.add_rule(BlacklistRule(
        pattern="promo",
        type="exact",
        action="skip",
        exempt_roles=["admin"],
        gift_threshold_exemption=500,
    ))

    res = await engine.synthesize("visit promo now", unique_id="nobody")

    assert res["status"] == "skipped"


@pytest.mark.asyncio
async def test_diamond_exemption_comes_from_stored_record(db_file, engine):
    with sqlite3.connect(db_file) as conn:
        conn.execute(
            "INSERT INTO user_points "
            "(user_id, username, display_name, points, total_diamonds_gifted, last_seen) "
            "VALUES (?, ?, ?, ?, ?, ?)",
            ("whale", "whale", "Whale", 0, 600, 0.0),
        )

    engine.moderator.add_rule(BlacklistRule(
        pattern="promo",
        type="exact",
        action="skip",
        gift_threshold_exemption=500,
    ))

    roles, diamonds = resolve_viewer_privileges("whale", db_file)
    assert roles == []
    assert diamonds == 600

    res = await engine.synthesize("visit promo now", unique_id="whale")
    assert res["status"] == "success"


# -----------------------------------------------------------------
# 3. Resource exhaustion: input cap, cache bound
# -----------------------------------------------------------------

@pytest.mark.asyncio
async def test_long_input_is_capped_before_synthesis(engine):
    for size in (301, 5000):
        res = await engine.synthesize("a" * size)

        assert res["status"] == "success"
        assert res["truncated"] is True
        assert len(res["moderation"]["original_text"]) <= MAX_SYNTHESIS_CHARS
        assert len(res["text"]) <= MAX_SYNTHESIS_CHARS


def test_truncation_prefers_word_boundary():
    text = "word " * 100
    cut, truncated = truncate_for_synthesis(text)

    assert truncated is True
    assert len(cut) <= MAX_SYNTHESIS_CHARS
    assert cut == cut.rstrip()  # no dangling space after the word-boundary cut


def test_audio_cache_is_bounded(engine):
    for i in range(300):
        engine._cache_audio(f"audio-{i}", b"x")

    assert len(engine.audio_cache) <= MAX_AUDIO_CACHE_ENTRIES
    assert "audio-0" not in engine.audio_cache
    assert "audio-299" in engine.audio_cache


# -----------------------------------------------------------------
# 4. Voice / speed / pitch validation
# -----------------------------------------------------------------

def test_voice_allow_list_rejects_ssml_breakout(engine):
    with pytest.raises(InvalidVoiceError):
        # A crafted voice could escape the <voice name="..."> attribute.
        import asyncio
        asyncio.run(engine.synthesize('hi', voice='en-US-GuyNeural" /><prosody rate="+0%'))


@pytest.mark.asyncio
async def test_invalid_voice_returns_400(monkeypatch, engine):
    monkeypatch.setattr(tts_router, "tts_engine_instance", engine)

    with pytest.raises(HTTPException) as exc_info:
        await synthesize_text(SynthesizeRequest(text="hello", voice="not-a-voice"))

    assert exc_info.value.status_code == 400
    assert "piper_en" in exc_info.value.detail["allowed_voices"]


def test_speed_and_pitch_are_clamped():
    assert clamp_speech_rate(99) == 2.0
    assert clamp_speech_rate(-5) == 0.5
    assert clamp_speech_rate(0.01) == 0.5
    assert clamp_speech_rate(1.5) == 1.5
    assert clamp_speech_rate(None) == 1.0


@pytest.mark.asyncio
async def test_extreme_rates_are_clamped_end_to_end(engine):
    res = await engine.synthesize("hello there", speed=99, pitch=0.01)

    assert res["status"] == "success"
    assert res["speed"] == 2.0
    assert res["pitch"] == 0.5
