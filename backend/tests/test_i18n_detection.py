"""Language selection for server-rendered pages, and locale file shape.

English is the default whenever nothing asks for another language, including a
client that sends no Accept-Language at all. A request that does ask gets the
page's <html lang/dir> set to match.
"""
import json
import re
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from backend.app.main import app

LOCALES = Path(__file__).resolve().parents[2] / "frontend" / "locales"
CODES = ("zh", "es", "hi", "ar", "pt", "fr", "ru", "de", "ja")

#: Namespaces the settings/index/stream/overlay pages own. The event log keeps
#: its keys in the same files from its own generator and its own lane, so its
#: completeness is checked separately, below.
OWNED = ("ui.", "nav.", "common.", "index.", "login.", "hub.", "set.", "stream.")
FOREIGN = "events."


def _strings(code: str) -> dict:
    return json.loads((LOCALES / f"{code}.json").read_text(encoding="utf-8"))["strings"]


def _html_tag(text: str) -> str:
    match = re.search(r"<html[^>]*>", text)
    assert match, "no <html> tag"
    return match.group(0)


@pytest.fixture
def client():
    with TestClient(app) as c:
        yield c


@pytest.mark.parametrize("path", ["/", "/stream/login"])
def test_no_signal_is_english(client, path):
    tag = _html_tag(client.get(path).text)
    assert 'lang="en"' in tag and 'dir="ltr"' in tag


@pytest.mark.parametrize("path", ["/", "/stream/login"])
def test_english_accept_language_is_english(client, path):
    tag = _html_tag(client.get(path, headers={"Accept-Language": "en-US,en;q=0.9"}).text)
    assert 'lang="en"' in tag and 'dir="ltr"' in tag


@pytest.mark.parametrize("path", ["/", "/stream/login"])
def test_japanese_accept_language_is_japanese(client, path):
    tag = _html_tag(client.get(path, headers={"Accept-Language": "ja"}).text)
    assert 'lang="ja"' in tag and 'dir="ltr"' in tag


@pytest.mark.parametrize("path", ["/", "/stream/login"])
def test_cookie_beats_accept_language_and_arabic_is_rtl(client, path):
    client.cookies.set("tikbox_lang", "ar")
    tag = _html_tag(client.get(path, headers={"Accept-Language": "en"}).text)
    assert 'lang="ar"' in tag and 'dir="rtl"' in tag


def test_unknown_language_falls_back_to_english(client):
    tag = _html_tag(client.get("/", headers={"Accept-Language": "tlh"}).text)
    assert 'lang="en"' in tag


def test_every_locale_file_carries_every_key_these_pages_use():
    owned = {k for k in _strings("en") if k.startswith(OWNED)}
    assert owned, "no owned keys found"
    for code in CODES:
        missing = owned - set(_strings(code))
        assert not missing, f"{code} is missing {sorted(missing)[:5]}"


def test_the_countdown_is_a_translatable_phrase_not_english_words():
    """A wait is carried as its own sentence, so no locale inherits "in 42s".

    The chip's sentence ends in {wait}, and {wait} resolves to set.dur.* in the
    visitor's language; an English fragment inside a Japanese or Arabic chip
    would be a leak the screenshots would not catch on their own.
    """
    en = _strings("en")
    for code in ("en",) + CODES:
        strings = _strings(code)
        assert "{wait}" in strings["set.state.backoff_in"], code
        for unit in ("s", "m", "h", "hm", "now"):
            assert strings[f"set.dur.{unit}"], (code, unit)
        # A duration must not be the English text copied into another language.
        if code != "en":
            assert strings["set.dur.s"] != en["set.dur.s"], code


# ---------------------------------------------------------------- parity
#
# The locale files are shared by every page, so the only useful check is over
# the whole set: `en.json` is the reference, and each locale must carry exactly
# the same keys, with a value of its own rather than the English copied over.
# The reference is read at test time, never listed here, so it cannot drift.

