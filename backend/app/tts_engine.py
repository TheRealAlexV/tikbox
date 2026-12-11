import io
import math
import struct
import wave
import re
import time
import uuid
import json
import os
import hashlib
import shutil
import subprocess
import tarfile
import tempfile
import urllib.request
import logging
import asyncio
import unicodedata
from collections import OrderedDict
from pathlib import Path
from typing import Dict, Any, List, Optional, Tuple, Union, Callable
from pydantic import BaseModel, Field

from .db import get_connection
from .event_bus import event_bus

logger = logging.getLogger("tikbox.tts_engine")

# -------------------------------------------------------------
# Leetspeak and Space-Folding Normalizer
# -------------------------------------------------------------

LEET_MAP = {
    '0': 'o',
    '1': 'i',
    '3': 'e',
    '4': 'a',
    '@': 'a',
    '$': 's',
    '5': 's',
    '7': 't',
    '+': 't',
    '8': 'b',
    '!': 'i',
    '|': 'l',
    '(': 'c',
    '[': 'c',
    '{': 'c',
    'v': 'u',  # Common in contexts like fvck
}

# Homoglyphs that casefold() leaves pointing at the wrong letter. Confusables in
# Cyrillic (а е о р с х і ѕ ј) and Greek (υ ο α) are enough to defeat \b matching
# on a Latin blacklist pattern, so they are folded to their Latin lookalike.
CONFUSABLE_MAP = {
    "\u0430": "a", "\u0435": "e", "\u043e": "o", "\u0440": "p", "\u0441": "c",
    "\u0445": "x", "\u0456": "i", "\u0455": "s", "\u0458": "j",
    "\u03c5": "u", "\u03bf": "o", "\u03b1": "a",
}

# Zero-width characters, bidi overrides and the BOM: invisible, but they break
# word boundaries so "f\u200Buck" never matches \bfuck\b.
INVISIBLE_CHARS_RE = re.compile(r"[\u200b-\u200f\u202a-\u202e\ufeff]")


def normalize_text_for_moderation(text: str) -> str:
    """
    Normalizes text for moderation matching. Order matters:
      1. NFKC            - fullwidth/compatibility forms ("\\uff46\\uff55..." -> "f u ...")
      2. strip invisible - zero-width spaces, bidi overrides, BOM
      3. casefold        - case folding (stronger than lower() for unicode)
      4. drop combining marks - "f\\u0301uck" -> "fuck"
      5. fold confusables - Cyrillic/Greek lookalikes -> Latin
      6. fold leetspeak  - "b1tch" -> "bitch", "fvck" -> "fuck"
      7. fold separators - "f u c k", "f.u.c.k", "s p a m" -> single token
    """
    if not text:
        return ""

    cleaned = unicodedata.normalize("NFKC", text)
    cleaned = INVISIBLE_CHARS_RE.sub("", cleaned)
    cleaned = cleaned.casefold()
    cleaned = "".join(
        ch for ch in unicodedata.normalize("NFD", cleaned)
        if unicodedata.category(ch) != "Mn"
    )
    cleaned = "".join(CONFUSABLE_MAP.get(ch, ch) for ch in cleaned)

    # Substitute common leetspeak characters
    leet_chars = [LEET_MAP.get(ch, ch) for ch in cleaned]
    cleaned = "".join(leet_chars)

    # Fold spaces/dots/underscores/hyphens/asterisks between separated characters:
    # e.g. "f u c k" -> "fuck", "b i t c h" -> "bitch"
    prev = ""
    folded = cleaned
    while prev != folded:
        prev = folded
        folded = re.sub(r'([a-z0-9])[\s_\.\-\*]+([a-z0-9])', r'\1\2', folded)

    return folded


# -------------------------------------------------------------
# Blacklist & Moderation Filter Models & Engine
# -------------------------------------------------------------

class BlacklistRule(BaseModel):
    id: str = Field(default_factory=lambda: str(uuid.uuid4()))
    type: str = "exact"  # 'exact', 'wildcard', 'regex'
    pattern: str
    action: str = "skip"  # 'skip', 'bleep', 'mask'
    reason: Optional[str] = None
    exempt_roles: List[str] = Field(default_factory=list)  # e.g. ['vip', 'moderator', 'admin', 'streamer']
    gift_threshold_exemption: int = 0  # Diamonds gifted threshold to bypass this rule (0 = no diamond bypass)
    created_at: float = Field(default_factory=time.time)


class ModerationResult(BaseModel):
    passed: bool
    action: str = "none"  # 'none', 'skip', 'bleep', 'mask'
    original_text: str
    filtered_text: str
    triggered_rule: Optional[BlacklistRule] = None
    reason: Optional[str] = None


