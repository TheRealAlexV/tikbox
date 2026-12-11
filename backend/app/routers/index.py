"""Read-only operator index at ``GET /``.

The public root URL used to answer with FastAPI's default JSON 404, which reads
as a broken deployment. This is the front door instead: what the box is, the
same status ``/healthz`` reports, and a link to every overlay.

No auth, no token, no configuration rendered -- the same posture as the overlay
pages themselves. Nothing here writes, so it is safe to leave unauthenticated.
"""

from __future__ import annotations

import html
import logging
from pathlib import Path

from fastapi import APIRouter, HTTPException, Request, Response
from fastapi.responses import FileResponse, HTMLResponse

from .. import i18n

# Import the modules, not their functions: ``/healthz`` stays the single source
# of truth for version/state/uptime, and the overlay registry stays the single
# source for the link list. A fourteenth overlay shows up here for free.
from . import health, overlay

logger = logging.getLogger("tikbox.index")

router = APIRouter(tags=["index"])

UNAVAILABLE = "unavailable"


def _human_uptime(seconds: float | None) -> str:
    """Render an uptime in human terms: 30910.2 -> '8.6 hours'."""
    try:
        total = max(0.0, float(seconds))  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return UNAVAILABLE
    if total < 60:
        count = int(total)
        return f"{count} second{'' if count == 1 else 's'}"
    for unit, size in (("day", 86400.0), ("hour", 3600.0), ("minute", 60.0)):
        if total >= size:
            value = round(total / size, 1)
            return f"{value:g} {unit if value == 1 else unit + 's'}"
    return UNAVAILABLE  # not reachable: the minute branch covers everything >= 60


async def _status() -> tuple[str, str, str, float | None]:
    """Version, state and human uptime, read through the health route itself.

    A failing status read must never take the front page down: every field
    degrades on its own to a neutral placeholder.
    """
    try:
        payload = await health.healthz()
    except Exception:  # noqa: BLE001 - the index must survive a broken status read
        logger.exception("status read failed while rendering the index page")
        return UNAVAILABLE, UNAVAILABLE, UNAVAILABLE, None

    version = getattr(payload, "version", None)
    state = getattr(payload, "state", None)
    uptime_s = getattr(payload, "uptime_s", None)
    return (
        str(version) if version else UNAVAILABLE,
        str(state) if state else UNAVAILABLE,
        _human_uptime(uptime_s),
        uptime_s,
    )


_STYLE = """
    :root {
      --ink: #17161b;
      --soft: #55525c;
      --paper: #fbfaf7;
      --rule: #dedad2;
      --hover: #f2f0ea;
      --accent: #0b5466;
    }
    * { box-sizing: border-box; }
    html { -webkit-text-size-adjust: 100%; }
    body {
      margin: 0;
      padding: 3rem 1.5rem 4rem;
      background: var(--paper);
      color: var(--ink);
      font-family: ui-sans-serif, -apple-system, "Segoe UI", Roboto, "Helvetica Neue", Arial, sans-serif;
      font-size: 1rem;
      line-height: 1.55;
    }
    main { max-width: 44rem; margin: 0 auto; }
    /* The shared admin nav (frontend/overlays/admin-nav.js) aligns its links to
       this page's own column instead of the window edge. */
    #admin-nav { --an-width: 44rem; }
    h1 {
      margin: 0;
      font-size: clamp(2rem, 6vw, 2.5rem);
      line-height: 1.05;
      letter-spacing: -0.035em;
      font-weight: 650;
    }
    .tagline { margin: 0.65rem 0 0; color: var(--soft); }
    h2 {
      margin: 0;
      font-size: 0.8125rem;
      font-weight: 600;
      letter-spacing: 0.1em;
      text-transform: uppercase;
    }
    .head {
      display: flex;
      align-items: baseline;
      justify-content: space-between;
      gap: 1rem;
      margin: 2.75rem 0 0.55rem;
    }
    .head .meta { font-size: 0.8125rem; color: var(--soft); }
    .head a {
      font-size: 0.8125rem;
      color: var(--accent);
      text-decoration: none;
      border-bottom: 1px solid currentColor;
      padding-bottom: 1px;
    }
    .head a:hover { border-bottom-width: 2px; }
    .head a:focus-visible { outline: 2px solid var(--accent); outline-offset: 2px; }
    .mono {
      font-family: ui-monospace, SFMono-Regular, "SF Mono", Menlo, Consolas, "Liberation Mono", monospace;
    }
    .status {
      margin: 0;
      display: grid;
      grid-template-columns: repeat(3, minmax(0, 1fr));
      border-top: 1px solid var(--rule);
      border-bottom: 1px solid var(--rule);
    }
    .status > div { min-width: 0; padding: 0.8rem 0 0.85rem; }
    .status > div + div { border-left: 1px solid var(--rule); padding-left: 1.15rem; }
    .status dt {
      margin: 0 0 0.2rem;
      font-size: 0.6875rem;
      letter-spacing: 0.09em;
      text-transform: uppercase;
      color: var(--soft);
    }
    .status dd {
      margin: 0;
      font-size: 0.9375rem;
      overflow-wrap: anywhere;
    }
    ul.overlays {
      list-style: none;
      margin: 0;
      padding: 0;
      border-top: 1px solid var(--rule);
    }
    ul.overlays li { border-bottom: 1px solid var(--rule); break-inside: avoid; }
    ul.overlays a {
      display: flex;
      flex-wrap: wrap;
      align-items: baseline;
      justify-content: space-between;
      gap: 0.25rem 0.9rem;
      padding: 0.5rem 0.35rem;
      color: var(--ink);
      text-decoration: none;
    }
    ul.overlays a:hover { background: var(--hover); }
    ul.overlays a:focus-visible { outline: 2px solid var(--accent); outline-offset: -2px; background: var(--hover); }
    .ov { font-size: 0.9375rem; }
    .ov-path { font-size: 0.8125rem; color: var(--soft); }
    footer { margin: 2.25rem 0 0; font-size: 0.8125rem; color: var(--soft); }
    @media (max-width: 34rem) {
      .status { grid-template-columns: 1fr; }
      .status > div + div { border-left: 0; border-top: 1px solid var(--rule); padding-left: 0; }
    }
    @media (min-width: 40rem) {
      ul.overlays { columns: 2; column-gap: 2.5rem; }
    }
    @media (prefers-reduced-motion: no-preference) {
      ul.overlays a { transition: background-color 120ms ease; }
    }
"""


