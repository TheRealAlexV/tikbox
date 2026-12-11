"""LibreTranslate client for TikBox chat translation.

Engine boundary
---------------
The service runs in its own container and is addressed by its *direct* LAN URL
(``http://10.100.0.34:5000``), never through ``libretranslate.vaninollc.com``:
that public name is NXDOMAIN and every request through it fails before it ever
reaches the engine.  ``assert_engine_config()`` runs at import so a bad
``LIBRETRANSLATE_URL`` fails the boot instead of the chat page.

Hard client-side cap
--------------------
The engine happily accepts ~60k characters over ~157 s on one request.  That is
not a feature here: four gunicorn workers are shared by every viewer, so one
oversized paste would stall translation for everyone.  ``MAX_CHARS`` (400) is a
load guardrail, not politeness.  The API layer enforces the same cap per item.

Quality tiers are data
----------------------
``es`` and ``zh`` are good; ``ja`` returns wrong text in both directions and
``ar`` drops whole sentences (and emoji are stripped, full-width ``！？`` lose
clauses).  Each language carries an explicit tier, so the API reports
``quality: "degraded"`` plus a note instead of showing confident nonsense.

This module never mutates or replaces the original message: callers receive the
translation *beside* the original text.

Short traffic
-------------
TikTok chat is mostly "gg", "谢谢", one emoji, a URL or an @mention.  None of
that is worth an upstream call and short text is exactly where ``/detect`` is
least confident, so: inputs that cannot carry meaning are passed through
untouched (``passthrough: true``), and when detection still returns ``unknown``
the engine is asked once more with ``source: "auto"`` and does its own
detection.  Only if that call fails does the item come back with an error.
"""

from __future__ import annotations

import asyncio
import hashlib
import logging
import math
import os
import re
import time
from collections import OrderedDict
from typing import Any, Callable, Optional
from urllib.parse import urlparse

import aiohttp

from .translate_cache import cache_key

logger = logging.getLogger(__name__)

ENGINE_NAME = "libretranslate"
ENGINE_PUBLIC_HOST = "libretranslate.vaninollc.com"
ENGINE_URL = os.environ.get(
    "LIBRETRANSLATE_URL", "http://10.100.0.34:5000"
).rstrip("/")

MAX_CHARS = 400  # per text; see module docstring -- this is a load guardrail
MAX_BATCH = 20  # per POST /api/translate call
MAX_BATCH_CHARS = 4000  # across a whole batch
REQUEST_TIMEOUT_S = 4.0
RETRIES = 1  # one retry => two attempts per text
CACHE_MAX_ENTRIES = 5000
CACHE_TTL_S = 3600.0
BREAKER_FAILURES = 5
BREAKER_COOLDOWN_S = 60.0
DETECT_CONFIDENCE = 0.6

DEGRADED_NOTE = "machine translation — this language is unreliable"

# --- Quality tiers (data, not scattered ifs) ----------------------------------
GOOD_LANGUAGES = frozenset(
    {"en", "es", "zh", "pt", "fr", "de", "ru", "hi", "id", "it", "tr", "th", "vi", "ko"}
)
DEGRADED_LANGUAGES = frozenset({"ar", "ja"})

QUALITY: dict[str, str] = {code: "good" for code in GOOD_LANGUAGES}
QUALITY.update({code: "degraded" for code in DEGRADED_LANGUAGES})

# The engine's real vocabulary, as reported by GET /languages from the live
# service on 2026-12-10: 16 entries, Chinese served as ``zh-Hans``.
ENGINE_LANGUAGES: dict[str, str] = {
    "en": "English",
    "ar": "Arabic",
    "zh": "Chinese",
    "fr": "French",
    "de": "German",
    "es": "Spanish",
    "hi": "Hindi",
    "id": "Indonesian",
    "it": "Italian",
    "ja": "Japanese",
    "ko": "Korean",
    "pt": "Portuguese",
    "ru": "Russian",
    "th": "Thai",
    "tr": "Turkish",
    "vi": "Vietnamese",
}