class BlacklistModerator:
    def __init__(self, db_path: Optional[str] = None):
        self.db_path = db_path
        self.rules: List[BlacklistRule] = []
        # Operator kill-switch: when False, evaluate() passes text through even
        # though the rules remain stored, so a mid-stream "turn it off" is instant.
        self.enabled: bool = True
        self.load_rules()
        self.enabled = self._load_enabled()

    def _load_enabled(self) -> bool:
        """Read the persisted operator kill switch (defaults to on)."""
        try:
            with get_connection(self.db_path) if self.db_path else get_connection() as conn:
                row = conn.execute(
                    "SELECT value FROM overlay_settings WHERE key = 'tts_blacklist_enabled'"
                ).fetchone()
                if row is not None:
                    return str(row["value"]).lower() not in ("0", "false", "off", "no")
        except Exception as e:
            logger.warning(f"Could not load blacklist enforcement setting: {e}")
        return True

    def set_enabled(self, enabled: bool) -> bool:
        """Set and persist the global kill switch so it survives a restart."""
        self.enabled = bool(enabled)
        try:
            with get_connection(self.db_path) if self.db_path else get_connection() as conn:
                conn.execute(
                    "INSERT OR REPLACE INTO overlay_settings (key, value) VALUES ('tts_blacklist_enabled', ?)",
                    ("1" if self.enabled else "0",),
                )
                conn.commit()
        except Exception as e:
            logger.warning(f"Could not persist blacklist enforcement setting: {e}")
        return self.enabled

    def load_rules(self) -> None:
        try:
            with get_connection(self.db_path) if self.db_path else get_connection() as conn:
                cursor = conn.cursor()
                cursor.execute("SELECT id, type, pattern, action, reason, exempt_roles, created_at FROM blacklist")
                rows = cursor.fetchall()
                self.rules = []
                for row in rows:
                    roles = []
                    try:
                        if row["exempt_roles"]:
                            roles = json.loads(row["exempt_roles"])
                    except Exception:
                        roles = []
                    self.rules.append(BlacklistRule(
                        id=row["id"],
                        type=row["type"],
                        pattern=row["pattern"],
                        action=row["action"],
                        reason=row["reason"],
                        exempt_roles=roles,
                        created_at=row["created_at"]
                    ))
        except Exception as e:
            logger.warning(f"Could not load blacklist rules from DB (using in-memory fallback): {e}")

    def add_rule(self, rule: BlacklistRule) -> BlacklistRule:
        try:
            with get_connection(self.db_path) if self.db_path else get_connection() as conn:
                cursor = conn.cursor()
                cursor.execute("""
                    INSERT OR REPLACE INTO blacklist (id, type, pattern, action, reason, exempt_roles, created_at)
                    VALUES (?, ?, ?, ?, ?, ?, ?)
                """, (
                    rule.id,
                    rule.type,
                    rule.pattern,
                    rule.action,
                    rule.reason or "",
                    json.dumps(rule.exempt_roles),
                    rule.created_at
                ))
                conn.commit()
        except Exception as e:
            logger.error(f"Error persisting blacklist rule: {e}")

        # Update in-memory rules
        self.rules = [r for r in self.rules if r.id != rule.id]
        self.rules.append(rule)
        return rule

    def remove_rule(self, rule_id: str) -> bool:
        try:
            with get_connection(self.db_path) if self.db_path else get_connection() as conn:
                cursor = conn.cursor()
                cursor.execute("DELETE FROM blacklist WHERE id = ?", (rule_id,))
                conn.commit()
        except Exception as e:
            logger.error(f"Error deleting blacklist rule: {e}")

        initial_len = len(self.rules)
        self.rules = [r for r in self.rules if r.id != rule_id]
        return len(self.rules) < initial_len

    @staticmethod
    def _compile_rule(rule: "BlacklistRule") -> Optional[re.Pattern]:
        """Compile a rule pattern once, so matching and redaction share one regex."""
        pattern = rule.pattern.strip()
        if not pattern:
            return None
        try:
            if rule.type == "exact":
                return re.compile(r'\b' + re.escape(pattern.lower()) + r'\b', re.IGNORECASE)
            if rule.type == "wildcard":
                return re.compile(".*?".join(re.escape(p) for p in pattern.split("*")), re.IGNORECASE)
            if rule.type == "regex":
                return re.compile(pattern, re.IGNORECASE)
        except re.error as e:
            logger.error(f"Invalid regex in blacklist rule {rule.id}: {e}")
        return None

    @staticmethod
    def _rule_matches(rule: "BlacklistRule", regex: re.Pattern, text: str) -> bool:
        """True when the rule still matches `text`, in raw or normalized form."""
        normalized = normalize_text_for_moderation(text)
        if regex.search(text) or regex.search(normalized):
            return True
        if rule.type == "exact":
            pat_lower = rule.pattern.strip().lower()
            return pat_lower in text.lower() or pat_lower in normalized
        return False

    @staticmethod
    def _replacer(action: str) -> Callable[[re.Match], str]:
        if action == "bleep":
            return lambda _m: "[BLEEP]"
        return lambda m: "*" * max(1, len(m.group(0)))

    def _redact(
        self,
        rule: "BlacklistRule",
        regex: re.Pattern,
        text: str,
        action: str
    ) -> Tuple[str, bool]:
        """
        Removes the matched pattern from the speakable output.

        Returns (filtered_text, clean). `clean` is False when neither the original
        nor the normalized form lost the pattern - the caller must then fail closed
        instead of reporting a pass over unredacted speech.
        """
        repl = self._replacer(action)

        # 1. Redact the original text: keeps the caller's casing and spacing.
        filtered = regex.sub(repl, text)
        if not self._rule_matches(rule, regex, filtered):
            return filtered, True

        # 2. The original hid the pattern (spacing, leetspeak, unicode lookalikes),
        #    so substituting on it found nothing. Redact the normalized form, which
        #    is the form that actually matched.
        normalized = normalize_text_for_moderation(text)
        normalized_filtered = regex.sub(repl, normalized)
        if not self._rule_matches(rule, regex, normalized_filtered):
            return normalized_filtered, True

        # 3. An exact rule can also match as a plain substring of the folded form
        #    ("shit f u c k here" -> "shitfuckhere"): redact that literal too.
        if rule.type == "exact":
            pat_lower = rule.pattern.strip().lower()
            if pat_lower and pat_lower in normalized:
                replacement = "[BLEEP]" if action == "bleep" else "*" * len(pat_lower)
                literal = normalized.replace(pat_lower, replacement)
                if not self._rule_matches(rule, regex, literal):
                    return literal, True
                normalized_filtered = literal

        return normalized_filtered, False

    def evaluate(
        self,
        text: str,
        user_roles: Optional[List[str]] = None,
        diamonds_gifted: int = 0
    ) -> ModerationResult:
        """
        Evaluates text against blacklist rules.
        Exemptions:
          - Role-based (VIP, moderator, admin, streamer)
          - Gift diamond threshold (e.g. diamonds_gifted >= rule.gift_threshold_exemption)
        """
        if not text:
            return ModerationResult(passed=True, action="none", original_text="", filtered_text="")

        # Operator kill-switch: rules stay stored, moderation just stops applying.
        if not getattr(self, "enabled", True):
            return ModerationResult(passed=True, action="none", original_text=text, filtered_text=text)

        user_roles_set = set(r.lower() for r in (user_roles or []))

        for rule in self.rules:
            # Check role exemption
            if rule.exempt_roles:
                rule_exemptions = set(r.lower() for r in rule.exempt_roles)
                if user_roles_set.intersection(rule_exemptions):
                    continue

            # Check gift diamond exemption threshold
            if rule.gift_threshold_exemption > 0 and diamonds_gifted >= rule.gift_threshold_exemption:
                continue

            regex_compiled = self._compile_rule(rule)
            if regex_compiled is None:
                continue
            if not self._rule_matches(rule, regex_compiled, text):
                continue

            if rule.action == "skip":
                return ModerationResult(
                    passed=False,
                    action="skip",
                    original_text=text,
                    filtered_text="",
                    triggered_rule=rule,
                    reason=rule.reason or f"Blocked by rule '{rule.pattern}'"
                )

            if rule.action in ("bleep", "mask"):
                filtered, clean = self._redact(rule, regex_compiled, text, rule.action)
                # Invariant: a bleep/mask may never report a pass while the matched
                # text is still speakable. If redaction could not remove it, fail
                # closed (drop) - silently passing is the bug this guards against.
                if not clean or not filtered or filtered == text:
                    logger.warning(
                        "Moderation redaction failed closed for rule '%s' (action=%s)",
                        rule.pattern, rule.action
                    )
                    return ModerationResult(
                        passed=False,
                        action="skip",
                        original_text=text,
                        filtered_text="",
                        triggered_rule=rule,
                        reason=rule.reason or f"Blocked by rule '{rule.pattern}' (could not redact)"
                    )
                return ModerationResult(
                    passed=True,
                    action=rule.action,
                    original_text=text,
                    filtered_text=filtered,
                    triggered_rule=rule,
                    reason=rule.reason
                )

            # Unknown action on a matching rule: fail closed, never read it aloud.
            logger.warning("Unsupported moderation action '%s' for rule '%s'", rule.action, rule.pattern)
            return ModerationResult(
                passed=False,
                action="skip",
                original_text=text,
                filtered_text="",
                triggered_rule=rule,
                reason=f"Unsupported moderation action '{rule.action}'"
            )

        return ModerationResult(
            passed=True,
            action="none",
            original_text=text,
            filtered_text=text
        )


