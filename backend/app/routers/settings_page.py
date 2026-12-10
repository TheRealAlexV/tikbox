"""The operator settings page rendered at ``GET /settings``.

Rendering lives here, apart from ``settings.py`` (session minting) so the auth
handoff stays small enough to audit in one screen.

Data comes from three places, all read-only from this page:

* ``streams`` table via ``db.get_connection`` -- the rows CRUD operates on.
* ``routers.ingest.stream_status`` -- the last frame the daemon reported. An
  absent report is normal and says so, rather than pretending the stream is
  down.
* ``gamification.points_manager`` -- the live economy constants, read off the
  object so this page cannot drift from the code that spends them.

Nothing here writes. Every mutation the page offers goes through
``/api/streams`` and therefore through ``require_operator`` + the CSRF
double-submit check.
"""

from __future__ import annotations

import html
import json
import logging
import os
import time
from contextlib import closing
from datetime import datetime, timezone
from typing import Any, Iterable

from .. import config
from ..db import get_connection
from . import overlay
from .ingest import stream_status

logger = logging.getLogger("tikbox.settings.page")

#: Fallback matches ingest/src/attempt_budget.js DEFAULT_CAP. The daemon reads
#: TIKBOX_ATTEMPT_CAP; when the backend is given the same value the meter is
#: exact, otherwise it is a labelled default rather than a guess.
DEFAULT_ATTEMPT_CAP = 1200
NEAR_CAP_RATIO = 0.8

#: State -> (visible label, tone). Tone is a colour *plus* a dot and the label
#: text, so colour is never the only carrier.
STATE_LABELS = {
    "connected": ("Live", "ok"),
    "connecting": ("Connecting", "wait"),
    "backoff": ("Retrying", "warn"),
    # An absorbed library throw: the ingest daemon caught it and kept the
    # connection, so this is a report, not an outage. The copy must not read
    # as "down" — nothing was torn down or reconnected.
    "suspect": ("Suspect (absorbed library error, connection kept)", "warn"),
    "budget_exhausted": ("Budget spent", "bad"),
    "stopped": ("Stopped", "off"),
    "unknown": ("No report yet", "off"),
}

TONE_CLASS = {"ok": "ok", "wait": "wait", "warn": "warn", "bad": "bad", "off": "off"}


# --------------------------------------------------------------------------
# Data
# --------------------------------------------------------------------------

def _esc(value: Any) -> str:
    return html.escape("" if value is None else str(value), quote=True)


def attempt_cap() -> tuple[int, bool]:
    """(cap, from_env). A bad value falls back to the daemon default."""
    raw = (os.getenv("TIKBOX_ATTEMPT_CAP") or "").strip()
    if not raw:
        return DEFAULT_ATTEMPT_CAP, False
    try:
        value = int(raw)
    except ValueError:
        return DEFAULT_ATTEMPT_CAP, False
    return (value if value > 0 else DEFAULT_ATTEMPT_CAP), value > 0


def stream_rows() -> tuple[list[dict], str | None]:
    """Rows plus the last status frame. Returns (rows, error_text)."""
    try:
        with closing(get_connection()) as conn:
            raw = conn.execute(
                "SELECT id, display_name, streamer_handle, enabled, euler_api_key, "
                "sort_order, updated_at FROM streams ORDER BY sort_order, id"
            ).fetchall()
    except Exception as exc:  # noqa: BLE001 - the page must render a stated error
        logger.exception("settings page: could not read streams")
        return [], f"{exc.__class__.__name__}: {exc}"

    rows = []
    for row in raw:
        key = row["euler_api_key"] or ""
        status = stream_status.snapshot_one(row["id"])
        rows.append(
            {
                "id": row["id"],
                "display_name": row["display_name"],
                "streamer_handle": row["streamer_handle"],
                "enabled": bool(row["enabled"]),
                "has_key": bool(key),
                "key_last4": key[-4:] if key else None,
                "sort_order": row["sort_order"],
                "updated_at": row["updated_at"],
                "status": {
                    "state": status.get("state") or "unknown",
                    "last_event_at": status.get("last_event_at"),
                    "last_error": status.get("last_error"),
                    "attempts_used_today": status.get("attempts_used_today"),
                },
            }
        )
    return rows, None


def economy_rows() -> list[tuple[str, str]]:
    """(label, value) read off the live PointsManager instance.

    Attributes are looked up defensively: the economy is being migrated in a
    parallel change, and a missing attribute must hide one row, not break the
    page.
    """
    rows: list[tuple[str, str]] = []
    try:
        from ..gamification import points_manager
    except Exception:  # noqa: BLE001
        logger.exception("settings page: could not import points_manager")
        return rows
    for attribute, label, unit in (
        ("points_per_chat", "Chat message", "points"),
        ("points_per_watch_interval", "Watch interval", "points"),
        ("diamond_multiplier", "Gift diamond", "points per diamond"),
    ):
        value = getattr(points_manager, attribute, None)
        if isinstance(value, (int, float)) and not isinstance(value, bool):
            rows.append((label, f"{value:g} {unit}"))
    return rows


def _iso(ts: Any) -> str:
    if not isinstance(ts, (int, float)):
        return ""
    return datetime.fromtimestamp(float(ts), tz=timezone.utc).strftime("%Y-%m-%d %H:%M:%SZ")