# The ten locales the TikBox UI exposes in its picker, with native names.
# Ordered roughly by live-chat volume; add/remove here, the route reads this.
UI_LANGUAGES: tuple[tuple[str, str, str], ...] = (
    ("en", "English", "English"),
    ("es", "Spanish", "Español"),
    ("pt", "Portuguese", "Português"),
    ("fr", "French", "Français"),
    ("de", "German", "Deutsch"),
    ("it", "Italian", "Italiano"),
    ("ru", "Russian", "Русский"),
    ("hi", "Hindi", "हिन्दी"),
    ("id", "Indonesian", "Bahasa Indonesia"),
    ("zh", "Chinese", "中文"),
)


class TranslateError(Exception):
    """Base class: ``code`` is what the API puts on a failed item."""

    code = "translate_failed"


class TextTooLong(TranslateError):
    code = "text_too_long"


class EngineUnavailable(TranslateError):
    code = "unavailable"


class UpstreamError(TranslateError):
    code = "upstream_error"


# --- Emoji preservation -------------------------------------------------------
# Clusters (not single code points) so ZWJ sequences, skin tones and flags stay
# whole.  The engine drops these; the reader should not.
_EMOJI_CLUSTER = re.compile(
    "(?:"
    "[\U0001F1E6-\U0001F1FF]{2}"  # flags: two regional indicators
    "|"
    "[\U0001F000-\U0001FAFF\u2600-\u27BF\u2B00-\u2BFF\u2764]"
    "(?:\uFE0F|[\U0001F3FB-\U0001F3FF])?"
    "(?:\u200D[\U0001F000-\U0001FAFF\u2600-\u27BF\u2B00-\u2BFF\u2764]"
    "(?:\uFE0F|[\U0001F3FB-\U0001F3FF])?)*"
    ")"
)


def extract_emoji(text: str) -> list[str]:
    """Every emoji cluster in ``text``, in order (duplicates kept)."""
    return _EMOJI_CLUSTER.findall(text)


def reattach_emoji(original: str, translated: str) -> str:
    """Re-append emoji the engine dropped, preserving the translation itself."""
    emoji = extract_emoji(original)
    if not emoji:
        return translated
    missing = [item for item in emoji if item not in translated]
    if not missing:
        return translated
    if not translated.strip():
        return "".join(emoji)
    return translated.rstrip() + " " + "".join(missing)


_URL_RE = re.compile(r"(?:https?://|www\.)\S+", re.IGNORECASE)
_MENTION_RE = re.compile(r"@[A-Za-z0-9_.]+")

PASSTHROUGH_MAX_CHARS = 3


def is_passthrough(text: str) -> bool:
    """True when sending ``text`` upstream cannot add value.

    Covers the four shapes that dominate short chat and are exactly where
    detection is least reliable: very short strings (``gg``, ``谢谢``, ``123``),
    emoji-only, URLs, and @mentions.  Punctuation-only input (``?``, ``!!``)
    falls out of the "no alphanumeric content" rule; CJK counts as alphanumeric,
    so ``谢谢`` is caught by the length rule, not by this one.
    """
    stripped = text.strip()
    if len(stripped) <= PASSTHROUGH_MAX_CHARS:
        return True
    remainder = _EMOJI_CLUSTER.sub("", stripped)
    remainder = _URL_RE.sub("", remainder)
    remainder = _MENTION_RE.sub("", remainder)
    return not any(char.isalnum() for char in remainder)


def passthrough_result(text: str, source: str, target: str) -> dict[str, Any]:
    return build_result(
        text, text, source, target, cached=True, passthrough=True
    )


# --- Language codes -----------------------------------------------------------
def api_code(code: str) -> str:
    """Engine vocabulary -> the code TikBox exposes (``zh-Hans`` -> ``zh``)."""
    if code.lower() in ("zh", "zh-hans", "zh-cn"):
        return "zh"
    return code


def engine_source_code(code: str) -> str:
    """API code -> the code the engine wants in ``source``."""
    if api_code(code) == "zh":
        return "zh-Hans"
    return code


def quality_of(code: str) -> str:
    return QUALITY.get(api_code(code), "good")