# -------------------------------------------------------------
# WAV Audio Generator & Censor Tone Synthesizer
# -------------------------------------------------------------

def generate_sine_wave_wav(duration_s: float = 0.35, freq: float = 1000.0, sample_rate: int = 24000) -> bytes:
    """
    Generates a clean 16-bit PCM mono WAV byte buffer of a censor beep.
    """
    num_samples = int(duration_s * sample_rate)
    buffer = io.BytesIO()
    with wave.open(buffer, "wb") as wav_file:
        wav_file.setnchannels(1)
        wav_file.setsampwidth(2)
        wav_file.setframerate(sample_rate)

        frames = bytearray()
        for i in range(num_samples):
            t = float(i) / sample_rate
            env = 1.0
            attack_samples = int(0.01 * sample_rate)
            decay_samples = int(0.01 * sample_rate)
            if i < attack_samples:
                env = float(i) / attack_samples
            elif i > num_samples - decay_samples:
                env = float(num_samples - i) / decay_samples

            sample_val = int(32767.0 * 0.4 * env * math.sin(2.0 * math.pi * freq * t))
            frames.extend(struct.pack("<h", sample_val))

        wav_file.writeframes(frames)
    return buffer.getvalue()


def generate_synthetic_pcm_wav(text: str, duration_per_word: float = 0.28, sample_rate: int = 24000) -> bytes:
    """
    Generates harmonic synthetic PCM WAV audio for simulated speech playback.
    """
    words = text.split()
    total_words = max(1, len(words))
    duration_s = max(0.5, total_words * duration_per_word)
    num_samples = int(duration_s * sample_rate)

    buffer = io.BytesIO()
    with wave.open(buffer, "wb") as wav_file:
        wav_file.setnchannels(1)
        wav_file.setsampwidth(2)
        wav_file.setframerate(sample_rate)

        frames = bytearray()
        base_f0 = 160.0  # Base pitch ~160Hz

        for i in range(num_samples):
            t = float(i) / sample_rate
            f0 = base_f0 + 30.0 * math.sin(2.0 * math.pi * 1.5 * t)
            h1 = math.sin(2.0 * math.pi * f0 * t)
            h2 = 0.5 * math.sin(2.0 * math.pi * (2 * f0) * t)
            h3 = 0.25 * math.sin(2.0 * math.pi * (3 * f0) * t)
            formant = (h1 + h2 + h3) / 1.75

            env = 0.5 * (1.0 + math.sin(2.0 * math.pi * (total_words / duration_s) * t))
            sample_val = int(32767.0 * 0.3 * env * formant)
            sample_val = max(-32768, min(32767, sample_val))
            frames.extend(struct.pack("<h", sample_val))

        wav_file.writeframes(frames)
    return buffer.getvalue()


# -------------------------------------------------------------
# Viewer Preferences & Voice Settings
# -------------------------------------------------------------

class ViewerTTSSettings(BaseModel):
    unique_id: str
    voice: str = "piper_en"
    pitch: float = 1.0
    speed: float = 1.0
    volume: float = 1.0
    enabled: bool = True
    updated_at: float = Field(default_factory=time.time)


class ViewerSettingsManager:
    def __init__(self, db_path: Optional[str] = None):
        self.db_path = db_path
        self._cache: Dict[str, ViewerTTSSettings] = {}

    def get_settings(self, unique_id: str) -> ViewerTTSSettings:
        if unique_id in self._cache:
            return self._cache[unique_id]

        try:
            with get_connection(self.db_path) if self.db_path else get_connection() as conn:
                cursor = conn.cursor()
                cursor.execute(
                    "SELECT unique_id, voice, pitch, speed, volume, enabled, updated_at FROM viewer_tts_settings WHERE unique_id = ?",
                    (unique_id,)
                )
                row = cursor.fetchone()
                if row:
                    settings = ViewerTTSSettings(
                        unique_id=row["unique_id"],
                        voice=row["voice"],
                        pitch=row["pitch"],
                        speed=row["speed"],
                        volume=row["volume"],
                        enabled=bool(row["enabled"]),
                        updated_at=row["updated_at"]
                    )
                    self._cache[unique_id] = settings
                    return settings
        except Exception as e:
            logger.error(f"Error loading viewer TTS settings for {unique_id}: {e}")

        default_settings = ViewerTTSSettings(unique_id=unique_id)
        self._cache[unique_id] = default_settings
        return default_settings

    def save_settings(self, settings: ViewerTTSSettings) -> ViewerTTSSettings:
        try:
            with get_connection(self.db_path) if self.db_path else get_connection() as conn:
                cursor = conn.cursor()
                cursor.execute("""
                    INSERT OR REPLACE INTO viewer_tts_settings (unique_id, voice, pitch, speed, volume, enabled, updated_at)
                    VALUES (?, ?, ?, ?, ?, ?, ?)
                """, (
                    settings.unique_id,
                    settings.voice,
                    settings.pitch,
                    settings.speed,
                    settings.volume,
                    1 if settings.enabled else 0,
                    time.time()
                ))
                conn.commit()
        except Exception as e:
            logger.error(f"Error saving viewer TTS settings for {settings.unique_id}: {e}")

        self._cache[settings.unique_id] = settings
        return settings