def _escape(value: str) -> str:
    """Escape for HTML text and attribute context.

    Nothing on this page is user input today; the habit is the point, because
    ``version`` and the host-backed status are whatever the backend says.
    """
    return html.escape(value, quote=True)


def _stream_names() -> list[tuple[str, str]]:
    """(id, display_name) for every configured stream, ordered as the API orders them.

    The link list is per stream because the overlay page is where stream scoping
    starts: each link carries ``?stream=<id>`` and the client filters on it. A
    broken or missing DB must never take the front page down, so a failed read
    degrades to no per-stream groups -- the unscoped links above them still work.
    """
    try:
        from ..db import get_connection

        with get_connection() as conn:
            rows = conn.execute(
                "SELECT id, display_name FROM streams ORDER BY sort_order, id"
            ).fetchall()
        return [(str(row["id"]), str(row["display_name"] or row["id"])) for row in rows]
    except Exception:  # noqa: BLE001 - the index must survive a broken stream read
        logger.exception("stream read failed while rendering the index page")
        return []


#: The health route's own words. They are the service's state names, so they
#: are shown in the page language when there is one; an unknown state prints as
#: itself, in the service's own word, rather than as a guess.
STATES = {
    "running": "index.state.running",
    "starting": "index.state.starting",
    "stopped": "index.state.stopped",
    "degraded": "index.state.degraded",
}


def _state_html(state: str) -> str:
    key = STATES.get(str(state).strip().lower())
    if not key:
        return _escape(state)
    return f'<span data-i18n="{key}">{_escape(state)}</span>'