def quality_of_pair(source: str, target: str) -> str:
    """A pair is only ``good`` when *both* sides are; ar/ja are unreliable both ways.

    The obvious case is a degraded target (ar, ja).  The one that bites is a
    degraded *source*: ``ar -> en`` drops sentences and ``ja -> en`` invents
    text, so reporting those as ``good`` would be exactly the confident
    nonsense this tier system exists to prevent.
    """
    if quality_of(target) == "degraded":
        return "degraded"
    if source not in ("", "auto", "unknown", None) and quality_of(source) == "degraded":
        return "degraded"
    return "good"


# --- Clock-agnostic cache & breaker (tests inject a fake clock) ---------------
class TTLCache:
    def __init__(
        self,
        maxsize: int = CACHE_MAX_ENTRIES,
        ttl: float = CACHE_TTL_S,
        clock: Optional[Callable[[], float]] = None,
    ) -> None:
        self.maxsize = maxsize
        self.ttl = ttl
        self.clock = clock or time.monotonic
        self._data: "OrderedDict[Any, tuple[Any, float]]" = OrderedDict()

    def get(self, key: Any) -> Any:
        entry = self._data.get(key)
        if entry is None:
            return None
        value, expires_at = entry
        if expires_at <= self.clock():
            self._data.pop(key, None)
            return None
        self._data.move_to_end(key)
        return value

    def put(self, key: Any, value: Any) -> None:
        self._data[key] = (value, self.clock() + self.ttl)
        self._data.move_to_end(key)
        while len(self._data) > self.maxsize:
            self._data.popitem(last=False)

    def clear(self) -> None:
        self._data.clear()

    def __len__(self) -> int:
        return len(self._data)


class CircuitBreaker:
    """Stops hitting a dead engine for ``cooldown`` seconds.

    First five consecutive failures open it; while open every caller gets
    ``EngineUnavailable`` immediately (the chat page must not wait 4 s per
    message on a dead service).  After the window one probe is allowed; success
    closes, failure re-opens.
    """

    def __init__(
        self,
        threshold: int = BREAKER_FAILURES,
        cooldown: float = BREAKER_COOLDOWN_S,
        clock: Optional[Callable[[], float]] = None,
    ) -> None:
        self.threshold = threshold
        self.cooldown = cooldown
        self.clock = clock or time.monotonic
        self.failures = 0
        self._open_until: Optional[float] = None
        self._probing = False

    @property
    def is_open(self) -> bool:
        return self._open_until is not None and self.clock() < self._open_until

    def allow(self) -> bool:
        if self._open_until is None:
            return True
        if self.clock() >= self._open_until:
            self._probing = True  # half-open: let exactly one probe through
            return True
        return False

    def record_success(self) -> None:
        self.failures = 0
        self._open_until = None
        self._probing = False

    def record_failure(self) -> None:
        if self._probing:
            self._open_until = self.clock() + self.cooldown
            self._probing = False
            self.failures = self.threshold
            return
        self.failures += 1
        if self.failures >= self.threshold:
            self._open_until = self.clock() + self.cooldown


# --- Module state -------------------------------------------------------------
_cache = TTLCache()
_detect_cache = TTLCache()
_breaker = CircuitBreaker()
_inflight: "dict[str, asyncio.Future]" = {}
_session: Optional[aiohttp.ClientSession] = None


def reset_state() -> None:
    """Test hook: drop cache, in-flight map and breaker counters."""
    _cache.clear()
    _detect_cache.clear()
    _inflight.clear()
    _breaker.failures = 0
    _breaker._open_until = None
    _breaker._probing = False