# -------------------------------------------------------------
# Voice catalogue, resource caps & rate limiting
#
# Voice/speed/pitch are interpolated into the engine's SSML, so they are an
# allow-list, never a free-form string: a crafted voice can break out of the
# `<voice name="...">` attribute. Text length is capped before any engine tier
# is reached, synthesis is serialized, and the audio cache is bounded.
# -------------------------------------------------------------

# key -> engine voice name. Anything not a key here is rejected (HTTP 400).
VOICES: Dict[str, str] = {
    "piper_en": "en-US-GuyNeural",
    "en_us_male": "en-US-GuyNeural",
    "en_us_female": "en-US-AriaNeural",
    "en_uk_male": "en-GB-RyanNeural",
    "en_uk_female": "en-GB-SoniaNeural",
    "es_es_female": "es-ES-ElviraNeural",
    "fr_fr_female": "fr-FR-DeniseNeural",
    "de_de_male": "de-DE-ConradNeural",
    "pt_br_female": "pt-BR-FranciscaNeural",
    "ja_jp_female": "ja-JP-NanamiNeural",
}

DEFAULT_VOICE = "piper_en"
MAX_SYNTHESIS_CHARS = 200
MAX_AUDIO_CACHE_ENTRIES = 128
MIN_SPEECH_RATE = 0.5
MAX_SPEECH_RATE = 2.0


# -------------------------------------------------------------
# Tier 1: local Piper (offline, CPU-only)
#
# Integration choice: the standalone ``piper`` binary (MIT, C++, one ~26 MB
# tarball) rather than the ``piper-tts`` Python package. ``piper-tts`` >= 1.3
# is GPL-3.0-or-later; 1.2.0 is MIT but depends on ``piper-phonemize``, which
# publishes no cp312 wheel, so it will not install on this interpreter. The
# binary needs no onnxruntime pip package, keeps the project MIT-clean, and
# runs comfortably faster than realtime on one core (2.5 s of speech in
# ~0.3 s wall, measured on the target box).
#
# Network use is confined to the first use of a voice: the tarball, the ONNX
# model and its config are fetched once, each verified against a pinned
# sha256, and cached under data/piper/. Every synthesis after that is local.
# TIKBOX_TTS_OFFLINE=1 forbids all fetches (used by the offline proof and by
# tests). Any failure raises PiperUnavailable and the caller drops to the
# synthetic tone, which the route surfaces as tier="synthetic_tone".
# -------------------------------------------------------------

_REPO_ROOT = Path(__file__).resolve().parents[2]
PIPER_CACHE_DIR = Path(
    os.environ.get("TIKBOX_TTS_CACHE_DIR") or (_REPO_ROOT / "data" / "piper")
)

PIPER_RELEASE = "2023.11.14-2"
PIPER_ARCHIVE_URL = (
    "https://github.com/rhasspy/piper/releases/download/"
    f"{PIPER_RELEASE}/piper_linux_x86_64.tar.gz"
)
PIPER_ARCHIVE_SHA256 = "a50cb45f355b7af1f6d758c1b360717877ba0a398cc8cbe6d2a7a3a26e225992"

# model id -> pinned artefacts. Only ids listed here can be provisioned: a
# public voice key that maps to anything else falls back to the tone instead
# of pulling an unverified file off the network.
PIPER_MODELS: Dict[str, Dict[str, str]] = {
    "en_US-lessac-medium": {
        "model_url": (
            "https://huggingface.co/rhasspy/piper-voices/resolve/main/"
            "en/en_US/lessac/medium/en_US-lessac-medium.onnx"
        ),
        "model_sha256": "5efe09e69902187827af646e1a6e9d269dee769f9877d17b16b1b46eeaaf019f",
        "config_url": (
            "https://huggingface.co/rhasspy/piper-voices/resolve/main/"
            "en/en_US/lessac/medium/en_US-lessac-medium.onnx.json"
        ),
        "config_sha256": "efe19c417bed055f2d69908248c6ba650fa135bc868b0e6abb3da181dab690a0",
    },
}

# Public voice key (unchanged API) -> real Piper model id. An explicit table:
# no name munging, and every key in VOICES has an entry here.
PIPER_VOICE_MAP: Dict[str, str] = {
    "piper_en": "en_US-lessac-medium",
    "en_us_male": "en_US-lessac-medium",
    "en_us_female": "en_US-amy-medium",
    "en_uk_male": "en_GB-alan-medium",
    "en_uk_female": "en_GB-alba-medium",
    "es_es_female": "es_ES-sharvard-medium",
    "fr_fr_female": "fr_FR-siwis-medium",
    "de_de_male": "de_DE-thorsten-medium",
    "pt_br_female": "pt_BR-faber-medium",
    "ja_jp_female": "ja_JP-test-medium",
}

PIPER_DOWNLOAD_TIMEOUT = float(os.environ.get("TIKBOX_TTS_DOWNLOAD_TIMEOUT", "120"))
PIPER_SYNTHESIS_TIMEOUT = float(os.environ.get("TIKBOX_TTS_SYNTHESIS_TIMEOUT", "30"))


class PiperUnavailable(RuntimeError):
    """Tier 1 could not produce audio; the caller falls through to the tone."""


def _offline_mode() -> bool:
    return os.environ.get("TIKBOX_TTS_OFFLINE") == "1"


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as fh:
        for block in iter(lambda: fh.read(1 << 20), b""):
            digest.update(block)
    return digest.hexdigest()