#: Words a language uses exactly as English does. Each entry is a borrowed word
#: or a product name, not an unfinished translation; anything not listed here
#: that still matches English fails `test_no_english_value_is_left_in_a_translation`.
BORROWED = {
    # Names of the product itself.
    "index.title": set(CODES),
    # German keeps these English loanwords: a Stream, its Handle, an Overlay,
    # "live"/"offline", a Budget, and the word Streamer.
    "common.stream": {"de"},
    "common.streams": {"de"},
    "common.stream_only": {"de"},
    "common.handle": {"de"},
    "common.overlay": {"de"},
    "common.live_state": {"de"},
    "index.overlays": {"de"},
    "index.stream_head": {"de"},
    "set.nav.streams": {"de"},
    "set.nav.budget": {"de", "fr"},
    "set.state.live": {"de"},
    "set.state.offline_streamer": {"de", "pt"},
    "hub.live": {"de"},
    "hub.offline": {"de", "pt"},
    "stream.live": {"de"},
    "stream.offline": {"de", "pt"},
    # Spanish says chat as "chat".
    "stream.kind.chat": {"es"},
    # French spells these the same way: "Actions", "Active", "Pages",
    # "Sections", "Session", "version", "minute(s)", and it borrows "Budget".
    "common.actions": {"fr"},
    "nav.label": {"fr"},
    "index.version": {"fr"},
    "index.uptime.minute": {"fr"},
    "index.uptime.minutes": {"fr"},
    "set.nav.sections": {"fr"},
    "set.access.active": {"fr"},
    "set.security.session_row": {"fr"},
    # The event log's own words. A duration and a unit abbreviation are not
    # prose: "24 h", "15 min", "min"/"max" in a field placeholder and the bare
    # unit a timestamp is made of are written the same way in these languages,
    # and inventing a different abbreviation would make the column wider and
    # the page less readable than the word it replaced.
    "events.win_day": {"de", "es", "fr", "pt"},
    "events.range_1h": {"de", "es", "fr", "pt"},
    "events.range_24h": {"de", "es", "fr", "pt"},
    "events.range_7d": {"de", "es", "pt"},
    "events.range_15m": {"de", "es"},
    "events.age_seconds": {"de", "es"},
    "events.age_minutes": {"de", "es"},
    "events.age_hours": {"de", "es"},
    "events.age_days": {"de", "es"},
    "events.ph_min": {"de", "fr"},
    "events.ph_max": {"de", "fr"},
    # "chat" is the word these languages use for the feature itself.
    "events.word_chat": {"es", "fr", "pt"},
    "events.type_chat": {"es", "fr", "pt"},
    "events.word_like": {"fr"},
    "events.word_likes": {"fr"},
    "events.chip_likes": {"fr"},
    "events.fld_likes": {"fr"},
    "events.state_live": {"de"},
    # "Message", "source", "pages", "session" are the same word in French.
    "events.arr_src_message": {"fr"},
    "events.th_source": {"fr"},
    "events.pages": {"fr"},
    "events.win_session": {"fr"},
}


def test_every_locale_carries_exactly_the_english_keys():
    english = set(_strings("en"))
    problems = []
    for code in CODES:
        keys = set(_strings(code))
        missing = english - keys
        extra = keys - english
        if missing:
            problems.append(f"{code} missing {len(missing)}: {sorted(missing)[:3]}")
        if extra:
            problems.append(f"{code} extra {len(extra)}: {sorted(extra)[:3]}")
    assert not problems, "; ".join(problems)


def test_no_locale_carries_a_key_english_does_not_have():
    """An orphan is a rename that only half landed.

    This is the check that would have caught a key dropped from the table while
    the file kept it: the page asks for the new name, the file still answers to
    the old one, and both look fine on their own.
    """
    english = set(_strings("en"))
    problems = []
    for code in CODES:
        extra = sorted(set(_strings(code)) - english)
        if extra:
            problems.append(f"{code}: {extra[:5]}")
    assert not problems, "; ".join(problems)


def test_no_english_value_is_left_in_a_translation():
    """A translated locale must not ship the English sentence unchanged.

    A missing key leaves the English markup in place, which is honest; a key
    that is present and holds English text is a translation nobody did, and it
    reads as finished. Words a language genuinely shares with English are in
    BORROWED, one by one, so a new one has to be justified before it passes.
    """
    english = _strings("en")
    problems = []
    for code in CODES:
        strings = _strings(code)
        for key, value in strings.items():
            if value != english.get(key):
                continue
            if code in BORROWED.get(key, set()):
                continue
            problems.append(f"{code}:{key} = {value!r}")
    assert not problems, f"{len(problems)} untranslated: {problems[:8]}"