def assert_engine_config() -> None:
    """Fail the boot on the two mistakes this feature has already paid for.

    * a public/NXDOMAIN host instead of the direct container URL;
    * a language present in the engine vocabulary with no quality tier (an
      unclassified language would silently render as "good").
    """
    host = (urlparse(ENGINE_URL).hostname or "").lower()
    if host == ENGINE_PUBLIC_HOST or host.endswith(".vaninollc.com"):
        raise RuntimeError(
            f"LIBRETRANSLATE_URL points at {host!r}; use the direct container URL "
            f"http://10.100.0.34:5000 (the public name is NXDOMAIN)"
        )
    untiered = set(ENGINE_LANGUAGES) - set(QUALITY)
    unknown = set(QUALITY) - set(ENGINE_LANGUAGES)
    if untiered or unknown:
        raise RuntimeError(
            f"language quality tiers disagree with the engine vocabulary: "
            f"untiered={sorted(untiered)} unknown={sorted(unknown)}"
        )
    ui_untiered = {code for code, _name, _native in UI_LANGUAGES} - set(QUALITY)
    if ui_untiered:
        raise RuntimeError(f"UI languages without a quality tier: {sorted(ui_untiered)}")


assert_engine_config()


async def _get_session() -> aiohttp.ClientSession:
    global _session
    if _session is None or _session.closed:
        _session = aiohttp.ClientSession()
    return _session


async def close_session() -> None:
    global _session
    if _session is not None and not _session.closed:
        await _session.close()
    _session = None


async def startup_check(session: Optional[aiohttp.ClientSession] = None) -> bool:
    """Best-effort probe the app lifespan MAY call; never raises, never blocks boot.

    A dead engine is handled by the circuit breaker at request time, so a failed
    probe is a log line, not a reason to refuse to serve TikBox.
    """
    try:
        data = await _post("/languages", None, session=session, method="GET", retry=False)
        ok = isinstance(data, list) and len(data) > 0
        logger.info("libretranslate reachable at %s (%d languages)", ENGINE_URL, len(data or []))
        return ok
    except Exception as exc:  # noqa: BLE001 - boot must survive a dead engine
        logger.warning("libretranslate unreachable at %s: %s", ENGINE_URL, exc)
        return False