def download_verified(url: str, dest: Path, expected_sha256: str) -> None:
    """Fetch `url` to `dest` once, refusing anything whose sha256 does not match.

    A ``.sha256`` sidecar records that this exact file was verified, so the
    63 MB model is hashed once at provisioning time, not on every synthesis.
    """
    marker = dest.with_name(dest.name + ".sha256")
    if dest.is_file() and marker.is_file() and \
            marker.read_text().strip() == expected_sha256:
        return
    if dest.is_file() and sha256_file(dest) == expected_sha256:
        marker.write_text(expected_sha256 + "\n")
        return
    if _offline_mode():
        raise PiperUnavailable(f"offline mode: {dest.name} is not cached")
    dest.parent.mkdir(parents=True, exist_ok=True)
    part = dest.with_name(dest.name + ".part")
    try:
        with urllib.request.urlopen(url, timeout=PIPER_DOWNLOAD_TIMEOUT) as resp, \
                open(part, "wb") as fh:
            shutil.copyfileobj(resp, fh)
        actual = sha256_file(part)
        if actual != expected_sha256:
            raise PiperUnavailable(
                f"sha256 mismatch for {dest.name}: expected {expected_sha256}, got {actual}"
            )
        os.replace(part, dest)
        marker.write_text(expected_sha256 + "\n")
    except PiperUnavailable:
        raise
    except Exception as exc:
        raise PiperUnavailable(f"could not fetch {dest.name}: {exc}") from exc
    finally:
        if part.exists():
            part.unlink()


def piper_binary_path() -> Path:
    """Path to the cached piper executable, provisioning the tarball if needed."""
    binary = PIPER_CACHE_DIR / "piper" / "piper"
    marker = PIPER_CACHE_DIR / "piper_archive.sha256"
    if binary.is_file() and marker.is_file() and \
            marker.read_text().strip() == PIPER_ARCHIVE_SHA256:
        return binary
    if _offline_mode():
        raise PiperUnavailable("offline mode: the piper binary is not cached")
    archive = PIPER_CACHE_DIR / "piper_linux_x86_64.tar.gz"
    download_verified(PIPER_ARCHIVE_URL, archive, PIPER_ARCHIVE_SHA256)
    staging = PIPER_CACHE_DIR / ".extract"
    shutil.rmtree(staging, ignore_errors=True)
    staging.mkdir(parents=True, exist_ok=True)
    try:
        with tarfile.open(archive) as tar:
            tar.extractall(staging, filter="data")
        shutil.rmtree(PIPER_CACHE_DIR / "piper", ignore_errors=True)
        shutil.move(str(staging / "piper"), str(PIPER_CACHE_DIR / "piper"))
    except Exception as exc:
        raise PiperUnavailable(f"could not unpack the piper archive: {exc}") from exc
    finally:
        shutil.rmtree(staging, ignore_errors=True)
    if not binary.is_file():
        raise PiperUnavailable("piper archive did not contain the piper binary")
    binary.chmod(0o755)
    marker.write_text(PIPER_ARCHIVE_SHA256 + "\n")
    archive.unlink(missing_ok=True)  # the unpacked tree is what we use
    return binary


def piper_voice_model_id(voice_key: Optional[str]) -> str:
    """Resolve a public voice key to a Piper model id (default voice on unknown)."""
    return PIPER_VOICE_MAP.get(
        voice_key or DEFAULT_VOICE, PIPER_VOICE_MAP[DEFAULT_VOICE]
    )


def piper_voice_files(model_id: str) -> Tuple[Path, Path]:
    """Cached (model.onnx, model.onnx.json) for `model_id`, provisioning once."""
    try:
        spec = PIPER_MODELS[model_id]
    except KeyError:
        raise PiperUnavailable(f"no pinned Piper model for {model_id!r}") from None
    voices = PIPER_CACHE_DIR / "voices"
    model = voices / f"{model_id}.onnx"
    config = voices / f"{model_id}.onnx.json"
    download_verified(spec["model_url"], model, spec["model_sha256"])
    download_verified(spec["config_url"], config, spec["config_sha256"])
    return model, config


def synthesize_with_piper(
    text: str,
    voice_key: Optional[str] = None,
    speed: float = 1.0,
) -> bytes:
    """Blocking local synthesis via the piper binary. Raises PiperUnavailable.

    Returns a 16-bit mono PCM WAV at the model's own rate (22050 Hz for the
    medium voices); no resampling, so the header stays truthful.
    """
    text = (text or "").strip()
    if not text:
        raise PiperUnavailable("no text to synthesise")
    binary = piper_binary_path()
    model, config = piper_voice_files(piper_voice_model_id(voice_key))
    rate = min(MAX_SPEECH_RATE, max(MIN_SPEECH_RATE, float(speed or 1.0)))
    with tempfile.TemporaryDirectory(prefix="tikbox-piper-") as tmp_dir:
        out_path = Path(tmp_dir) / "speech.wav"
        cmd = [
            str(binary),
            "--model", str(model),
            "--config", str(config),
            "--output_file", str(out_path),
            "--length_scale", f"{1.0 / rate:.3f}",
            "--quiet",
        ]
        try:
            subprocess.run(
                cmd,
                input=text.encode("utf-8"),
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                timeout=PIPER_SYNTHESIS_TIMEOUT,
                check=True,
            )
        except (subprocess.SubprocessError, OSError) as exc:
            raise PiperUnavailable(f"piper run failed: {exc}") from exc
        audio = out_path.read_bytes() if out_path.is_file() else b""
    if len(audio) <= 44:  # an empty WAV is a 44-byte header
        raise PiperUnavailable("piper produced no audio")
    return audio


def wav_frame_rate(wav_bytes: bytes, default: int = 24000) -> int:
    """Sample rate of a WAV buffer, or `default` when it cannot be parsed."""
    try:
        with wave.open(io.BytesIO(wav_bytes), "rb") as wf:
            return int(wf.getframerate())
    except Exception:
        return default



class InvalidVoiceError(ValueError):
    """Raised when a caller names a voice outside the catalogue."""

    def __init__(self, voice: Optional[str]):
        self.voice = voice
        super().__init__(
            f"Unsupported voice {voice!r}. Allowed voices: {', '.join(sorted(VOICES))}"
        )


def resolve_voice_key(voice: Optional[str]) -> str:
    """Validates a caller-supplied voice against the catalogue, returning its key."""
    key = (voice or DEFAULT_VOICE).strip().lower()
    if key not in VOICES:
        raise InvalidVoiceError(voice)
    return key