# ------------------------------------------------------------- dead keys
#
# The parity tests above catch a locale key English lacks. Nothing caught the
# other direction: an English key no page asks for. That is how
# `set.streams.shared_key` and `set.dialog.changes_note` survived long enough to
# be re-added by a careless merge -- a key with no reader looks exactly like a
# key with one until someone greps.

ROOT = Path(__file__).resolve().parents[2]
SOURCES = (
    *ROOT.glob("frontend/**/*.html"),
    *ROOT.glob("frontend/**/*.js"),
    *ROOT.glob("frontend/**/*.mjs"),
    *ROOT.glob("backend/app/**/*.py"),
)

#: A key written anywhere in the source, with or without quotes around it.
#: Not anchored to quotes, because a template escapes them: the settings page
#: writes `data-i18n=\"set.access.none_yet\"` inside a Python string.
_KEY_LITERAL = re.compile(r"(?<![\w.])([a-z][a-z0-9_]*(?:\.[a-z0-9_]+)+)(?![\w])")
#: Keys the page builds at runtime, where the source only holds the prefix.
#: Named one by one, each with the code that builds it, so "dynamic" is a claim
#: that can be checked rather than a way to excuse a dead key. The test below
#: also requires the prefix to still be written in the source it names.
DYNAMIC_PREFIXES = {
    "events.c.": ("frontend/events.html",
                  "count()/noun() build events.c.<noun> and events.c.<noun>_many "
                  "from the English noun the caller passes"),
    "events.conn_": ("frontend/events.html",
                     "setConn() turns the socket state into events.conn_<state>"),
    "events.range_": ("frontend/events.html",
                      "buildBar() labels each time-range button events.range_<id>"),
    "events.word_": ("frontend/events.html",
                     "the type toggles and chips use events.word_<type>"),
    "index.uptime.": ("backend/app/routers/index.py",
                      "the uptime phrase picks index.uptime.<unit> or <unit>s"),
    "stream.kind.": ("frontend/stream.html",
                     "each feed row's type is labelled stream.kind.<type>"),
}

#: English keys that no page asks for today. Each is owned by a page outside the
#: event log, and each is reported rather than deleted, because that page's lane
#: is still moving and a key deleted under it is a second bug. The set is exact:
#: a new unused key fails this test, and so does an entry that starts being used
#: (the key stops appearing here and the assertion below notices).
KNOWN_UNUSED = {
    "common.saving": "settings wrote 'Saving...' as a literal in its own script",
    "common.stream_only": "settings/index stream labels are built in Python",
    "stream.loading": "stream page uses stream.loading_more",
    "stream.someone": "no reference in any committed revision of stream.html",
    "stream.title": "stream page titles itself with stream.title_page",
    "stream.window": "no reference in any committed revision of stream.html",
}


def _referenced_keys() -> set[str]:
    found: set[str] = set()
    for path in SOURCES:
        found.update(_KEY_LITERAL.findall(path.read_text(encoding="utf-8", errors="ignore")))
    return found


def test_every_english_key_is_referenced():
    """No key in en.json may be one nothing asks for.

    A key survives every other check in this file while nothing reads it: the
    file is complete, the parity holds, and the string is still dead weight that
    the next translator pays for in nine languages.
    """
    english = set(_strings("en"))
    literals = _referenced_keys()

    # An allowlisted prefix must still be built where it says it is, or the
    # entry is a free pass for whatever happens to share the prefix.
    gone = [
        prefix for prefix, (where, _why) in DYNAMIC_PREFIXES.items()
        if prefix not in (ROOT / where).read_text(encoding="utf-8")
        and prefix.rstrip(".") + "." not in (ROOT / where).read_text(encoding="utf-8")
    ]
    assert not gone, f"DYNAMIC_PREFIXES names a prefix its file no longer builds: {gone}"

    unused = {
        key for key in english
        if key not in literals
        and not any(key.startswith(prefix) for prefix in DYNAMIC_PREFIXES)
    }
    unexpected = sorted(unused - set(KNOWN_UNUSED))
    stale = sorted(set(KNOWN_UNUSED) - unused)
    assert not unexpected, (
        f"{len(unexpected)} English keys nothing asks for: {unexpected[:8]}"
    )
    assert not stale, (
        "KNOWN_UNUSED lists keys that are now referenced or gone: " + str(stale[:8])
    )