def _render_page(version: str, state: str, uptime: str, streams: list[tuple[str, str]] | None = None,
                 lang: str = i18n.DEFAULT_LANG, uptime_s: float | None = None) -> str:
    names = sorted(overlay.OVERLAY_WIDGETS)
    rows = "\n".join(
        "        <li>"
        f'<a href="/overlays/{_escape(name)}" target="_blank" rel="noopener">'
        f'<span class="mono ov">{_escape(name)}</span>'
        f'<span class="mono ov-path">/overlays/{_escape(name)}</span>'
        "</a></li>"
        for name in names
    )
    count = f"{len(names)} overlays"

    # Per-stream groups, rendered AFTER the unscoped list so every bookmark and
    # every existing OBS source keeps its exact URL and position.
    groups = ""
    for stream_id, display_name in streams or []:
        scoped = "\n".join(
            "        <li>"
            f'<a href="/overlays/{_escape(name)}?stream={_escape(stream_id)}" target="_blank" rel="noopener">'
            f'<span class="mono ov">{_escape(name)}</span>'
            f'<span class="mono ov-path">/overlays/{_escape(name)}?stream={_escape(stream_id)}</span>'
            "</a></li>"
            for name in names
        )
        groups += f"""
  <div class="head">
    <h2 data-i18n="index.stream_head" data-v='{{"name":"{_escape(display_name)}"}}'>Stream: {_escape(display_name)}</h2>
    <span class="meta">{_escape(stream_id)}</span>
  </div>
  <ul class="overlays">
{scoped}
  </ul>
"""

    uptime_key, uptime_n = _uptime_vars(uptime_s)
    uptime_attr = f' data-i18n="{uptime_key}"'
    if uptime_n is not None:
        uptime_attr += " data-n='{\"n\":" + str(uptime_n) + "}'"

    return f"""<!DOCTYPE html>
<html {i18n.html_attrs(lang)}>
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<meta name="color-scheme" content="light">
<title data-i18n="index.title">TikBox</title>
<style>{_STYLE}</style>
{i18n.head(lang)}
</head>
<body>
{i18n.mount()}
<div id="admin-nav"></div>
<main>
  <h1>TikBox</h1>
  <p class="tagline" data-i18n="index.tagline">Live stream control for the TikTok rig.</p>

  <div class="head">
    <h2 data-i18n="index.status">Status</h2>
    <a class="mono" href="/healthz">/healthz</a>
  </div>
  <dl class="status">
    <div><dt data-i18n="index.version">version</dt><dd class="mono">{_escape(version)}</dd></div>
    <div><dt data-i18n="index.state">state</dt><dd class="mono">{_state_html(state)}</dd></div>
    <div><dt data-i18n="index.uptime">uptime</dt><dd id="uptime" class="mono"{uptime_attr}>{_escape(uptime)}</dd></div>
  </dl>

  <div class="head">
    <h2 data-i18n="index.overlays">Overlays</h2>
    <span class="meta" data-i18n="index.overlay_count" data-n='{{"n":{len(names)}}}'>{_escape(count)}</span>
  </div>
  <ul class="overlays">
{rows}
  </ul>
{groups}
  <footer data-i18n="index.footer">Control lives on the Stream Deck. This page is read-only.</footer>
</main>
<script src="/overlays/admin-nav.js" defer></script>
</body>
</html>
"""


@router.get("/", response_class=HTMLResponse, include_in_schema=False)
async def operator_index(request: Request) -> HTMLResponse:
    version, state, uptime, uptime_s = await _status()
    lang = i18n.request_lang(request)
    return HTMLResponse(
        content=_render_page(version, state, uptime, _stream_names(), lang, uptime_s),
        status_code=200,
    )


def _uptime_vars(seconds: float | None) -> tuple[str, float | None]:
    """Which uptime string this is, and the number it wants formatted.

    The text itself stays English in the markup -- nothing on this page depends
    on JavaScript to be readable. These two are the handle the browser needs to
    say the same fact in its own language, with the numeral written the way that
    language writes numerals.
    """
    try:
        total = max(0.0, float(seconds))  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return "index.uptime.none", None
    if total < 60:
        count = int(total)
        return ("index.uptime.one_second" if count == 1 else "index.uptime.seconds"), count
    for unit, size in (("day", 86400.0), ("hour", 3600.0), ("minute", 60.0)):
        if total >= size:
            value = round(total / size, 1)
            return (f"index.uptime.{unit}" if value == 1 else f"index.uptime.{unit}s"), value
    return "index.uptime.none", None


# --------------------------------------------------------------------------
# Locale assets
# --------------------------------------------------------------------------
#
# Served from this router because the overlay router owns a strict allow-list of
# what may leave frontend/overlays/, and nothing serves frontend/ directly --
# there is deliberately no StaticFiles mount. These are read-only, and they are
# the only files the i18n runtime needs.

FRONTEND_DIR = Path(__file__).resolve().parents[3] / "frontend"
LOCALE_TYPES = {"i18n.js": "text/javascript; charset=utf-8", "i18n.css": "text/css; charset=utf-8"}


def _asset(path: Path, media_type: str) -> FileResponse:
    return FileResponse(
        path,
        media_type=media_type,
        headers={"Cache-Control": "no-cache"},  # revalidate: a stale dictionary lies
    )


@router.get("/i18n.js", include_in_schema=False)
async def i18n_script() -> FileResponse:
    return _asset(FRONTEND_DIR / "i18n.js", LOCALE_TYPES["i18n.js"])


@router.get("/i18n.css", include_in_schema=False)
async def i18n_styles() -> FileResponse:
    return _asset(FRONTEND_DIR / "i18n.css", LOCALE_TYPES["i18n.css"])


@router.get("/locales/{code}.json", include_in_schema=False)
async def locale_file(code: str) -> FileResponse:
    """Only the ten codes exist; anything else is a 404, not a path."""
    if code not in i18n.LANGS:
        raise HTTPException(status_code=404, detail="Unknown locale")
    return _asset(i18n.LOCALES_DIR / f"{code}.json", "application/json; charset=utf-8")


@router.get("/favicon.ico", include_in_schema=False)
async def favicon() -> Response:
    """Browsers ask for this unprompted; a bare 204 keeps the log clean."""
    return Response(status_code=204)