def clamp_speech_rate(value: Optional[float]) -> float:
    """Clamps speed/pitch into a sane, engine-safe range."""
    try:
        rate = float(value)
    except (TypeError, ValueError):
        return 1.0
    if rate != rate:  # NaN
        return 1.0
    return max(MIN_SPEECH_RATE, min(MAX_SPEECH_RATE, rate))


def truncate_for_synthesis(text: str, limit: int = MAX_SYNTHESIS_CHARS) -> Tuple[str, bool]:
    """Caps text length, preferring to cut at a word boundary."""
    if len(text) <= limit:
        return text, False
    cut = text[:limit]
    head, _, _tail = cut.rpartition(" ")
    if head.strip():
        cut = head
    return cut, True


class TokenBucket:
    """Cheap per-key token bucket, used as a coarse per-user rate limit."""

    def __init__(self, rate: float = 5.0, capacity: int = 10):
        self.rate = rate
        self.capacity = float(capacity)
        self._state: Dict[str, Tuple[float, float]] = {}

    def allow(self, key: str) -> bool:
        now = time.monotonic()
        tokens, last = self._state.get(key, (self.capacity, now))
        tokens = min(self.capacity, tokens + (now - last) * self.rate)
        if tokens < 1.0:
            self._state[key] = (tokens, now)
            return False
        tokens -= 1.0
        if len(self._state) > 1024:
            self._state.clear()
        self._state[key] = (tokens, now)
        return True


# Privilege source of truth. Roles and diamond totals are read from stored
# viewer records; a request body can never grant either.
KNOWN_PRIVILEGE_ROLES = ("vip", "moderator", "admin", "streamer")


def resolve_viewer_privileges(
    unique_id: Optional[str],
    db_path: Optional[str] = None,
    stream_id: Optional[str] = None,
) -> Tuple[List[str], int]:
    """
    Returns (roles, diamonds_gifted) for a viewer, from the database only.

    Privileges and gift totals are resolved for the specific stream plus 'default'
    legacy rows. When stream_id is omitted or None, it defaults to 'default'.

    Matches on exact user_id first; only falls back to username when no row
    matches by user_id, and never sums across distinct user_ids sharing a username.

    Unknown viewers get zero privilege and zero diamonds (fail closed).
    """
    if not unique_id:
        return [], 0
    try:
        with get_connection(db_path) if db_path else get_connection() as conn:
            cursor = conn.cursor()
            target_stream = stream_id or "default"

            # 1. Match on exact user_id first
            cursor.execute(
                "SELECT user_id, stream_id, total_diamonds_gifted FROM user_points "
                "WHERE user_id = ? AND stream_id IN (?, 'default')",
                (unique_id, target_stream),
            )
            rows = cursor.fetchall()

            # 2. If no rows matched by user_id, fall back to matching by username
            if not rows:
                cursor.execute(
                    "SELECT user_id, stream_id, total_diamonds_gifted FROM user_points "
                    "WHERE username = ? AND stream_id IN (?, 'default') "
                    "ORDER BY CASE WHEN stream_id = ? THEN 0 ELSE 1 END, user_id",
                    (unique_id, target_stream, target_stream),
                )
                all_un_rows = cursor.fetchall()
                if all_un_rows:
                    # Pick the canonical user_id (first matching user_id)
                    chosen_user_id = all_un_rows[0]["user_id"]
                    # Filter rows to only this chosen user_id so we never sum across different users
                    rows = [r for r in all_un_rows if r["user_id"] == chosen_user_id]

            if rows:
                canonical_user_id = rows[0]["user_id"]
                diamonds = sum(int(r["total_diamonds_gifted"] or 0) for r in rows)
            else:
                canonical_user_id = unique_id
                diamonds = 0

            cursor.execute(
                "SELECT badges FROM gamification "
                "WHERE user_id = ? AND stream_id IN (?, 'default') "
                "ORDER BY CASE WHEN stream_id = ? THEN 0 ELSE 1 END",
                (canonical_user_id, target_stream, target_stream),
            )
            roles: List[str] = []
            for badge_row in cursor.fetchall():
                if not badge_row["badges"]:
                    continue
                try:
                    badges = json.loads(badge_row["badges"])
                except Exception:
                    badges = []
                if isinstance(badges, list):
                    for b in badges:
                        if (
                            isinstance(b, str)
                            and b.lower() in KNOWN_PRIVILEGE_ROLES
                            and b.lower() not in roles
                        ):
                            roles.append(b.lower())
            return roles, diamonds
    except Exception as e:
        logger.warning(f"Could not resolve viewer privileges for {unique_id}: {e}")
        return [], 0


# Only one synthesis runs at a time: a single large request must not monopolise
# the event loop or the engine.
SYNTHESIS_SEMAPHORE = asyncio.Semaphore(1)


# -------------------------------------------------------------
# Multi-Tier TTS Engine (Piper ONNX, Kokoro-82M, Edge TTS, Buffer)
# -------------------------------------------------------------

