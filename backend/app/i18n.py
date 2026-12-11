"""Locale plumbing for the pages TikBox renders itself.

One dictionary set, two consumers: this module (the boot payload each page
carries, plus the ``lang``/``dir`` attributes) and ``frontend/i18n.js`` (the
toggle, the attribute pass, and every ``Intl`` format). The only place a UI
string is written is ``frontend/locales/<code>.json``; nothing here is
machine-translated at runtime, and a key missing from a locale falls back to
English rather than to a raw key.

Detection order is fixed and never guesses:

1. an explicit choice -- the ``tikbox_lang`` cookie the toggle writes
   (not HttpOnly, so the page can write it and the server can read it);
2. the request's ``Accept-Language``;
3. English.

The client address is deliberately not consulted: an IP is not a language, and
a wrong guess is worse than a neutral default the visitor can change in one
click.

The locale files are read on demand (they are small, and reading them per
request keeps an edit visible without a restart).
"""

from __future__ import annotations

import html
import json
import re
from pathlib import Path

LANGS: tuple[str, ...] = ("en", "zh", "es", "hi", "ar", "pt", "fr", "ru", "de", "ja")

#: Native names, as the picker shows them. Never translated.
NATIVE: dict[str, str] = {
    "en": "English",
    "zh": "中文",
    "es": "Español",
    "hi": "हिन्दी",
    "ar": "العربية",
    "pt": "Português",
    "fr": "Français",
    "ru": "Русский",
    "de": "Deutsch",
    "ja": "日本語",
}

RTL: frozenset[str] = frozenset({"ar"})

#: What goes in the ``lang`` attribute. ``zh`` is Simplified Chinese, and the
#: script subtag is what lets a reader's font fall back correctly.
HTML_TAG: dict[str, str] = {"zh": "zh-Hans"}

COOKIE_NAME = "tikbox_lang"
DEFAULT_LANG = "en"

LOCALES_DIR = Path(__file__).resolve().parents[2] / "frontend" / "locales"


# --------------------------------------------------------------------------
# Loading
# --------------------------------------------------------------------------


def _read(code: str) -> dict:
    try:
        raw = (LOCALES_DIR / f"{code}.json").read_text(encoding="utf-8")
        data = json.loads(raw)
    except (OSError, ValueError):
        return {}
    strings = data.get("strings")
    return strings if isinstance(strings, dict) else {}


def load(code: str) -> dict:
    """The dictionary for ``code`` with English underneath it.

    Merging here rather than in the browser means a locale file only has to
    carry what it translates: an incomplete file degrades to English one string
    at a time, which is the failure mode that looks like a page, not a bug.
    """
    code = normalize(code) or DEFAULT_LANG
    base = _read(DEFAULT_LANG)
    if code == DEFAULT_LANG:
        return base
    merged = dict(base)
    merged.update(_read(code))
    return merged