def _age(ts: Any, now: float) -> str:
    if not isinstance(ts, (int, float)):
        return "never"
    seconds = max(0, int(now - float(ts)))
    if seconds < 10:
        return "just now"
    if seconds < 60:
        return f"{seconds}s ago"
    if seconds < 3600:
        return f"{seconds // 60}m ago"
    if seconds < 86400:
        hours, minutes = divmod(seconds // 60, 60)
        return f"{hours}h {minutes}m ago" if minutes else f"{hours}h ago"
    days = seconds // 86400
    return f"{days}d ago"


def _live(stream: dict) -> tuple[str, str]:
    """Visible state text and tone for one stream."""
    if not stream["enabled"]:
        return "Disabled", "off"
    state = (stream["status"].get("state") or "unknown").lower()
    return STATE_LABELS.get(state, (state.replace("_", " ").capitalize() or "Unknown", "off"))


def budget_view(used: Any, cap: int) -> dict:
    """One budget sentence, computed once, shared by HTML and JSON."""
    if not isinstance(used, int):
        return {
            "used": None,
            "cap": cap,
            "pct": None,
            "tone": "off",
            "note": "Not reported yet. The daemon sends its count with each status frame.",
            "chip": "Unknown",
        }
    pct = min(100, int(round((used / cap) * 100))) if cap else 100
    if used >= cap:
        return {
            "used": used,
            "cap": cap,
            "pct": pct,
            "tone": "bad",
            "note": (
                "At the cap. New connect attempts are refused until the oldest "
                "attempt leaves the 24 hour window."
            ),
            "chip": "At cap",
        }
    if (used / cap) >= NEAR_CAP_RATIO:
        return {
            "used": used,
            "cap": cap,
            "pct": pct,
            "tone": "warn",
            "note": f"Near the cap at {pct}%. Another failed reconnect will spend the rest.",
            "chip": "Near cap",
        }
    return {
        "used": used,
        "cap": cap,
        "pct": pct,
        "tone": "ok",
        "note": f"{pct}% of the rolling 24 hour cap.",
        "chip": "Within cap",
    }


def status_payload(rows: list[dict], now: float) -> dict:
    """The JSON the browser polls. Same shape the page renders from."""
    cap, from_env = attempt_cap()
    return {
        "server_time": now,
        "budget": {"cap": cap, "from_env": from_env, "near_ratio": NEAR_CAP_RATIO},
        "streams": [
            {
                "id": s["id"],
                "display_name": s["display_name"],
                "streamer_handle": s["streamer_handle"],
                "enabled": s["enabled"],
                "has_key": s["has_key"],
                "key_last4": s["key_last4"],
                "sort_order": s["sort_order"],
                "live": _live(s)[0],
                "tone": _live(s)[1],
                "last_event_at": s["status"].get("last_event_at"),
                "last_event_iso": _iso(s["status"].get("last_event_at")),
                "last_event_age": _age(s["status"].get("last_event_at"), now),
                "last_error": s["status"].get("last_error"),
                "budget": budget_view(s["status"].get("attempts_used_today"), cap),
                "overlay_path": _overlay_path(s["id"]),
            }
            for s in rows
        ],
    }


# --------------------------------------------------------------------------
# Fragments
# --------------------------------------------------------------------------

def _chip(label: str, tone: str) -> str:
    return (
        f'<span class="chip {TONE_CLASS.get(tone, "off")}">'
        f'<span class="dot" aria-hidden="true"></span>{_esc(label)}</span>'
    )


def _key_cell(stream: dict) -> str:
    if stream["has_key"]:
        return (
            '<span class="key" title="Last four characters of this stream\'s own key">'
            f'<span aria-hidden="true">&bull;&bull;&bull;&bull;</span>'
            f'<code>{_esc(stream["key_last4"])}</code></span>'
        )
    return (
        '<span class="muted" title="No per-stream key: the daemon falls back to '
        'the shared EULER_API_KEY">shared key</span>'
    )


def _sanitize_error(error: Any) -> str:
    """Extract a safe, non-empty, single-line error message for operator diagnosis.

    Strips control characters / newlines and bounds length so an unhandled
    exception traceback does not flood the UI or leak sensitive internals,
    while still giving the operator actionable diagnosis text.
    """
    if not error:
        return ""
    text = str(error).strip()
    # If it looks like a multiline traceback, keep the summary / final line
    lines = [line.strip() for line in text.splitlines() if line.strip()]
    if not lines:
        return ""
    summary = lines[-1] if len(lines) > 1 and lines[0].startswith("Traceback") else lines[0]
    return summary[:200]


def _error_cell(stream: dict) -> str:
    raw_error = stream["status"].get("last_error")
    if not raw_error:
        return '<span class="muted">none</span>'
    text = _sanitize_error(raw_error)
    if not text:
        return '<span class="muted">none</span>'
    short = text if len(text) <= 60 else text[:57] + "..."
    return f'<span class="errtext" title="{_esc(text)}">{_esc(short)}</span>'


def _overlay_path(stream_id: str) -> str:
    return f"/overlays/hud?stream={stream_id}"


def _stream_row(stream: dict, now: float) -> str:
    sid = stream["id"]
    label, tone = _live(stream)
    enabled_checked = ' aria-checked="true"' if stream["enabled"] else ' aria-checked="false"'
    enabled_text = "On" if stream["enabled"] else "Off"
    is_default = sid == "default"

    delete_control = (
        '<button type="button" class="btn btn-quiet" disabled '
        'title="default cannot be deleted: it is the fallback for every event '
        'without a stream id">Delete</button>'
        if is_default
        else (
            '<button type="button" class="btn btn-quiet" data-delete-stream="'
            f'{_esc(sid)}">Delete</button>'
        )
    )

    return f"""      <tr data-stream-row="{_esc(sid)}">
        <th scope="row" data-label="Stream"><span class="sname">{_esc(stream["display_name"])}</span><code class="sid">{_esc(sid)}</code></th>
        <td data-label="Handle"><code>@{_esc(stream["streamer_handle"])}</code></td>
        <td data-label="Enabled"><button type="button" class="switch" role="switch"{enabled_checked} data-toggle-stream="{_esc(sid)}" aria-label="Stream {_esc(sid)} enabled">{enabled_text}</button></td>
        <td data-label="Key">{_key_cell(stream)}</td>
        <td data-label="Live"><span class="js-live">{_chip(label, tone)}</span></td>
        <td data-label="Last event"><span class="js-event" title="{_esc(_iso(stream["status"].get("last_event_at")))}">{_esc(_age(stream["status"].get("last_event_at"), now))}</span></td>
        <td data-label="Last error" data-wide><span class="js-error">{_error_cell(stream)}</span></td>
        <td data-label="Overlay"><div class="copycell"><button type="button" class="btn btn-quiet" data-copy="{_esc(_overlay_path(sid))}" aria-label="Copy HUD overlay URL for {_esc(stream["display_name"])}">Copy</button><code class="ovpath">{_esc(_overlay_path(sid))}</code></div></td>
        <td data-label="Actions"><div class="actions"><button type="button" class="btn btn-quiet" data-edit-stream="{_esc(sid)}">Edit</button>{delete_control}</div></td>
      </tr>"""


def _streams_section(rows: list[dict], error: str | None, now: float, max_streams: int) -> str:
    if error:
        body = (
            '      <tr class="empty"><td colspan="9">'
            f'<strong>Stream data could not be read.</strong> '
            f'<span class="muted">{_esc(error)}</span> '
            '<button type="button" class="btn btn-quiet" data-reload>Try again</button>'
            "</td></tr>"
        )
    elif not rows:
        body = (
            '      <tr class="empty"><td colspan="9">'
            "<strong>No streams in the database.</strong> "
            "<span class=\"muted\">The default stream is seeded on startup. If this stays "
            "empty after a restart, the database did not initialise.</span>"
            "</td></tr>"
        )
    else:
        body = "\n".join(_stream_row(s, now) for s in rows)

    at_limit = len(rows) >= max_streams
    add_disabled = " disabled" if at_limit else ""
    add_note = (
        f'<span class="muted">Stream limit reached ({len(rows)} of {max_streams}). '
        "Delete one or raise TIKBOX_MAX_STREAMS.</span>"
        if at_limit
        else f'<span class="muted">{len(rows)} of {max_streams} streams used (TIKBOX_MAX_STREAMS).</span>'
    )

    return f"""  <section id="streams" aria-labelledby="streams-h">
    <div class="sechead">
      <p class="kicker"><span aria-hidden="true">01</span> Streams</p>
      <h2 id="streams-h">Rooms this box connects to</h2>
    </div>
    <p class="lede">One row per TikTok room. <code>default</code> receives every event that arrives without a stream id, so it exists on every box and cannot be deleted.</p>
    <div id="stream-alert" class="alert" role="alert" hidden></div>
    <div class="row tools">
      <button type="button" class="btn btn-primary" data-add-stream{add_disabled}>Add stream</button>
      {add_note}
      <button type="button" class="btn btn-quiet" data-reload>Reload page</button>
    </div>
    <div class="table-wrap">
      <table class="streams">
        <caption class="visually-hidden">Streams, their live state and their overlay URLs</caption>
        <thead>
          <tr><th scope="col">Stream</th><th scope="col">Handle</th><th scope="col">Enabled</th><th scope="col">Key</th><th scope="col">Live</th><th scope="col">Last event</th><th scope="col">Last error</th><th scope="col">Overlay</th><th scope="col">Actions</th></tr>
        </thead>
        <tbody id="stream-body">
{body}
        </tbody>
      </table>
    </div>
  </section>"""


def _copy_chip(path: str, widget: str, context: str) -> str:
    return (
        f'<button type="button" class="link-chip" data-copy="{_esc(path)}" '
        f'aria-label="Copy {_esc(widget)} URL{_esc(context)}" '
        f'title="{_esc(path)}"><span class="wname">{_esc(widget)}</span></button>'
    )


def _delivery_group(title: str, sub: str, prefix: str, disabled: bool = False) -> str:
    chips = "\n".join(
        _copy_chip(f"/overlays/{widget}{prefix}", widget, " for " + title)
        for widget in sorted(overlay.OVERLAY_WIDGETS)
    )
    all_paths = "\n".join(f"/overlays/{w}{prefix}" for w in sorted(overlay.OVERLAY_WIDGETS))
    state = " " + _chip("Disabled", "off") if disabled else ""
    return f"""      <div class="group">
        <h3>{_esc(title)} <code>{_esc(sub)}</code>{state}</h3>
        <div class="chips">
{chips}
          <button type="button" class="link-chip all" data-copy-lines="{_esc(all_paths)}" data-copy-label="{_esc(title)}" aria-label="Copy all {_esc(title)} overlay URLs, one per line">Copy all</button>
        </div>
      </div>"""


def _delivery_section(rows: list[dict]) -> str:
    groups = [
        _delivery_group(
            stream["display_name"],
            stream["id"],
            "?stream=" + stream["id"],
            disabled=not stream["enabled"],
        )
        for stream in rows
    ]
    groups.append(_delivery_group("Unscoped", "no stream parameter", ""))

    empty = (
        '<p class="muted">No streams to scope links to yet.</p>' if not rows else ""
    )
    return f"""  <section id="delivery" aria-labelledby="delivery-h">
    <div class="sechead">
      <p class="kicker"><span aria-hidden="true">02</span> Delivery</p>
      <h2 id="delivery-h">Overlay links for OBS</h2>
    </div>
    <p class="lede">One click copies a full URL built from this page's origin, <code id="origin"></code>. Paste it into an OBS browser source. Scoped links carry <code>?stream=</code>; the unscoped links behave exactly as they always have.</p>
{empty}
{chr(10).join(groups)}
  </section>"""


def _budget_row(stream: dict, cap: int) -> str:
    view = budget_view(stream["status"].get("attempts_used_today"), cap)
    name = f'{_esc(stream["display_name"])} <code>{_esc(stream["id"])}</code>'
    if view["used"] is None:
        return (
            f'      <tr data-budget-row="{_esc(stream["id"])}"><th scope="row" data-label="Stream">{name}</th>'
            '<td data-label="Attempts today"><span class="muted js-budget-note">'
            f'{_esc(view["note"])}</span></td>'
            '<td data-label="Against cap"><span class="js-budget-chip">'
            + _chip(view["chip"], view["tone"])
            + "</span></td></tr>"
        )
    return f"""      <tr data-budget-row="{_esc(stream["id"])}">
        <th scope="row" data-label="Stream">{name}</th>
        <td data-label="Attempts today">
          <span class="js-budget-text"><strong>{view["used"]}</strong> of {view["cap"]}</span>
          <div class="meter {view["tone"]}" role="img" aria-label="{view["used"]} of {view["cap"]} connect attempts used today, {view["pct"]} percent"><span style="width:{view["pct"]}%"></span></div>
          <p class="meter-note js-budget-note">{_esc(view["note"])}</p>
        </td>
        <td data-label="Against cap"><span class="js-budget-chip">{_chip(view["chip"], view["tone"])}</span></td>
      </tr>"""


def _budget_section(rows: list[dict], cap: int, from_env: bool) -> str:
    source = (
        "TIKBOX_ATTEMPT_CAP as this backend sees it"
        if from_env
        else "the daemon default; set TIKBOX_ATTEMPT_CAP to move it"
    )
    body = (
        "\n".join(_budget_row(s, cap) for s in rows)
        if rows
        else '<tr class="empty"><td colspan="3">No streams, so no attempts to count.</td></tr>'
    )
    return f"""  <section id="budget" aria-labelledby="budget-h">
    <div class="sechead">
      <p class="kicker"><span aria-hidden="true">03</span> Budget</p>
      <h2 id="budget-h">Connect attempts against the daily cap</h2>
    </div>
    <p class="lede">Euler's free tier allows 1,500 sign requests a day. The ingest daemon spends its own budget below that and stops connecting when it runs out, so an exhausted budget looks like a dead stream unless it is shown. Cap: <strong>{cap}</strong> per rolling 24 hours, from {_esc(source)}.</p>
    <div class="table-wrap">
      <table class="stack">
        <caption class="visually-hidden">Connect attempts today per stream</caption>
        <thead><tr><th scope="col">Stream</th><th scope="col">Attempts today</th><th scope="col">Against cap</th></tr></thead>
        <tbody>
{body}
        </tbody>
      </table>
    </div>
  </section>"""


def _economy_section() -> str:
    rows = economy_rows()
    if rows:
        body = "\n".join(
            f'        <tr><th scope="row">{_esc(label)}</th><td><code>{_esc(value)}</code></td></tr>'
            for label, value in rows
        )
        table = f"""    <div class="table-wrap">
      <table class="stack narrow">
        <thead><tr><th scope="col">Activity</th><th scope="col">Value</th></tr></thead>
        <tbody>
{body}
        </tbody>
      </table>
    </div>"""
    else:
        table = (
            '<p class="muted">The points manager did not expose its constants, so there is '
            "nothing to show. That usually means the economy module is mid-change.</p>"
        )
    return f"""  <section id="economy" aria-labelledby="economy-h">
    <div class="sechead">
      <p class="kicker"><span aria-hidden="true">04</span> Economy</p>
      <h2 id="economy-h">Code constants, not settings</h2>
    </div>
    <p class="lede">These values come from <code>backend/app/gamification.py</code> and are read live from the running points manager. Changing one needs a code change and a restart, so this page shows them and offers no editor.</p>
{table}
  </section>"""


def _security_section(request, session: dict) -> str:
    owner = (config.TIKBOX_OWNER_EMAIL or "").strip()
    secret_set = bool(config.TIKBOX_SESSION_SECRET)
    header_raw = request.headers.get("x-auth-request-email")
    header = (header_raw or "").strip()

    if header and owner and header.lower() == owner.lower():
        header_cell = _chip("Arriving", "ok") + f' <span class="muted">as {_esc(header)}</span>'
    elif header:
        header_cell = _chip("Present, not the owner", "warn") + f' <span class="muted">{_esc(header)}</span>'
    else:
        header_cell = _chip("Not on this request", "off") + (
            ' <span class="muted">opened with an existing session cookie; the edge '
            "proxy adds it on a fresh sign-in</span>"
        )

    csrf_present = bool(request.cookies.get("tikbox_csrf"))
    if csrf_present:
        csrf_cell = _chip("Present", "ok")
        csrf_note = "checked against this request's cookies"
    else:
        csrf_cell = _chip("Issued now", "ok")
        csrf_note = (
            "set by this page load; the browser checks it again after rendering "
            "and reports here if it did not keep it"
        )

    rows = [
        (
            "Owner email",
            (_chip("Configured", "ok") + f' <span class="muted">as {_esc(owner)}</span>')
            if owner
            else _chip("Not configured", "bad")
            + ' <span class="muted">no account can sign in</span>',
        ),
        (
            "Session secret",
            _chip("Set", "ok")
            if secret_set
            else _chip("Not set", "bad")
            + ' <span class="muted">sessions cannot be minted</span>',
        ),
        ("Edge identity header", header_cell),
        (
            "Session",
            _chip("Valid", "ok")
            + f' <span class="muted">for {_esc(session["email"])}, ends '
            f'<time datetime="{_esc(session["expiry_iso"])}">{_esc(session["expiry_human"])}</time></span>',
        ),
        ("CSRF token", f'<span id="csrf-chip">{csrf_cell}</span> <span class="muted" id="csrf-note">{_esc(csrf_note)}</span>'),
    ]
    body = "\n".join(
        f'        <tr><th scope="row">{_esc(label)}</th><td>{value}</td></tr>'
        for label, value in rows
    )
    return f"""  <section id="security" aria-labelledby="security-h">
    <div class="sechead">
      <p class="kicker"><span aria-hidden="true">05</span> Security</p>
      <h2 id="security-h">How this page authenticates you</h2>
    </div>
    <p class="lede">The edge proxy authenticates the browser against Google and forwards the address. This app mints a signed session from it, and every mutation needs the session cookie plus a matching CSRF token.</p>
    <div class="table-wrap">
      <table class="stack">
        <caption class="visually-hidden">Authentication state</caption>
        <thead><tr><th scope="col">Check</th><th scope="col">State</th></tr></thead>
        <tbody>
{body}
        </tbody>
      </table>
    </div>
  </section>"""


def _danger_section(rows: list[dict]) -> str:
    if rows:
        body = "\n".join(
            f"""        <tr>
          <th scope="row" data-label="Stream">{_esc(s["display_name"])} <code>{_esc(s["id"])}</code></th>
          <td data-label="Key">{_key_cell(s)}</td>
          <td data-label="Actions"><div class="actions">
            <button type="button" class="btn btn-danger-quiet" data-delete-stream="{_esc(s["id"])}"{" disabled" if s["id"] == "default" else ""}>Delete stream</button>
            <button type="button" class="btn btn-danger-quiet" data-clear-key="{_esc(s["id"])}"{" disabled" if not s["has_key"] else ""}>Clear key</button>
          </div></td>
        </tr>"""
            for s in rows
        )
    else:
        body = '<tr class="empty"><td colspan="3">No streams to act on.</td></tr>'

    return f"""  <section id="danger" aria-labelledby="danger-h" class="danger">
    <div class="sechead">
      <p class="kicker"><span aria-hidden="true">06</span> Danger</p>
      <h2 id="danger-h">Removals</h2>
    </div>
    <p class="lede">Deleting a stream stops the daemon connecting to that room and drops the row. Clearing a key removes the per-stream file, so the daemon falls back to the shared <code>EULER_API_KEY</code>. Each of these asks you to type the stream id first.</p>
    <div class="table-wrap">
      <table class="stack">
        <caption class="visually-hidden">Destructive actions per stream</caption>
        <thead><tr><th scope="col">Stream</th><th scope="col">Per-stream key</th><th scope="col">Actions</th></tr></thead>
        <tbody>
{body}
        </tbody>
      </table>
    </div>
    <p class="note">Points are not reset from this page. Season reset needs the admin bearer token and is deliberately kept off the browser surface.</p>
  </section>"""


# --------------------------------------------------------------------------
# Page
# --------------------------------------------------------------------------

def render_page(request, session: dict) -> str:
    now = time.time()
    rows, error = stream_rows()
    cap, from_env = attempt_cap()
    boot = {
        "server_time": now,
        "budget": {"cap": cap, "near_ratio": NEAR_CAP_RATIO},
        "streams": [
            {
                "id": s["id"],
                "display_name": s["display_name"],
                "enabled": s["enabled"],
                "has_key": s["has_key"],
                "key_last4": s["key_last4"],
                "sort_order": s["sort_order"],
            }
            for s in rows
        ],
    }
    boot_json = json.dumps(boot, ensure_ascii=False).replace("</", "<\\/")

    return f"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<meta name="color-scheme" content="light">
<meta name="robots" content="noindex">
<title>TikBox settings</title>
<style>{_CSS}</style>
</head>
<body>
<a class="skip" href="#main">Skip to content</a>
<div id="admin-nav"></div>
<header class="masthead">
  <div>
    <p class="kicker">TikBox / operator</p>
    <h1>Settings</h1>
    <p class="who">Signed in as <strong>{_esc(session["email"])}</strong>. Session ends <time datetime="{_esc(session["expiry_iso"])}">{_esc(session["expiry_human"])}</time>.</p>
    <noscript><p class="alert">Copy buttons, stream actions and the dialogs need JavaScript. The values shown are a snapshot from this page load.</p></noscript>
  </div>
  <div class="fresh"><button type="button" class="btn btn-quiet" data-reload>Reload</button><span id="freshness" class="muted">Status read at {_esc(datetime.fromtimestamp(now, tz=timezone.utc).strftime("%H:%M:%S UTC"))}</span></div>
</header>
<nav class="jump" aria-label="Sections">
  <a href="#streams">Streams</a>
  <a href="#delivery">Delivery</a>
  <a href="#budget">Budget</a>
  <a href="#economy">Economy</a>
  <a href="#security">Security</a>
  <a href="#danger">Danger</a>
</nav>
<main id="main">
{_streams_section(rows, error, now, config.TIKBOX_MAX_STREAMS)}
{_delivery_section(rows)}
{_budget_section(rows, cap, from_env)}
{_economy_section()}
{_security_section(request, session)}
{_danger_section(rows)}
</main>
<div id="toast" class="toast" role="status" aria-live="polite" hidden></div>

<dialog id="stream-dialog" aria-labelledby="stream-dialog-title">
  <form id="stream-form" method="dialog" novalidate>
    <h2 id="stream-dialog-title">Add stream</h2>
    <p class="dialog-lede" id="stream-dialog-lede">A new room the daemon should connect to.</p>
    <p class="formerr" id="stream-form-error" role="alert" hidden></p>
    <div class="field" id="field-id">
      <label for="f-id">Stream id</label>
      <input id="f-id" name="id" required pattern="[a-z0-9][a-z0-9_\\-]{{0,63}}" maxlength="64" autocomplete="off" spellcheck="false" aria-describedby="f-id-hint">
      <p class="hint" id="f-id-hint">Lowercase letters, digits, hyphen or underscore. It is part of the URL and the daemon config, so it cannot be renamed later.</p>
    </div>
    <div class="field">
      <label for="f-name">Display name</label>
      <input id="f-name" name="display_name" required maxlength="120" autocomplete="off">
    </div>
    <div class="field">
      <label for="f-handle">TikTok handle</label>
      <input id="f-handle" name="streamer_handle" required maxlength="100" autocomplete="off" spellcheck="false" aria-describedby="f-handle-hint">
      <p class="hint" id="f-handle-hint">Without the @. Must be unique on this box.</p>
    </div>
    <div class="field">
      <label for="f-key">Euler API key</label>
      <input id="f-key" name="euler_api_key" type="password" maxlength="512" autocomplete="new-password" aria-describedby="f-key-hint">
      <p class="hint" id="f-key-hint">Optional. Stored in a 0600 file for the daemon; only the last four characters are ever shown.</p>
      <label class="check" id="clear-key-wrap" hidden><input type="checkbox" id="f-clear-key"> Clear the existing key and fall back to the shared key</label>
    </div>
    <label class="check"><input type="checkbox" id="f-enabled" checked> Enabled (the daemon connects while on)</label>
    <div class="dialog-actions">
      <button type="button" class="btn btn-quiet" data-close-dialog>Cancel</button>
      <button type="submit" class="btn btn-primary" id="stream-submit">Add stream</button>
    </div>
  </form>
</dialog>

<dialog id="confirm-dialog" aria-labelledby="confirm-title" aria-describedby="confirm-copy">
  <form id="confirm-form" method="dialog">
    <h2 id="confirm-title">Delete stream</h2>
    <p class="dialog-lede" id="confirm-copy"></p>
    <p class="formerr" id="confirm-error" role="alert" hidden></p>
    <div class="field">
      <label for="f-confirm">Type <code id="confirm-word"></code> to confirm</label>
      <input id="f-confirm" autocomplete="off" spellcheck="false">
    </div>
    <div class="dialog-actions">
      <button type="button" class="btn btn-quiet" data-close-dialog>Cancel</button>
      <button type="submit" class="btn btn-danger" id="confirm-submit" disabled>Delete stream</button>
    </div>
  </form>
</dialog>

<script type="application/json" id="boot">{boot_json}</script>
<script>{_JS}</script>
<script src="/overlays/admin-nav.js" defer></script>
</body>
</html>
"""


# --------------------------------------------------------------------------
# Styles and behaviour
# --------------------------------------------------------------------------

_CSS = """
    :root {
      --ink: #17161b;
      --soft: #55525c;
      --paper: #fbfaf7;
      --rule: #dedad2;
      --rule-strong: #c2bcb1;
      --hover: #f2f0ea;
      --accent: #0b5466;
      --accent-soft: #e8f1f3;
      --ok: #14653a;
      --warn: #7a4a00;
      --bad: #a3151f;
      --off: #66636e;
      --radius: 6px;
      --mono: ui-monospace, SFMono-Regular, "SF Mono", Menlo, Consolas, "Liberation Mono", monospace;
    }
    * { box-sizing: border-box; }
    html { -webkit-text-size-adjust: 100%; scroll-behavior: smooth; }
    @media (prefers-reduced-motion: reduce) { html { scroll-behavior: auto; } }
    body {
      margin: 0;
      padding: clamp(1rem, 3vw, 2.5rem) clamp(0.9rem, 3vw, 2.5rem) 5rem;
      background: var(--paper);
      color: var(--ink);
      font-family: ui-sans-serif, -apple-system, "Segoe UI", Roboto, "Helvetica Neue", Arial, sans-serif;
      font-size: 1rem;
      line-height: 1.55;
    }
    :focus-visible { outline: 3px solid var(--accent); outline-offset: 2px; border-radius: 2px; }
    a { color: var(--accent); }
    code { font-family: var(--mono); font-size: 0.88em; }
    .visually-hidden {
      position: absolute; width: 1px; height: 1px; padding: 0; margin: -1px;
      overflow: hidden; clip-path: inset(50%); white-space: nowrap; border: 0;
    }
    .skip {
      position: absolute; left: 0.75rem; top: -3rem; background: var(--ink); color: var(--paper);
      padding: 0.6rem 1rem; border-radius: var(--radius); z-index: 20;
    }
    .skip:focus { top: 0.75rem; }
    .masthead {
      display: flex; flex-wrap: wrap; gap: 1rem 2rem; align-items: flex-end;
      justify-content: space-between; max-width: 78rem; margin: 0 auto;
      padding-bottom: 1.1rem; border-bottom: 2px solid var(--ink);
    }
    h1 { margin: 0.15rem 0 0; font-size: clamp(1.9rem, 5vw, 2.6rem); line-height: 1; letter-spacing: -0.03em; font-weight: 650; }
    .kicker {
      margin: 0; font-family: var(--mono); font-size: 0.75rem; letter-spacing: 0.14em;
      text-transform: uppercase; color: var(--soft);
    }
    .who { margin: 0.6rem 0 0; color: var(--soft); max-width: 44rem; }
    .fresh { display: flex; align-items: center; gap: 0.75rem; flex-wrap: wrap; }
    .jump {
      display: flex; flex-wrap: wrap; gap: 0.25rem 1.15rem; max-width: 78rem; margin: 0.85rem auto 0;
      padding: 0.15rem 0 0.9rem; border-bottom: 1px solid var(--rule);
    }
    .jump a {
      display: inline-flex; align-items: center; min-height: 44px;
      font-family: var(--mono); font-size: 0.8rem; text-transform: uppercase; letter-spacing: 0.08em;
      text-decoration: none; padding: 0 0.15rem; border-bottom: 2px solid transparent;
    }
    .jump a:hover { border-bottom-color: currentColor; }
    main { max-width: 78rem; margin: 0 auto; }
    /* The shared admin nav (frontend/overlays/admin-nav.js) aligns its links to
       this page's own column instead of the window edge. */
    #admin-nav { --an-width: 78rem; }
    section { padding: 2.4rem 0 0.4rem; }
    .sechead { display: flex; flex-wrap: wrap; align-items: baseline; gap: 0.4rem 1rem; }
    .sechead h2 { margin: 0.2rem 0 0; font-size: clamp(1.25rem, 3vw, 1.5rem); letter-spacing: -0.015em; font-weight: 640; }
    .sechead .kicker span { color: var(--accent); }
    .lede { max-width: 62rem; color: var(--soft); margin: 0.55rem 0 1.1rem; }
    .lede strong, .lede code { color: var(--ink); }
    .lede code, .note code, .hint code { overflow-wrap: anywhere; }
    .row.tools { display: flex; flex-wrap: wrap; align-items: center; gap: 0.6rem 1rem; margin-bottom: 0.9rem; }
    .row.tools .muted { font-size: 0.875rem; }
    .muted { color: var(--soft); font-size: 0.9em; }
    h3 { margin: 1.1rem 0 0.55rem; font-size: 1rem; display: flex; flex-wrap: wrap; align-items: center; gap: 0.5rem; }
    h3 code { font-weight: 400; color: var(--soft); }
    .btn {
      display: inline-flex; align-items: center; justify-content: center; gap: 0.4rem;
      min-height: 44px; padding: 0 1rem; border: 1px solid var(--rule-strong);
      border-radius: var(--radius); background: #fff; color: var(--ink);
      font: inherit; font-size: 0.9rem; font-weight: 600; cursor: pointer; text-decoration: none;
    }
    .btn:hover:not(:disabled) { background: var(--hover); }
    .btn-primary { background: var(--accent); border-color: var(--accent); color: #fff; }
    .btn-primary:hover:not(:disabled) { background: #083f4d; }
    .btn-danger { background: var(--bad); border-color: var(--bad); color: #fff; }
    .btn-danger:hover:not(:disabled) { background: #86111a; }
    .btn-danger-quiet { color: var(--bad); border-color: #d8b9bb; background: #fff; }
    .btn-danger-quiet:hover:not(:disabled) { background: #fbeeee; }
    .btn-quiet { background: #fff; }
    .btn:disabled, .btn[disabled] {
      background: var(--hover); color: var(--off); border-color: var(--rule); cursor: not-allowed;
    }
    .table-wrap { overflow-x: auto; border-top: 1px solid var(--rule); position: relative; }
    table { border-collapse: collapse; width: 100%; }
    .streams { min-width: 940px; }
    caption.visually-hidden { position: absolute; }
    thead th {
      text-align: left; font-size: 0.7rem; letter-spacing: 0.09em; text-transform: uppercase;
      color: var(--soft); font-weight: 650; padding: 0.6rem 0.75rem; border-bottom: 1px solid var(--rule-strong);
      white-space: nowrap;
    }
    tbody th { text-align: left; font-weight: 500; }
    tbody th, tbody td { padding: 0.65rem 0.75rem; border-bottom: 1px solid var(--rule); vertical-align: top; }
    tbody tr:hover { background: var(--hover); }
    .sname { display: block; font-weight: 650; }
    .sid { display: block; color: var(--soft); font-size: 0.78rem; }
    .key { display: inline-flex; align-items: baseline; gap: 0.15rem; color: var(--soft); }
    .key code { color: var(--ink); font-weight: 600; }
    .errtext { color: var(--bad); overflow-wrap: anywhere; }
    .copycell { display: flex; align-items: center; gap: 0.5rem; flex-wrap: wrap; }
    .ovpath { color: var(--soft); font-size: 0.78rem; overflow-wrap: anywhere; }
    .actions { display: flex; gap: 0.35rem; flex-wrap: nowrap; }
    .actions .btn { min-height: 44px; padding: 0 0.6rem; white-space: nowrap; }
    .chip {
      display: inline-flex; align-items: center; gap: 0.4rem; border: 1px solid currentColor;
      border-radius: 3px; padding: 0.05rem 0.45rem; font-size: 0.78rem; font-weight: 650;
      white-space: nowrap; line-height: 1.5;
    }
    .chip .dot { width: 7px; height: 7px; border-radius: 50%; background: currentColor; flex: none; }
    .chip.ok { color: var(--ok); }
    .chip.wait { color: var(--accent); }
    .chip.warn { color: var(--warn); }
    .chip.bad { color: var(--bad); }
    .chip.off { color: var(--off); }
    .switch {
      min-height: 44px; min-width: 58px; padding: 0 0.7rem; border-radius: 999px;
      border: 1px solid var(--rule-strong); background: #fff; color: var(--soft);
      font: inherit; font-size: 0.8rem; font-weight: 650; cursor: pointer;
    }
    .switch[aria-checked="true"] { background: var(--accent-soft); border-color: var(--accent); color: var(--accent); }
    .switch[aria-checked="false"]::before { content: ""; display: inline-block; width: 7px; height: 7px; border-radius: 50%; background: currentColor; margin-right: 0.4rem; }
    .switch[aria-checked="true"]::before { content: ""; display: inline-block; width: 7px; height: 7px; border-radius: 50%; background: currentColor; margin-right: 0.4rem; }
    .chips { display: grid; grid-template-columns: repeat(auto-fill, minmax(8.5rem, 1fr)); gap: 0.45rem; }
    .link-chip {
      min-height: 44px; padding: 0.35rem 0.6rem; border: 1px solid var(--rule-strong);
      border-radius: var(--radius); background: #fff; color: var(--ink); cursor: pointer;
      font-family: var(--mono); font-size: 0.8rem; text-align: left;
    }
    .link-chip:hover { background: var(--hover); }
    .link-chip.all { font-family: inherit; font-weight: 650; border-style: dashed; }
    .group { padding: 0.9rem 0 0.6rem; border-top: 1px solid var(--rule); }
    .group:first-of-type { border-top: 0; }
    .meter { height: 9px; border-radius: 999px; background: #e6e2da; margin: 0.35rem 0 0.3rem; overflow: hidden; max-width: 22rem; }
    .meter span { display: block; height: 100%; border-radius: 999px; }
    .meter.ok span { background: var(--ok); }
    .meter.warn span { background: var(--warn); }
    .meter.bad span { background: var(--bad); }
    .meter.off span { background: var(--off); }
    .meter-note { margin: 0; font-size: 0.82rem; color: var(--soft); }
    table.stack { min-width: 0; max-width: 62rem; }
    table.stack th, table.stack td { vertical-align: middle; }
    table.narrow { max-width: 34rem; }
    tr.empty td { padding: 1.4rem 0.75rem; color: var(--ink); }
    tr.empty strong { display: block; margin-bottom: 0.2rem; }
    .alert {
      display: flex; flex-wrap: wrap; align-items: center; gap: 0.75rem;
      border: 1px solid var(--bad); border-left-width: 4px; background: #fbf1f1;
      color: var(--ink); padding: 0.7rem 0.9rem; border-radius: var(--radius); margin: 0 0 0.9rem;
    }
    .alert[hidden] { display: none; }
    .danger { border-top: 2px solid var(--bad); }
    .danger .sechead .kicker span { color: var(--bad); }
    .note { color: var(--soft); font-size: 0.875rem; max-width: 62rem; margin-top: 1rem; }
    .toast {
      position: fixed; left: 50%; bottom: max(1rem, env(safe-area-inset-bottom)); transform: translateX(-50%);
      background: var(--ink); color: var(--paper); padding: 0.7rem 1.1rem; border-radius: var(--radius);
      font-size: 0.9rem; max-width: min(92vw, 44rem); box-shadow: 0 6px 24px rgba(23, 22, 27, 0.25);
      z-index: 30; overflow-wrap: anywhere;
    }
    .toast[hidden] { display: none; }
    dialog {
      width: min(32rem, calc(100vw - 2rem)); max-height: calc(100vh - 3rem); overflow: auto;
      border: 1px solid var(--rule-strong); border-radius: 10px; padding: 1.35rem 1.35rem 1.15rem;
      background: var(--paper); color: var(--ink); box-shadow: 0 18px 50px rgba(23, 22, 27, 0.22);
    }
    dialog::backdrop { background: rgba(23, 22, 27, 0.45); }
    dialog h2 { margin: 0 0 0.25rem; font-size: 1.2rem; }
    .dialog-lede { margin: 0 0 1rem; color: var(--soft); font-size: 0.925rem; }
    .field { margin: 0 0 0.95rem; }
    .field label { display: block; font-size: 0.8rem; font-weight: 650; text-transform: uppercase; letter-spacing: 0.07em; color: var(--soft); margin-bottom: 0.3rem; }
    .field input {
      width: 100%; min-height: 44px; padding: 0.4rem 0.6rem; border: 1px solid var(--rule-strong);
      border-radius: var(--radius); background: #fff; color: var(--ink); font: inherit;
    }
    .field input:read-only { background: var(--hover); color: var(--soft); }
    .hint { margin: 0.3rem 0 0; font-size: 0.8rem; color: var(--soft); }
    .check { display: flex; gap: 0.55rem; align-items: flex-start; min-height: 44px; padding: 0.5rem 0; font-size: 0.925rem; }
    .check input { width: 20px; height: 20px; margin-top: 0.15rem; flex: none; }
    .dialog-actions { display: flex; justify-content: flex-end; gap: 0.6rem; margin-top: 1.2rem; flex-wrap: wrap; }
    .formerr { margin: 0 0 0.9rem; padding: 0.6rem 0.75rem; border: 1px solid var(--bad); border-left-width: 4px; background: #fbf1f1; border-radius: var(--radius); font-size: 0.9rem; }
    .formerr[hidden] { display: none; }
    @media (max-width: 820px) {
      .streams { min-width: 0; }
      .streams thead, .stack thead { display: none; }
      .streams tr, .stack tr { display: block; padding: 0.85rem 0; border-bottom: 1px solid var(--rule); }
      .streams tbody th, .streams tbody td, .stack tbody th, .stack tbody td { display: block; border: 0; padding: 0.18rem 0; }
      .streams tbody th[scope="row"], .stack tbody th[scope="row"] { padding-bottom: 0.45rem; }
      .streams tbody td::before, .stack tbody td::before {
        content: attr(data-label); display: block; font-size: 0.68rem; letter-spacing: 0.08em;
        text-transform: uppercase; color: var(--soft);
      }
      .streams tbody td[data-wide]::before { margin-bottom: 0.1rem; }
      .table-wrap { border-top: 0; }
      .actions { margin-top: 0.35rem; }
      .copycell { margin-top: 0.2rem; }
      h1 { font-size: 2rem; }
    }
    @media (max-width: 480px) {
      .actions { flex-wrap: wrap; }
      .chips { grid-template-columns: repeat(auto-fill, minmax(7rem, 1fr)); }
    }
"""

_JS = """
(function () {
  "use strict";

  var boot;
  try { boot = JSON.parse(document.getElementById("boot").textContent || "{}"); }
  catch (err) { boot = {}; }
  var streams = boot.streams || [];
  var byId = {};
  streams.forEach(function (s) { byId[s.id] = s; });

  var FLASH_KEY = "tikbox.settings.flash";
  var toastEl = document.getElementById("toast");
  var toastTimer = null;

  function toast(message) {
    toastEl.textContent = message;
    toastEl.hidden = false;
    window.clearTimeout(toastTimer);
    toastTimer = window.setTimeout(function () { toastEl.hidden = true; }, 3200);
  }

  try {
    var flash = window.sessionStorage.getItem(FLASH_KEY);
    if (flash) { window.sessionStorage.removeItem(FLASH_KEY); toast(flash); }
  } catch (err) {}

  function flashAndReload(message) {
    try { window.sessionStorage.setItem(FLASH_KEY, message); } catch (err) {}
    window.location.reload();
  }

  function cookieValue(name) {
    var parts = document.cookie ? document.cookie.split("; ") : [];
    for (var i = 0; i < parts.length; i++) {
      var idx = parts[i].indexOf("=");
      if (idx > -1 && parts[i].slice(0, idx) === name) return parts[i].slice(idx + 1);
    }
    return "";
  }

  function absolute(path) {
    try { return new URL(path, window.location.origin).href; }
    catch (err) { return path; }
  }

  async function api(path, options) {
    options = options || {};
    var method = options.method || "GET";
    var headers = {};
    if (options.body !== undefined) headers["Content-Type"] = "application/json";
    if (method !== "GET" && method !== "HEAD") {
      var token = cookieValue("tikbox_csrf");
      if (token) headers["X-CSRF-Token"] = token;
    }
    var response = await fetch(path, {
      method: method,
      headers: headers,
      credentials: "same-origin",
      body: options.body === undefined ? undefined : JSON.stringify(options.body)
    });
    var text = await response.text();
    var data = null;
    try { data = text ? JSON.parse(text) : null; } catch (err) {}
    if (!response.ok) {
      var detail = data && data.detail ? data.detail : "";
      if (Array.isArray(detail)) {
        detail = detail.map(function (item) { return (item && item.msg) ? item.msg : JSON.stringify(item); }).join("; ");
      }
      var message = typeof detail === "string" && detail ? detail : "Request failed with " + response.status + ".";
      if (response.status === 401 || response.status === 403) {
        message = "Not signed in, or the CSRF token no longer matches. Reload this page. (" + message + ")";
      }
      var error = new Error(message);
      error.status = response.status;
      throw error;
    }
    return data;
  }

  async function copyToClipboard(text) {
    if (navigator.clipboard && window.isSecureContext) {
      try { await navigator.clipboard.writeText(text); return true; } catch (err) {}
    }
    var area = document.createElement("textarea");
    area.value = text;
    area.setAttribute("readonly", "");
    area.style.position = "fixed";
    area.style.top = "-1000px";
    document.body.appendChild(area);
    area.select();
    var ok = false;
    try { ok = document.execCommand("copy"); } catch (err) {}
    area.remove();
    return ok;
  }

  function copyOne(path) {
    var url = absolute(path);
    copyToClipboard(url).then(function (ok) {
      toast(ok ? "Copied " + url : "Could not copy. Select the URL and copy it by hand: " + url);
    });
  }

  function copyMany(paths, label) {
    var lines = paths.map(absolute).join("\\n");
    copyToClipboard(lines).then(function (ok) {
      toast(ok ? "Copied " + paths.length + " links for " + label + ", one per line." : "Could not copy " + label + " links.");
    });
  }

  /* --- stream dialog ---------------------------------------------------- */

  var streamDialog = document.getElementById("stream-dialog");
  var streamForm = document.getElementById("stream-form");
  var formError = document.getElementById("stream-form-error");
  var submitButton = document.getElementById("stream-submit");
  var idField = document.getElementById("f-id");
  var mode = "create";
  var editingId = null;

  function formFail(message) {
    formError.textContent = message;
    formError.hidden = false;
  }

  function setBusy(busy) {
    submitButton.disabled = busy;
    submitButton.textContent = busy ? "Saving..." : (mode === "create" ? "Add stream" : "Save changes");
  }

  function openStreamDialog(stream) {
    mode = stream ? "edit" : "create";
    editingId = stream ? stream.id : null;
    streamForm.reset();
    formError.hidden = true;
    document.getElementById("stream-dialog-title").textContent = stream ? "Edit " + stream.display_name : "Add stream";
    document.getElementById("stream-dialog-lede").textContent = stream
      ? "Changes apply on the next daemon config poll. The stream id stays fixed."
      : "A new room the daemon should connect to.";
    idField.value = stream ? stream.id : "";
    idField.readOnly = !!stream;
    document.getElementById("f-name").value = stream ? stream.display_name : "";
    document.getElementById("f-handle").value = stream ? stream.streamer_handle : "";
    document.getElementById("f-enabled").checked = stream ? stream.enabled : true;
    var keyField = document.getElementById("f-key");
    keyField.value = "";
    keyField.placeholder = stream && stream.has_key ? "Leave empty to keep \\u2022\\u2022\\u2022\\u2022" + (stream.key_last4 || "") : "Optional";
    var clearWrap = document.getElementById("clear-key-wrap");
    clearWrap.hidden = !(stream && stream.has_key);
    document.getElementById("f-clear-key").checked = false;
    setBusy(false);
    streamDialog.showModal();
    (stream ? document.getElementById("f-name") : idField).focus();
  }

  streamForm.addEventListener("submit", async function (event) {
    event.preventDefault();
    formError.hidden = true;
    var id = idField.value.trim();
    var name = document.getElementById("f-name").value.trim();
    var handle = document.getElementById("f-handle").value.trim();
    var key = document.getElementById("f-key").value.trim();
    var clearKey = document.getElementById("f-clear-key").checked;
    var enabled = document.getElementById("f-enabled").checked;
    if (!name) { formFail("Display name is required."); return; }
    if (!handle) { formFail("TikTok handle is required."); return; }

    var body = { display_name: name, streamer_handle: handle, enabled: enabled };
    var url = "/api/streams";
    var method = "POST";
    if (mode === "create") {
      if (!/^[a-z0-9][a-z0-9_-]{0,63}$/.test(id)) {
        formFail("Stream id must start with a lowercase letter or digit, then use only lowercase letters, digits, hyphen or underscore, at most 64 characters.");
        idField.focus();
        return;
      }
      body.id = id;
      body.sort_order = streams.reduce(function (max, s) { return Math.max(max, s.sort_order || 0); }, -1) + 1;
      if (key) body.euler_api_key = key;
    } else {
      url = "/api/streams/" + encodeURIComponent(editingId);
      method = "PATCH";
      if (key) body.euler_api_key = key;
      else if (clearKey) body.euler_api_key = "";
    }

    setBusy(true);
    try {
      await api(url, { method: method, body: body });
      flashAndReload(mode === "create" ? "Stream " + id + " added." : "Stream " + editingId + " saved.");
    } catch (err) {
      formFail(err.message);
      setBusy(false);
    }
  });

  /* --- confirm dialog --------------------------------------------------- */

  var confirmDialog = document.getElementById("confirm-dialog");
  var confirmForm = document.getElementById("confirm-form");
  var confirmInput = document.getElementById("f-confirm");
  var confirmButton = document.getElementById("confirm-submit");
  var confirmError = document.getElementById("confirm-error");
  var confirmKind = "delete";
  var confirmTarget = null;

  function openConfirm(kind, id) {
    var stream = byId[id] || { id: id, display_name: id };
    confirmKind = kind;
    confirmTarget = id;
    confirmError.hidden = true;
    document.getElementById("confirm-title").textContent = kind === "delete" ? "Delete stream" : "Clear per-stream key";
    document.getElementById("confirm-copy").textContent = kind === "delete"
      ? "This removes " + stream.display_name + " (" + id + ") from the database and stops the daemon connecting to that room. Its stored key file is removed too."
      : "This removes the per-stream key for " + stream.display_name + " (" + id + "). The daemon falls back to the shared EULER_API_KEY, which may not sign for this room.";
    document.getElementById("confirm-word").textContent = id;
    confirmInput.value = "";
    confirmButton.disabled = true;
    confirmButton.textContent = kind === "delete" ? "Delete stream" : "Clear key";
    confirmDialog.showModal();
    confirmInput.focus();
  }

  confirmInput.addEventListener("input", function () {
    confirmButton.disabled = confirmInput.value.trim() !== confirmTarget;
  });

  confirmForm.addEventListener("submit", async function (event) {
    event.preventDefault();
    if (confirmButton.disabled) return;
    confirmButton.disabled = true;
    confirmButton.textContent = "Working...";
    confirmError.hidden = true;
    try {
      if (confirmKind === "delete") {
        await api("/api/streams/" + encodeURIComponent(confirmTarget), { method: "DELETE" });
        flashAndReload("Stream " + confirmTarget + " deleted.");
      } else {
        await api("/api/streams/" + encodeURIComponent(confirmTarget), { method: "PATCH", body: { euler_api_key: "" } });
        flashAndReload("Per-stream key for " + confirmTarget + " cleared. The daemon now uses the shared key.");
      }
    } catch (err) {
      confirmError.textContent = err.message;
      confirmError.hidden = false;
      confirmButton.disabled = false;
      confirmButton.textContent = confirmKind === "delete" ? "Delete stream" : "Clear key";
    }
  });

  /* --- clicks ----------------------------------------------------------- */

  document.addEventListener("click", function (event) {
    var target = event.target.closest("[data-copy], [data-copy-lines], [data-add-stream], [data-edit-stream], [data-delete-stream], [data-clear-key], [data-reload], [data-close-dialog], [data-toggle-stream], [data-retry]");
    if (!target) return;

    if (target.hasAttribute("data-copy")) { copyOne(target.getAttribute("data-copy")); return; }
    if (target.hasAttribute("data-copy-lines")) {
      copyMany(target.getAttribute("data-copy-lines").split("\\n"), target.getAttribute("data-copy-label") || "these links");
      return;
    }
    if (target.hasAttribute("data-add-stream")) { openStreamDialog(null); return; }
    if (target.hasAttribute("data-edit-stream")) { openStreamDialog(byId[target.getAttribute("data-edit-stream")] || null); return; }
    if (target.hasAttribute("data-delete-stream")) { openConfirm("delete", target.getAttribute("data-delete-stream")); return; }
    if (target.hasAttribute("data-clear-key")) { openConfirm("clear", target.getAttribute("data-clear-key")); return; }
    if (target.hasAttribute("data-reload")) { window.location.reload(); return; }
    if (target.hasAttribute("data-close-dialog")) { target.closest("dialog").close(); return; }
    if (target.hasAttribute("data-retry")) { refresh(); return; }
    if (target.hasAttribute("data-toggle-stream")) {
      toggleStream(target.getAttribute("data-toggle-stream"), target);
      return;
    }
  });

  async function toggleStream(id, button) {
    var current = button.getAttribute("aria-checked") === "true";
    var next = !current;
    button.disabled = true;
    button.textContent = "Saving...";
    try {
      await api("/api/streams/" + encodeURIComponent(id), { method: "PATCH", body: { enabled: next } });
      flashAndReload(id + (next ? " enabled. The daemon will connect to it." : " disabled. The daemon will stop connecting to it."));
    } catch (err) {
      button.disabled = false;
      button.textContent = current ? "On" : "Off";
      showAlert(err.message);
    }
  }

  /* --- live status ------------------------------------------------------ */

  var alertEl = document.getElementById("stream-alert");
  var freshness = document.getElementById("freshness");
  var refreshing = false;

  function showAlert(message) {
    alertEl.textContent = message;
    var button = document.createElement("button");
    button.type = "button";
    button.className = "btn btn-quiet";
    button.setAttribute("data-retry", "");
    button.textContent = "Try again";
    alertEl.appendChild(button);
    alertEl.hidden = false;
  }

  function clearAlert() { alertEl.hidden = true; alertEl.textContent = ""; }

  function chip(label, tone) {
    var span = document.createElement("span");
    span.className = "chip " + tone;
    var dot = document.createElement("span");
    dot.className = "dot";
    dot.setAttribute("aria-hidden", "true");
    span.appendChild(dot);
    span.appendChild(document.createTextNode(label));
    return span;
  }

  function setChip(container, label, tone) {
    if (!container) return;
    container.textContent = "";
    container.appendChild(chip(label, tone));
  }

  function utcClock(epoch) {
    var date = new Date(epoch * 1000);
    return date.toLocaleTimeString("en-GB", { hour: "2-digit", minute: "2-digit", second: "2-digit", timeZone: "UTC" }) + " UTC";
  }

  function applyStatus(data) {
    var listChanged = false;
    var seen = {};
    (data.streams || []).forEach(function (row) {
      seen[row.id] = true;
      var tr = document.querySelector('tr[data-stream-row="' + row.id + '"]');
      if (!tr) { listChanged = true; return; }
      setChip(tr.querySelector(".js-live"), row.live, row.tone);
      var event = tr.querySelector(".js-event");
      if (event) { event.textContent = row.last_event_age; event.title = row.last_event_iso || ""; }
      var errorCell = tr.querySelector(".js-error");
      if (errorCell) {
        errorCell.textContent = "";
        if (row.last_error) {
          var text = String(row.last_error);
          var span = document.createElement("span");
          span.className = "errtext";
          span.textContent = text.length > 60 ? text.slice(0, 57) + "..." : text;
          span.title = text;
          errorCell.appendChild(span);
        } else {
          var none = document.createElement("span");
          none.className = "muted";
          none.textContent = "none";
          errorCell.appendChild(none);
        }
      }
      var budgetRow = document.querySelector('tr[data-budget-row="' + row.id + '"]');
      if (budgetRow) {
        var view = row.budget || {};
        var text = budgetRow.querySelector(".js-budget-text");
        var hasMeter = !!text;
        if (view.used === null || view.used === undefined) {
          if (hasMeter) { window.location.reload(); return; }
          var note = budgetRow.querySelector(".js-budget-note");
          if (note) note.textContent = view.note || "";
        } else {
          if (!hasMeter) { window.location.reload(); return; }
          text.textContent = "";
          var strong = document.createElement("strong");
          strong.textContent = String(view.used);
          text.appendChild(strong);
          text.appendChild(document.createTextNode(" of " + view.cap));
          var meter = budgetRow.querySelector(".meter");
          if (meter) {
            meter.className = "meter " + view.tone;
            meter.setAttribute("aria-label", view.used + " of " + view.cap + " connect attempts used today, " + view.pct + " percent");
            var fill = meter.firstElementChild;
            if (fill) fill.style.width = view.pct + "%";
          }
          var noteEl = budgetRow.querySelector(".js-budget-note");
          if (noteEl) noteEl.textContent = view.note || "";
        }
        setChip(budgetRow.querySelector(".js-budget-chip"), view.chip || "Unknown", view.tone || "off");
      }
    });
    streams.forEach(function (s) { if (!seen[s.id]) listChanged = true; });
    if (listChanged) {
      alertEl.textContent = "The stream list changed on the server. Reload this page to see it.";
      alertEl.hidden = false;
    }
    freshness.textContent = "Status read at " + utcClock(data.server_time);
  }

  async function refresh() {
    if (refreshing || document.hidden) return;
    if (document.querySelector("dialog[open]")) return;
    refreshing = true;
    var streamsSection = document.getElementById("streams");
    streamsSection.setAttribute("aria-busy", "true");
    freshness.textContent = "Refreshing status...";
    var retry = alertEl.querySelector("[data-retry]");
    if (retry) { retry.disabled = true; retry.textContent = "Trying..."; }
    try {
      var data = await api("/settings/data");
      clearAlert();
      applyStatus(data);
    } catch (err) {
      showAlert("Status refresh failed. Values below may be out of date. " + err.message);
      freshness.textContent = "Last status refresh failed";
    } finally {
      refreshing = false;
      streamsSection.removeAttribute("aria-busy");
    }
  }

  window.setInterval(refresh, 15000);
  document.addEventListener("visibilitychange", function () { if (!document.hidden) refresh(); });

  /* The server sets the CSRF cookie on every page load. Check the browser kept
     it, because a rejected Secure cookie on plain http breaks every action. */
  if (!cookieValue("tikbox_csrf")) {
    setChip(document.getElementById("csrf-chip"), "Missing", "bad");
    var csrfNote = document.getElementById("csrf-note");
    if (csrfNote) csrfNote.textContent = "This browser did not keep the cookie. Actions will fail with 403; allow cookies for this site, then reload.";
  }

  var originEl = document.getElementById("origin");
  if (originEl) originEl.textContent = window.location.origin;
})();
"""