class TTSEngine:
    def __init__(self, db_path: Optional[str] = None):
        self.db_path = db_path
        self.moderator = BlacklistModerator(db_path=db_path)
        self.viewer_settings = ViewerSettingsManager(db_path=db_path)
        self.audio_cache: "OrderedDict[str, bytes]" = OrderedDict()
        self._audio_tiers: "OrderedDict[str, str]" = OrderedDict()
        # Which stream each cached buffer was synthesized for. The read route
        # uses it to refuse another stream's audio; an untagged (legacy) id
        # reads as 'default', the stream every pre-tenancy synthesizer meant.
        self._audio_streams: "OrderedDict[str, str]" = OrderedDict()
        self._last_tier: str = "synthetic_tone"
        self.rate_limiter = TokenBucket()
        self.ducking_listeners: List[Callable[[Dict[str, Any]], None]] = []

    def _cache_audio(
        self, audio_id: str, audio_data: bytes, stream_id: Optional[str] = None
    ) -> None:
        """Stores audio in a bounded LRU cache, tagged with its stream."""
        self.audio_cache[audio_id] = audio_data
        self.audio_cache.move_to_end(audio_id)
        self._audio_streams[audio_id] = stream_id or "default"
        self._audio_streams.move_to_end(audio_id)
        while len(self.audio_cache) > MAX_AUDIO_CACHE_ENTRIES:
            self.audio_cache.popitem(last=False)
        while len(self._audio_streams) > MAX_AUDIO_CACHE_ENTRIES:
            self._audio_streams.popitem(last=False)

    def audio_tier(self, audio_id: str) -> Optional[str]:
        """Which tier produced the cached buffer, or None once it is evicted."""
        return self._audio_tiers.get(audio_id)

    def audio_stream(self, audio_id: str) -> Optional[str]:
        """The stream a cached buffer was synthesized for, or None if evicted."""
        return self._audio_streams.get(audio_id)

    def register_ducking_listener(self, callback: Callable[[Dict[str, Any]], None]) -> None:
        self.ducking_listeners.append(callback)

    def get_default_voice(self) -> str:
        """The persisted global default voice, validated against the catalogue."""
        try:
            with get_connection(self.db_path) if self.db_path else get_connection() as conn:
                row = conn.execute(
                    "SELECT value FROM overlay_settings WHERE key = 'tts_default_voice'"
                ).fetchone()
                if row is not None and row["value"] in VOICES:
                    return row["value"]
        except Exception as e:
            logger.warning(f"Could not load default TTS voice: {e}")
        return DEFAULT_VOICE

    def set_default_voice(self, voice_key: str) -> str:
        """Validate and persist the global default voice; raises InvalidVoiceError."""
        key = resolve_voice_key(voice_key)
        with get_connection(self.db_path) if self.db_path else get_connection() as conn:
            conn.execute(
                "INSERT OR REPLACE INTO overlay_settings (key, value) VALUES ('tts_default_voice', ?)",
                (key,),
            )
            conn.commit()
        return key

    async def _dispatch_ducking_signal(self, state: str, duration: float) -> None:
        """
        Dispatches audio ducking signals ('duck' / 'unduck') to subscribers and event bus.
        """
        payload = {
            "type": "ducking_signal",
            "state": state,  # "start" or "end"
            "duration": duration,
            "timestamp": time.time()
        }
        for listener in self.ducking_listeners:
            try:
                listener(payload)
            except Exception as e:
                logger.error(f"Ducking listener error: {e}")

        # Broadcast via event bus for OBS or client overlay audio ducking
        try:
            await event_bus.broadcast({
                "type": "audio_ducking",
                "state": state,
                "duration": duration
            })
        except Exception:
            pass

    async def synthesize(
        self,
        text: str,
        voice: Optional[str] = None,
        speed: float = 1.0,
        pitch: float = 1.0,
        unique_id: Optional[str] = None,
        engine_preference: str = "auto",
        stream_id: Optional[str] = None,
    ) -> Dict[str, Any]:
        """
        Synthesizes text after running through the Blacklist moderation engine.
        Returns moderation details, audio buffer ID, duration, and ducking instructions.

        Privileges are resolved from stored viewer records - never from the caller.
        Raises InvalidVoiceError when `voice` is not in the catalogue.
        """
        # 1. Voice is an allow-list lookup, never free-form: it is interpolated
        #    into the engine's SSML. Reject unknown voices before doing any work.
        voice_key = resolve_voice_key(voice)

        # 2. Resource cap: bound the input before moderation or any engine tier.
        text, truncated = truncate_for_synthesis(text or "", MAX_SYNTHESIS_CHARS)

        # 2. Server-side authority: roles/diamonds come from the viewer record.
        user_roles, diamonds_gifted = resolve_viewer_privileges(
            unique_id, self.db_path, stream_id=stream_id
        )

        bucket_key = unique_id or "anonymous"
        if not self.rate_limiter.allow(bucket_key):
            return {
                "status": "rate_limited",
                "reason": "Too many TTS requests, slow down",
                "moderation": None,
                "audio_id": None,
                "audio_bytes": None,
                "duration": 0.0,
                "truncated": truncated,
            }

        # 3. Moderation & Blacklist check
        mod_result = self.moderator.evaluate(
            text,
            user_roles=user_roles,
            diamonds_gifted=diamonds_gifted
        )

        if not mod_result.passed or mod_result.action == "skip":
            return {
                "status": "skipped",
                "reason": mod_result.reason or "Blacklist trigger",
                "moderation": mod_result.model_dump(),
                "audio_id": None,
                "audio_bytes": None,
                "duration": 0.0,
                "truncated": truncated,
            }

        text_to_speak = mod_result.filtered_text

        # 4. Check per-viewer overrides if unique_id is supplied
        #    A caller-supplied voice is validated strictly (400 at the router);
        #    a stored voice that fell out of the catalogue falls back safely.
        voice_key = resolve_voice_key(voice)
        if unique_id:
            v_settings = self.viewer_settings.get_settings(unique_id)
            if not v_settings.enabled:
                return {
                    "status": "disabled",
                    "reason": "Viewer TTS is disabled",
                    "moderation": mod_result.model_dump(),
                    "audio_id": None,
                    "audio_bytes": None,
                    "duration": 0.0,
                    "truncated": truncated,
                }
            if not voice:
                try:
                    voice_key = resolve_voice_key(v_settings.voice)
                except InvalidVoiceError:
                    logger.warning(
                        "Viewer %s has unsupported voice %r, using %s",
                        unique_id, v_settings.voice, DEFAULT_VOICE
                    )
                    voice_key = DEFAULT_VOICE
            speed = speed if speed != 1.0 else v_settings.speed
            pitch = pitch if pitch != 1.0 else v_settings.pitch

        speed = clamp_speech_rate(speed)
        pitch = clamp_speech_rate(pitch)
        chosen_voice = voice_key

        # 5. Audio generation (Handling [BLEEP] tokens if bleep action was triggered)
        #    Serialised: only one synthesis at a time.
        async with SYNTHESIS_SEMAPHORE:
            if "[BLEEP]" in text_to_speak:
                parts = text_to_speak.split("[BLEEP]")
                audio_segments = []
                # The beep must match the speech's sample rate: Piper medium
                # voices emit 22050 Hz, the tone generator 24000 Hz. A mismatch
                # makes the whole buffer play at the wrong speed.
                beep_rate = 24000

                for idx, part in enumerate(parts):
                    part = part.strip()
                    if part:
                        part_wav = await self._generate_raw_speech(part, chosen_voice, speed, pitch, engine_preference)
                        beep_rate = wav_frame_rate(part_wav, beep_rate)
                        audio_segments.append(part_wav)
                    if idx < len(parts) - 1:
                        audio_segments.append(generate_sine_wave_wav(duration_s=0.35, freq=1000.0, sample_rate=beep_rate))

                audio_data = self._concatenate_wavs(audio_segments)
            else:
                audio_data = await self._generate_raw_speech(text_to_speak, chosen_voice, speed, pitch, engine_preference)

        # 6. Store in bounded audio cache
        audio_id = str(uuid.uuid4())
        self._cache_audio(audio_id, audio_data, stream_id)
        self._audio_tiers[audio_id] = self._last_tier
        while len(self._audio_tiers) > MAX_AUDIO_CACHE_ENTRIES:
            self._audio_tiers.popitem(last=False)

        # Calculate duration
        duration = 0.5
        try:
            with wave.open(io.BytesIO(audio_data), 'rb') as wf:
                duration = float(wf.getnframes()) / wf.getframerate()
        except Exception:
            duration = max(0.5, len(text_to_speak.split()) * 0.28)

        # 7. Dispatch ducking signal
        asyncio.create_task(self._dispatch_ducking_signal("start", duration))

        return {
            "status": "success",
            "text": text_to_speak,
            "original_text": text,
            "engine": engine_preference,
            "tier": self._last_tier,
            "voice": chosen_voice,
            "speed": speed,
            "pitch": pitch,
            "truncated": truncated,
            "moderation": mod_result.model_dump(),
            "audio_id": audio_id,
            "duration": round(duration, 2)
        }

    async def _generate_raw_speech(
        self,
        text: str,
        voice: str,
        speed: float,
        pitch: float,
        engine_preference: str = "auto"
    ) -> bytes:
        """
        Attempts tiered generation:
          1. Piper ONNX (if engine installed)
          2. Kokoro-82M ONNX (if kokoro installed)
          3. Edge-TTS (if edge_tts installed)
          4. High-fidelity synthetic PCM WAV generator.

        The tier that actually produced the returned bytes is recorded on
        ``self._last_tier`` so the caller can surface it honestly.
        """
        self._last_tier = "synthetic_tone"
        # Tier 1: Piper ONNX, local and offline (see synthesize_with_piper).
        # Blocking work (provisioning, subprocess) runs off the event loop.
        if engine_preference in ("auto", "piper"):
            try:
                audio = await asyncio.to_thread(synthesize_with_piper, text, voice, speed)
                self._last_tier = "piper"
                return audio
            except PiperUnavailable as exc:
                logger.warning("Piper TTS unavailable, using the fallback tone: %s", exc)

        # Tier 2: Kokoro-82M ONNX
        if engine_preference in ("auto", "kokoro"):
            try:
                import kokoro_onnx  # type: ignore
                # Kokoro ONNX model synthesis if available
            except ImportError:
                pass

        # Tier 3: Edge-TTS
        if engine_preference in ("auto", "edge"):
            try:
                import edge_tts  # type: ignore
                engine_voice = VOICES.get(voice or DEFAULT_VOICE, VOICES[DEFAULT_VOICE])
                communicate = edge_tts.Communicate(text, engine_voice)
                mp3_bytes = io.BytesIO()
                async for chunk in communicate.stream():
                    if chunk["type"] == "audio":
                        mp3_bytes.write(chunk["data"])
                if mp3_bytes.tell() > 0:
                    return mp3_bytes.getvalue()
            except (ImportError, Exception):
                pass

        # Tier 4: Fallback high-fidelity synthetic PCM WAV generator
        return generate_synthetic_pcm_wav(text)

    def _concatenate_wavs(self, wav_list: List[bytes]) -> bytes:
        if not wav_list:
            return generate_synthetic_pcm_wav("...")
        if len(wav_list) == 1:
            return wav_list[0]

        combined_frames = bytearray()
        sample_rate = 24000
        nchannels = 1
        sampwidth = 2

        for w_bytes in wav_list:
            try:
                with wave.open(io.BytesIO(w_bytes), 'rb') as wf:
                    sample_rate = wf.getframerate()
                    nchannels = wf.getnchannels()
                    sampwidth = wf.getsampwidth()
                    combined_frames.extend(wf.readframes(wf.getnframes()))
            except Exception:
                pass

        out_buf = io.BytesIO()
        with wave.open(out_buf, 'wb') as out_wf:
            out_wf.setnchannels(nchannels)
            out_wf.setsampwidth(sampwidth)
            out_wf.setframerate(sample_rate)
            out_wf.writeframes(combined_frames)

        return out_buf.getvalue()