def entry(code: str) -> dict:
    """The whole locale file: metadata plus strings."""
    try:
        data = json.loads((LOCALES_DIR / f"{code}.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        data = {}
    if not isinstance(data, dict):
        data = {}
    data.setdefault("lang", code)
    data.setdefault("name", NATIVE.get(code, code))
    data.setdefault("dir", dir_for(code))
    if not isinstance(data.get("strings"), dict):
        data["strings"] = {}
    return data


# --------------------------------------------------------------------------
# Resolution
# --------------------------------------------------------------------------


def normalize(raw: str | None) -> str | None:
    """``de-DE`` -> ``de``, ``zh_CN`` -> ``zh``; unknown -> None."""
    if not raw:
        return None
    value = raw.strip().lower().replace("_", "-")
    if not value:
        return None
    head = value.split("-")[0]
    if head in LANGS:
        return head
    # A few common aliases that are not the bare primary subtag.
    aliases = {"iw": "he", "in": "id", "cmn": "zh", "zho": "zh"}
    return aliases.get(head) if aliases.get(head) in LANGS else None


def from_accept_language(header: str | None) -> str | None:
    """First supported language in q-order, else None.

    A malformed header is ignored field by field: one bad entry must not throw
    away the rest of the list.
    """
    if not header:
        return None
    parsed: list[tuple[float, int, str]] = []
    for index, part in enumerate(header.split(",")):
        fields = part.split(";")
        tag = fields[0].strip()
        quality = 1.0
        for field in fields[1:]:
            field = field.strip()
            if field.startswith("q="):
                try:
                    quality = float(field[2:])
                except ValueError:
                    quality = 0.0
        if quality <= 0:
            continue
        parsed.append((-quality, index, tag))
    for _, _, tag in sorted(parsed):
        code = normalize(tag)
        if code:
            return code
    return None


def resolve(cookie_value: str | None, accept_language: str | None) -> str:
    """Explicit choice, then the browser's header, then English."""
    return normalize(cookie_value) or from_accept_language(accept_language) or DEFAULT_LANG


def request_lang(request) -> str:
    return resolve(request.cookies.get(COOKIE_NAME), request.headers.get("accept-language"))


# --------------------------------------------------------------------------
# Presentation
# --------------------------------------------------------------------------


_PLACEHOLDER = re.compile(r"\{(\w+)\}")


def tr(key: str, lang: str = DEFAULT_LANG, **values: object) -> str:
    """One string in one language, with ``{name}`` placeholders filled in.

    A key that is missing from a locale, or from English, comes back as the key
    itself -- which is a bug that shows up in a test, not a page that renders
    ``settings.streams.h2`` to an operator. Callers that have an English
    sentence to fall back on pass it as the value of ``text``.
    """
    strings = load(lang)
    text = strings.get(key)
    if text is None:
        text = values.pop("text", None)
    if text is None:
        return key
    text = str(text)
    if not values:
        return text

    def swap(match: re.Match) -> str:
        name = match.group(1)
        return str(values[name]) if name in values else match.group(0)

    return _PLACEHOLDER.sub(swap, text)


def dir_for(code: str) -> str:
    return "rtl" if code in RTL else "ltr"


def html_lang(code: str) -> str:
    return HTML_TAG.get(code, code)


def html_attrs(code: str) -> str:
    """``lang="ar" dir="rtl"`` -- the two attributes the layout hangs off."""
    return f'lang="{html.escape(html_lang(code), quote=True)}" dir="{dir_for(code)}"'


def payload(code: str) -> dict:
    """What the browser needs to render the page without another request."""
    code = normalize(code) or DEFAULT_LANG
    # English is the markup itself, so its dictionary is not inlined: a page
    # that already reads in English does not need five kilobytes of it, and a
    # page whose visible text is English should not carry a second copy of it
    # in <head> either. The runtime fetches en.json only when the visitor
    # switches to a language, or when the page is static and has no payload.
    return {
        "lang": code,
        "dir": dir_for(code),
        "tag": html_lang(code),
        "dict": load(code) if code != DEFAULT_LANG else {},
    }


def boot_script(code: str) -> str:
    """The inline payload. Escaped so a translation can never break the script."""
    data = json.dumps(payload(code), ensure_ascii=False)
    data = data.replace("</", "<\\/").replace("<!--", "<\\!--")
    hold = ""
    if normalize(code) not in (None, DEFAULT_LANG):
        # Parsed before <body> exists, so a translated page never paints in
        # English first and flips. i18n.js and a timeout both release it.
        hold = 'document.documentElement.classList.add("i18n-pending");'
    return f'<script>window.__TIKBOX_I18N__={data};{hold}</script>'


def head(code: str) -> str:
    """Everything a page needs in ``<head>``: styles, payload, runtime.

    The runtime is a plain blocking script on purpose -- it has to be able to
    translate before the first paint, and it is a few kilobytes from the same
    origin.
    """
    return (
        '<link rel="stylesheet" href="/i18n.css">\n'
        "<noscript><style>html.i18n-pending body{visibility:visible}</style></noscript>\n"
        f"{boot_script(code)}\n"
        '<script src="/i18n.js"></script>'
    )


def mount() -> str:
    """The corner the toggle is drawn into. Fixed to the viewport by i18n.css."""
    return '<div class="lang-switch" data-lang-switch></div>'
