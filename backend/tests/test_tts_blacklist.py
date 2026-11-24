import pytest
import time
from backend.app.tts_engine import (
    normalize_text_for_moderation,
    BlacklistModerator,
    BlacklistRule,
    TTSEngine,
    ViewerTTSSettings
)

@pytest.fixture
def moderator(tmp_path):
    db_file = tmp_path / "test_tts.db"
    from backend.app.db import init_db
    init_db(str(db_file))
    return BlacklistModerator(db_path=str(db_file))

def test_leetspeak_and_space_folding_normalizer():
    # Test leetspeak conversions
    assert normalize_text_for_moderation("b1tch") == "bitch"
    assert normalize_text_for_moderation("fvck") == "fuck"
    assert normalize_text_for_moderation("h4te") == "hate"
    assert normalize_text_for_moderation("n00b") == "noob"

    # Test spaced out / obfuscated characters
    assert normalize_text_for_moderation("f u c k") == "fuck"
    assert normalize_text_for_moderation("b.i.t.c.h") == "bitch"
    assert normalize_text_for_moderation("s_p_a_m") == "spam"
    assert normalize_text_for_moderation("s * c * a * m") == "scam"

def test_exact_match_rule_skip(moderator):
    rule = BlacklistRule(
        pattern="badword",
        type="exact",
        action="skip",
        reason="Explicit profanity"
    )
    moderator.add_rule(rule)

    # Direct match
    res = moderator.evaluate("Hello badword world")
    assert res.passed is False
    assert res.action == "skip"
    assert res.filtered_text == ""

    # Leetspeak / space obfuscated match
    res_obfuscated = moderator.evaluate("Hello b a d w o r d world")
    assert res_obfuscated.passed is False
    assert res_obfuscated.action == "skip"

def test_wildcard_rule_bleep(moderator):
    rule = BlacklistRule(
        pattern="scam*site",
        type="wildcard",
        action="bleep",
        reason="No scam domains"
    )
    moderator.add_rule(rule)

    res = moderator.evaluate("Check out this scamsite right now")
    assert res.passed is True
    assert res.action == "bleep"
    assert "[BLEEP]" in res.filtered_text

    res2 = moderator.evaluate("Go to scammy_domain_site here")
    assert res2.passed is True
    assert "[BLEEP]" in res2.filtered_text

def test_regex_rule_mask(moderator):
    rule = BlacklistRule(
        pattern=r"\b\d{3}-\d{3}-\d{4}\b",
        type="regex",
        action="mask",
        reason="Phone numbers disallowed"
    )
    moderator.add_rule(rule)

    res = moderator.evaluate("Call me at 123-456-7890 please")
    assert res.passed is True
    assert res.action == "mask"
    assert "123-456-7890" not in res.filtered_text
    assert "************" in res.filtered_text

def test_vip_and_moderator_exemptions(moderator):
    rule = BlacklistRule(
        pattern="secretlink",
        type="exact",
        action="skip",
        exempt_roles=["vip", "moderator", "streamer"]
    )
    moderator.add_rule(rule)

    # Regular viewer is blocked
    res_normal = moderator.evaluate("Visit secretlink", user_roles=["viewer"])
    assert res_normal.passed is False

    # VIP viewer is exempt
    res_vip = moderator.evaluate("Visit secretlink", user_roles=["vip"])
    assert res_vip.passed is True
    assert res_vip.filtered_text == "Visit secretlink"

def test_gift_threshold_exemption(moderator):
    rule = BlacklistRule(
        pattern="custompromo",
        type="exact",
        action="skip",
        gift_threshold_exemption=500
    )
    moderator.add_rule(rule)

    # Under threshold
    res_under = moderator.evaluate("Buy at custompromo", diamonds_gifted=100)
    assert res_under.passed is False

    # Meets threshold
    res_over = moderator.evaluate("Buy at custompromo", diamonds_gifted=500)
    assert res_over.passed is True
    assert res_over.filtered_text == "Buy at custompromo"

@pytest.mark.asyncio
async def test_tts_engine_synthesize_with_viewer_settings(tmp_path):
    db_file = tmp_path / "test_tts_synth.db"
    from backend.app.db import init_db
    init_db(str(db_file))
    engine = TTSEngine(db_path=str(db_file))

    # Save custom viewer preference
    settings = ViewerTTSSettings(
        unique_id="viewer_bob",
        voice="piper_en",
        speed=1.2,
        pitch=1.1,
        enabled=True
    )
    engine.viewer_settings.save_settings(settings)

    res = await engine.synthesize("Hello streamer!", unique_id="viewer_bob")
    assert res["status"] == "success"
    assert res["audio_id"] is not None
    assert res["duration"] > 0
    assert res["audio_id"] in engine.audio_cache