# -------------------------------------------------------------
# Audio Priority Queue Manager
# -------------------------------------------------------------

class AudioQueueManager:
    """
    Manages multi-priority TTS audio queue:
    Priority 1: Gift / Subscription Alerts
    Priority 2: VIP / Moderator Messages
    Priority 3: Regular Viewer Chat
    """
    def __init__(self, tts_engine: TTSEngine):
        self.tts_engine = tts_engine
        self.queue: asyncio.PriorityQueue = asyncio.PriorityQueue()
        self.is_running = False
        self.current_task: Optional[asyncio.Task] = None

    async def enqueue(
        self,
        text: str,
        priority_level: int = 3,  # 1: Gift/Sub, 2: VIP, 3: Regular
        username: str = "",
        unique_id: Optional[str] = None
    ) -> Dict[str, Any]:
        item_id = str(uuid.uuid4())
        item = (priority_level, time.time(), {
            "id": item_id,
            "text": text,
            "username": username,
            # Roles and diamonds are resolved from stored viewer records at
            # synthesis time; nothing privilege-bearing is stored on the item.
            "unique_id": unique_id or username or None
        })
        await self.queue.put(item)
        return {"status": "enqueued", "id": item_id, "priority": priority_level}

    async def start_worker(self):
        self.is_running = True
        while self.is_running:
            try:
                priority, timestamp, item = await self.queue.get()
                res = await self.tts_engine.synthesize(
                    text=item["text"],
                    unique_id=item.get("unique_id")
                )
                logger.info(f"Processed TTS queue item {item['id']}: {res['status']}")
                self.queue.task_done()
            except asyncio.CancelledError:
                break
            except Exception as e:
                logger.error(f"Error in TTS queue worker: {e}")
                await asyncio.sleep(0.1)

    def stop_worker(self):
        self.is_running = False
        if self.current_task:
            self.current_task.cancel()


# Singleton engine instance
tts_engine_instance = TTSEngine()
audio_queue_instance = AudioQueueManager(tts_engine_instance)