def _sha(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


async def _post(
    path: str,
    payload: Optional[dict[str, Any]],
    session: Optional[aiohttp.ClientSession] = None,
    method: str = "POST",
    retry: bool = True,
) -> Any:
    sess = session or await _get_session()
    url = ENGINE_URL + path
    timeout = aiohttp.ClientTimeout(total=REQUEST_TIMEOUT_S)

    async def _once() -> Any:
        request = sess.get(url, timeout=timeout) if method == "GET" else sess.post(
            url, json=payload, timeout=timeout
        )
        async with request as resp:
            if resp.status != 200:
                body = (await resp.text())[:200]
                raise UpstreamError(f"engine HTTP {resp.status}: {body}")
            return await resp.json()

    attempts = 1 + (RETRIES if retry else 0)
    last: Optional[BaseException] = None
    for _attempt in range(attempts):
        try:
            return await _once()
        except (aiohttp.ClientError, asyncio.TimeoutError) as exc:
            last = exc
    raise UpstreamError(f"engine request failed: {last}")


async def detect(
    text: str, session: Optional[aiohttp.ClientSession] = None
) -> str:
    """Detect ``text``'s language, or ``"unknown"`` -- never a guess.

    A wrong source language poisons every target, so a low-confidence answer
    (``< 0.6``) is reported as unknown rather than rounded to the best guess.
    """
    key = _sha(text)
    cached = _detect_cache.get(key)
    if cached is not None:
        return cached
    try:
        data = await _post("/detect", {"q": text}, session=session)
    except Exception:  # noqa: BLE001 - detection failure is data, not a crash
        return "unknown"
    if not isinstance(data, list) or not data:
        return "unknown"
    try:
        best = max(data, key=lambda item: float(item.get("confidence") or 0))
        confidence = float(best.get("confidence") or 0)
    except (TypeError, ValueError):
        return "unknown"
    if confidence > 1.0:  # engine reports 0-100
        confidence /= 100.0
    code = api_code(str(best.get("language") or ""))
    if confidence < DETECT_CONFIDENCE or code not in ENGINE_LANGUAGES:
        return "unknown"
    _detect_cache.put(key, code)
    return code


def build_result(
    original: str,
    translated: Optional[str],
    source: str,
    target: str,
    cached: bool = False,
    error: Optional[str] = None,
    passthrough: bool = False,
) -> dict[str, Any]:
    """One item of the API response.  ``original`` is never replaced."""
    if passthrough:
        # Nothing was translated, so the target's tier does not apply either.
        quality: Optional[str] = "good"
    elif translated is None:
        quality = None  # a failed item never claims a quality label
    else:
        quality = quality_of_pair(source, target)
    result: dict[str, Any] = {
        "original": original,
        "translated": translated,
        "source": source,
        "target": api_code(target),
        "quality": quality,
        "cached": bool(cached),
    }
    if quality == "degraded":
        result["note"] = DEGRADED_NOTE
    if passthrough:
        result["passthrough"] = True
    if error is not None:
        result["error"] = error
    return result


async def translate(
    text: str,
    source: str = "auto",
    target: str = "en",
    session: Optional[aiohttp.ClientSession] = None,
) -> dict[str, Any]:
    """Translate one text.  Raises ``TranslateError`` subclasses on failure."""
    target = api_code(target)
    if target not in ENGINE_LANGUAGES:
        raise TranslateError(f"unsupported target: {target}")
    if len(text) > MAX_CHARS:
        raise TextTooLong(f"text is {len(text)} characters; max is {MAX_CHARS}")

    source_is_auto = source in ("", "auto", None)
    if not source_is_auto:
        source = api_code(str(source))
        if source not in ENGINE_LANGUAGES:
            raise TranslateError(f"unsupported source: {source}")

    if is_passthrough(text):
        # "gg", "谢谢", emoji-only, URLs and @mentions: nothing to translate and
        # nothing worth an upstream call.  Hand the message back untouched.
        return passthrough_result(text, "unknown" if source_is_auto else source, target)

    # Key on the normalised text and the target only.  Detection is not part of
    # the key: short chat text detects inconsistently, and keying on it split
    # the same sentence into several rows.  An explicitly requested source is
    # part of the question and does stay in the key.
    key = cache_key(text, target, None if source_is_auto else source)
    cached = _cache.get(key)
    if cached is not None:
        hit = dict(cached)
        hit["cached"] = True
        return hit

    # Single-flight: ten viewers seeing the same chat line share one upstream
    # call instead of stampeding the four engine workers.
    pending = _inflight.get(key)
    if pending is not None:
        status, payload = await asyncio.shield(pending)
        if status == "ok":
            return dict(payload)
        raise payload

    if not _breaker.allow():
        raise EngineUnavailable("translation engine is temporarily unavailable")

    # Detection is a separate upstream round trip; it only matters on the miss
    # path, and it must not change the key.
    if source_is_auto:
        resolved = await detect(text, session=session)
        if resolved == "unknown":
            # Short chat often defeats /detect.  Rather than producing nothing,
            # ask the engine once with source="auto" and let it detect; the
            # result is labelled "auto" because we still do not know the source.
            resolved = "auto"
    else:
        resolved = source

    loop = asyncio.get_running_loop()
    future: asyncio.Future = loop.create_future()
    _inflight[key] = future
    try:
        data = await _post(
            "/translate",
            {
                "q": text,
                "source": engine_source_code(resolved),
                "target": target,
                "format": "text",
            },
            session=session,
        )
        if not isinstance(data, dict):
            raise UpstreamError("engine returned an unexpected payload")
        translated = data.get("translatedText", data.get("translated"))
        if not isinstance(translated, str):
            raise UpstreamError("engine returned no translated text")
        translated = reattach_emoji(text, translated)
        _breaker.record_success()
        result = build_result(text, translated, resolved, target, cached=False)
        _cache.put(key, result)
        if not future.done():
            future.set_result(("ok", result))
        return result
    except TranslateError as exc:
        if not isinstance(exc, EngineUnavailable):
            _breaker.record_failure()
        if not future.done():
            future.set_result(("err", exc))
        raise
    except Exception as exc:  # noqa: BLE001 - normalise any transport surprise
        _breaker.record_failure()
        error = UpstreamError(f"engine request failed: {exc}")
        if not future.done():
            future.set_result(("err", error))
        raise error
    finally:
        _inflight.pop(key, None)
