"""Exports and the revenue roll-up.

Two read-only surfaces that a page calls, and nothing that writes:

* ``GET /api/events/export`` -- the *same* filtered event set the log page shows,
  rendered as CSV, JSON, XLSX or PDF.
* ``GET /api/revenue`` and ``GET /api/revenue/export`` -- what the gift frames in
  a window were worth, in ranges, plus the same four formats.

The filters are not re-implemented here. ``_parse_filters``/``build_where`` are
imported from ``routers/events.py`` and called with the same arguments the feed
uses, because a second filter implementation is exactly how an export starts
silently disagreeing with the page it was downloaded from. The diamond, gift-name
and repeat-count JSON expressions are imported from the same module for the same
reason.

Money rules carried over unchanged from ``/api/events/gifts``: a payout is a
range, never one figure; the rate constants live on the server; cents are rounded
per row and a sub-cent amount is returned as the number it actually is (the page
decides how to render it); a frame whose diamond price is missing counts as
``unknown_price_frames`` and is named, never priced as zero without saying so.
"""

from __future__ import annotations

import json
import re
import sqlite3
import time
from datetime import datetime, timezone
from typing import List, Optional

from fastapi import APIRouter, HTTPException, Query, Request
from fastapi.responses import Response, StreamingResponse

from .. import config, scoping
from .. import exports
from ..db import get_connection
from ..heart_me import fetch_states
from .events import (
    _COIN_USD_HIGH,
    _COIN_USD_LOW,
    _COMMENT,
    _DIAMONDS,
    _GIFT_NAME,
    _GIFTER_LIMIT_MAX,
    _GIFT_TOP,
    _GIFT_COST_LABEL,
    _IS_COMMAND,
    _LIKE,
    _RATE_LABEL,
    _REPEAT,
    _bad,
    _parse_filters,
    _parse_int,
    _resolve_window,
    build_where,
)

# The router carries full paths rather than a prefix: the two API surfaces live
# under /api/events and /api/revenue, and a prefix would force two routers for
# no gain.
router = APIRouter(tags=["exports"])

_FORMAT_MEDIA = {
    "csv": exports.CSV_MEDIA_TYPE,
    "json": exports.JSON_MEDIA_TYPE,
    "xlsx": exports.XLSX_MEDIA_TYPE,
    "pdf": exports.PDF_MEDIA_TYPE,
}

_EXPORT_LIMIT_DEFAULT = 10_000
_EXPORT_LIMIT_MAX = 50_000

#: Gift accounting tables page in the JSON API for the same reason the /gifts
#: table does (see _GIFT_TOP/_GIFTER_LIMIT_MAX in routers/events.py). The export
#: caps at the same ceiling but walks every page, because a download that quietly
#: stops at page one is a lie about the window.
_GIFT_LIMIT_DEFAULT = _GIFT_TOP
_GIFT_LIMIT_MAX = 200
_GIFTER_EXPORT_MAX = 5000

_SAFE_NAME = re.compile(r"[^A-Za-z0-9._-]+")

#: The recipient columns another change adds to ``events``. Probed, never
#: assumed: a box that has not run the migration yet must still answer.
_RECIPIENT_COLUMNS = ("to_user_id", "to_username", "to_display_name")

#: Why ``totals.split`` cannot name a host. Carried to the client verbatim so a
#: page can say "we do not know who the host is" instead of colouring guests as
#: the host.
_HOST_UNKNOWN_NOTE = (
    "The host's account id is not recorded for this stream, so recipient "
    "diamonds are reported as guests rather than guessed into to_host."
)

#: Why every diamond is unattributed. Distinct from "the host is unknown": here
#: there is no recipient data at all yet, so even the guests cannot be named.
_NO_RECIPIENT_DATA_NOTE = (
    "This database has no recipient columns on events yet, so every gift frame "
    "is reported as unknown_recipient rather than credited to its sender."
)


#: Exact refusal text for an overlay credential on these routes. Overlay keys
#: are minted for overlays; the event log and the money report are the two
#: surfaces they must never reach, whatever stream they name.
OVERLAY_LOG_REFUSAL = "overlay keys cannot read the event log"


def _export_stream(request, requested: Optional[str]) -> Optional[str]:
    """The stream these bulk routes may read, or a refusal.

    Three cases, in this order:

    * an **overlay key** is refused outright with 403 -- flag on or off, and
      even when it names its own stream. These routes are bulk exports of
      chat text and gift money; an overlay key is not a credential for either.
    * **no credential** keeps today's answer while both ``TIKBOX_REQUIRE_SCOPE``
      and ``TIKBOX_EVENTS_REQUIRE_SESSION`` are off (the requested stream, or
      every stream), and is a 401 when either is on. The narrower switch matters
      here because ``/api/events/export`` is exempt from the edge's Google gate
      together with the log page it belongs to; ``/api/revenue`` is not exempt there
      and stays behind Google regardless.
    * a **scoped caller** (code session, streamer, operator session) is narrowed
      by :func:`scoping.apply`, which answers 403 for a different stream instead
      of silently falling back to the caller's own.
    """
    scope = scoping.resolve_scope(request, purpose=scoping.PURPOSE_APP)
    if not scope.is_none():
        return scoping.apply(scope, requested)

    # Overlay keys only verify under the overlay purpose, so a non-NONE scope
    # here means "this request carried an overlay key" (header or ?key=).
    if not scoping.resolve_scope(request, purpose=scoping.PURPOSE_OVERLAY).is_none():
        raise HTTPException(status_code=403, detail=OVERLAY_LOG_REFUSAL)
    if config.events_require_session():
        raise HTTPException(status_code=401, detail="login required")
    return requested


def _format_or_400(value: str) -> str:
    fmt = (value or "").strip().lower()
    if fmt not in _FORMAT_MEDIA:
        _bad(f"unknown format: {value}; valid formats: {', '.join(_FORMAT_MEDIA)}")
    return fmt


def _export_limit(value) -> int:
    if value is None or (isinstance(value, str) and value.strip() == ""):
        return _EXPORT_LIMIT_DEFAULT
    parsed = _parse_int("limit", value)
    if parsed < 1 or parsed > _EXPORT_LIMIT_MAX:
        _bad(f"limit must be between 1 and {_EXPORT_LIMIT_MAX}")
    return parsed


def _filename(stream: Optional[str], kind: str, fmt: str) -> str:
    name = _SAFE_NAME.sub("_", stream) if stream else "all"
    stamp = datetime.now(timezone.utc).strftime("%Y%m%d-%H%M")
    return f"tikbox_{name}_{kind}_{stamp}.{fmt}"


def _download_headers(stream: Optional[str], kind: str, fmt: str, total: int,
                      truncated: bool) -> dict:
    headers = {
        "Content-Disposition": f'attachment; filename="{_filename(stream, kind, fmt)}"',
        "Cache-Control": "no-store",
        "X-Total-Count": str(total),
        "X-Truncated": "true" if truncated else "false",
        "Access-Control-Expose-Headers": "X-Total-Count, X-Truncated, Content-Disposition",
    }
    return headers


def _now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


# ---------------------------------------------------------------------------
# Event export
# ---------------------------------------------------------------------------

def _events_table_columns(conn) -> set[str]:
    """The live column set of ``events`` on *this* database.

    The recipient columns (``to_user_id``/``to_username``/``to_display_name``)
    are being added by another change and may not exist yet on every box, so
    every read probes instead of assuming. A missing column degrades to NULL /
    an empty recipient breakdown; it is never filled in by copying the sender.
    """
    return {row[1] for row in conn.execute("PRAGMA table_info(events)")}


def _recipient_select(conn) -> str:
    present = _events_table_columns(conn)
    return ", ".join(
        name if name in present else f"NULL AS {name}"
        for name in _RECIPIENT_COLUMNS
    )


_EVENT_SELECT_HEAD = (
    "SELECT timestamp, stream_id, event_type, user_id, username, display_name, "
)
_EVENT_SELECT_TAIL = (
    f", {_COMMENT} AS comment, {_GIFT_NAME} AS gift_name, "
    f"{_REPEAT} AS gift_count, {_DIAMONDS} AS diamond_count, "
    f"{_LIKE} AS like_count, {_IS_COMMAND} AS is_command, "
    "is_simulated "
)


def _heart_me_table_present(conn) -> bool:
    """True when this database has run the HeartMe migration.

    A box that predates ``viewer_heart_me`` must still export: the columns
    degrade to blank instead of 500-ing on a missing table.
    """
    return any(
        row[0] == "viewer_heart_me"
        for row in conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table'"
        )
    )

def _event_rows(where_sql: str, params: dict, direction: str, limit_n: int,
                stream_id: Optional[str] = None):
    """Yield export rows straight out of the cursor, newest first by default.

    HeartMe state is the same inference the log page shows, attached to every
    row here. It is fetched once for the whole export (``fetch_states`` takes an
    ``IN (...)`` list), never per row: a 10,000-row download is one query.
    """
    conn = get_connection()
    try:
        cursor = conn.cursor()
        # Resolve the user set first so the HeartMe lookup is a single batch,
        # then stream the rows themselves straight from the cursor.
        user_ids = [
            row[0] for row in conn.execute(
                f"SELECT user_id FROM events {where_sql} "
                f"ORDER BY timestamp {direction}, id {direction} LIMIT :export_limit",
                {**params, "export_limit": limit_n},
            )
        ]
        states = {}
        if user_ids and _heart_me_table_present(conn):
            states = fetch_states(conn, stream_id, user_ids)

        cursor.execute(
            _EVENT_SELECT_HEAD + _recipient_select(conn) + _EVENT_SELECT_TAIL
            + f"FROM events {where_sql} "
            f"ORDER BY timestamp {direction}, id {direction} LIMIT :export_limit",
            {**params, "export_limit": limit_n},
        )
        for row in cursor:
            item = exports.event_row(row)
            user_id = item.get("user_id")
            state = states.get(str(user_id)) if user_id not in (None, "") else None
            # Blank, never an invented "never", when this user/stream has no
            # HeartMe history at all.
            item["heart_me_state"] = state["state"] if state else ""
            item["heart_me_last_sent"] = (state["last_sent"] or "") if state else ""
            yield item
    finally:
        conn.close()



def _event_count(where_sql: str, params: dict) -> int:
    conn = get_connection()
    try:
        row = conn.cursor().execute(
            f"SELECT COUNT(*) AS n FROM events {where_sql}", params
        ).fetchone()
        return int(row["n"] or 0)
    finally:
        conn.close()


def _sent_filters(filters: dict, order: Optional[str]) -> dict:
    """What the caller actually asked for, normalised to API names."""
    applied = {}
    if filters["stream"] is not None:
        applied["stream"] = filters["stream"]
    if filters["types"]:
        applied["event_type"] = list(filters["types"])
    for key in ("user_id", "user", "q"):
        if filters[key] is not None:
            applied[key] = filters[key]
    if filters["gifts"]:
        applied["gift"] = list(filters["gifts"])
    for key in ("min_diamonds", "max_diamonds", "min_repeat", "max_repeat",
                "min_like", "max_like"):
        if filters[key] is not None:
            applied[key] = filters[key]
    if filters["since"] is not None:
        applied["since"] = filters["since"]
    if filters["until"] is not None:
        applied["until"] = filters["until"]
    if filters["is_command"] is not None:
        applied["is_command"] = filters["is_command"]
    if order is not None:
        applied["order"] = order
    return applied


@router.get("/api/events/export")
def export_events(
    request: Request,
    format: str = Query(..., description="csv, json, xlsx or pdf"),
    stream: Optional[str] = Query(None, description="Limit to one stream; omit for all streams"),
    event_type: Optional[List[str]] = Query(None, description="Repeatable or comma-separated"),
    user_id: Optional[str] = Query(None, description="Exact user id"),
    user: Optional[str] = Query(None, description="Case-insensitive name/id substring"),
    q: Optional[str] = Query(None, description="Case-insensitive comment substring; implies chat"),
    gift: Optional[List[str]] = Query(None, description="Repeatable or comma-separated"),
    min_diamonds: Optional[str] = Query(None),
    max_diamonds: Optional[str] = Query(None),
    min_repeat: Optional[str] = Query(None),
    max_repeat: Optional[str] = Query(None),
    min_like: Optional[str] = Query(None),
    max_like: Optional[str] = Query(None),
    since: Optional[str] = Query(None),
    until: Optional[str] = Query(None),
    last: Optional[str] = Query(None, description="30m, 6h, 7d"),
    is_command: Optional[str] = Query(None),
    order: Optional[str] = Query(None, description="asc or desc (default desc)"),
    limit: Optional[str] = Query(None, description="Rows to export (default 10000, max 50000)"),
):
    """Download the filtered event list.

    Every parameter except ``format`` and ``limit`` goes through the same
    validator the feed uses, so ``/api/events?stream=x`` and
    ``/api/events/export?stream=x&format=csv`` describe the same rows. Row order
    defaults to the feed's (newest first) and can be flipped with ``order=asc``.
    """
    fmt = _format_or_400(format)
    limit_n = _export_limit(limit)

    # The export is the same log the feed shows (module docstring), so it is
    # subject to the same read scope: an overlay key never reads it, and a
    # stream credential asking for another stream gets 403, not a fallback.
    stream = _export_stream(request, stream)

    filters = _parse_filters(
        stream=stream, event_type=event_type, user_id=user_id, user=user, q=q,
        gift=gift, min_diamonds=min_diamonds, max_diamonds=max_diamonds,
        min_repeat=min_repeat, max_repeat=max_repeat, min_like=min_like,
        max_like=max_like, since=since, until=until, last=last,
        is_command=is_command, order=order, limit=None, cursor=None,
    )
    applied = _sent_filters(filters, order)
    capped = _resolve_window(filters, time.time())

    where_sql, params = build_where(filters)
    direction = "ASC" if filters["order"] == "asc" else "DESC"
    total = _event_count(where_sql, params)
    truncated = total > limit_n

    meta = {
        "title": f"TikBox event export — {filters['stream'] or 'all streams'}",
        "subtitle": [
            f"Window: {exports.iso_z(exports.utc_datetime(filters['since']))} → "
            f"{exports.iso_z(exports.utc_datetime(filters['until']))} UTC"
            + (" (window capped to 7 days)" if capped else ""),
            f"Filters: {json.dumps(applied, ensure_ascii=False, default=str)}",
            f"Rows: {min(total, limit_n)} of {total}"
            + (f" — truncated at limit={limit_n}" if truncated else ""),
        ],
        "stream": filters["stream"],
        "window": {
            "since": filters["since"],
            "until": filters["until"],
            "since_iso": exports.iso_z(exports.utc_datetime(filters["since"])),
            "until_iso": exports.iso_z(exports.utc_datetime(filters["until"])),
            "capped": capped,
        },
        "filters_applied": applied,
        "order": filters["order"] or "desc",
        "total": total,
        "exported": min(total, limit_n),
        "limit": limit_n,
        "truncated": truncated,
        "exported_at": _now_iso(),
        "schema_version": exports.SCHEMA_VERSION,
        "columns": [spec["label"] for spec in exports.EVENT_COLUMNS],
        "footer": "Export "
        + _now_iso()
        + " · stream=" + (filters["stream"] or "all")
        + " · filters=" + json.dumps(applied, ensure_ascii=False, default=str),
    }

    def build_table(row_limit: Optional[int]):
        rows = _event_rows(where_sql, params, direction, limit_n,
                           filters["stream"])
        if row_limit is not None:
            rows = _take(rows, row_limit)
        return [exports.table("events", "Events", exports.EVENT_COLUMNS, rows)]

    headers = _download_headers(filters["stream"], "events", fmt, total, truncated)

    if fmt == "csv":
        return StreamingResponse(
            exports.csv_chunks(build_table(None)),
            media_type=_FORMAT_MEDIA[fmt],
            headers=headers,
        )
    if fmt == "json":
        return StreamingResponse(
            exports.json_chunks(meta, build_table(None)),
            media_type=_FORMAT_MEDIA[fmt],
            headers=headers,
        )
    if fmt == "xlsx":
        return Response(
            exports.xlsx_bytes(meta, build_table(None)),
            media_type=_FORMAT_MEDIA[fmt],
            headers=headers,
        )

    notes = []
    if truncated:
        shown = min(limit_n, exports.PDF_MAX_ROWS, total)
        notes.append(
            f"This PDF shows the first {shown:,} of {total:,} rows "
            f"(limit={limit_n:,}). Download CSV or XLSX for the full set."
        )
    return Response(
        exports.pdf_bytes(meta, build_table(exports.PDF_MAX_ROWS), notes),
        media_type=_FORMAT_MEDIA[fmt],
        headers=headers,
    )


def _take(rows, count: int):
    for index, row in enumerate(rows):
        if index >= count:
            return
        yield row


# ---------------------------------------------------------------------------
# Revenue
# ---------------------------------------------------------------------------

def _revenue_filters(stream, since, until, last):
    filters = _parse_filters(
        stream=stream, event_type=["gift"], user_id=None, user=None, q=None,
        gift=None, min_diamonds=None, max_diamonds=None, min_repeat=None,
        max_repeat=None, min_like=None, max_like=None, since=since, until=until,
        last=last, is_command=None, order=None, limit=None, cursor=None,
    )
    capped = _resolve_window(filters, time.time())
    where_sql, params = build_where(filters)
    return filters, capped, where_sql, params


def _page(name: str, value, default: int, maximum: int) -> int:
    if value is None or (isinstance(value, str) and value.strip() == ""):
        return default
    parsed = _parse_int(name, value)
    if parsed < 0:
        _bad(f"{name} must be 0 or more")
    return min(parsed, maximum)


def _diamonds(value) -> int:
    return int(round(float(value or 0)))


def _usd(diamonds, rate: float) -> float:
    return round(_diamonds(diamonds) * float(rate), 2)


def _payout(diamonds) -> dict:
    """The three payout estimates for one count of diamonds."""
    return {
        "est_payout_low_usd": _usd(diamonds, config.USD_PER_DIAMOND_LOW),
        "est_payout_mid_usd": _usd(diamonds, config.USD_PER_DIAMOND),
        "est_payout_high_usd": _usd(diamonds, config.USD_PER_DIAMOND_HIGH),
    }


def _revenue_totals(cursor, where_sql: str, params: dict) -> dict:
    cursor.execute(
        "SELECT COUNT(*) AS frames, "
        f"COALESCE(SUM({_DIAMONDS}), 0) AS diamonds, "
        f"SUM(CASE WHEN ({_DIAMONDS}) IS NULL THEN 1 ELSE 0 END) AS unknown_price_frames, "
        "COUNT(DISTINCT COALESCE(user_id, username)) AS unique_gifters, "
        f"COUNT(DISTINCT {_GIFT_NAME}) AS unique_gifts "
        f"FROM events {where_sql}",
        params,
    )
    row = cursor.fetchone()
    diamonds = _diamonds(row["diamonds"])
    totals = {
        "frames": int(row["frames"] or 0),
        "diamonds": diamonds,
        "unique_gifters": int(row["unique_gifters"] or 0),
        "unique_gifts": int(row["unique_gifts"] or 0),
    }
    totals.update(_payout(diamonds))
    totals.update({
        "est_gift_cost_low_usd": round(diamonds * _COIN_USD_LOW, 2),
        "est_gift_cost_high_usd": round(diamonds * _COIN_USD_HIGH, 2),
        "usd_per_diamond_low": config.USD_PER_DIAMOND_LOW,
        "usd_per_diamond_mid": config.USD_PER_DIAMOND,
        "usd_per_diamond_high": config.USD_PER_DIAMOND_HIGH,
        "unknown_price_frames": int(row["unknown_price_frames"] or 0),
        "rate_label": _RATE_LABEL,
        "gift_cost_label": _GIFT_COST_LABEL,
    })
    return totals


def _gift_rows(cursor, where_sql: str, params: dict, limit_n: Optional[int],
               offset: int = 0) -> list[dict]:
    sql = (
        f"SELECT {_GIFT_NAME} AS gift_name, COUNT(*) AS frames, "
        f"COALESCE(SUM({_REPEAT}), 0) AS repeat_sum, "
        f"COALESCE(SUM({_DIAMONDS}), 0) AS diamonds, "
        "COUNT(DISTINCT COALESCE(user_id, username)) AS gifters, "
        "MAX(timestamp) AS last_at "
        f"FROM events {where_sql} "
        "GROUP BY gift_name "
        "ORDER BY diamonds DESC, frames DESC, gift_name ASC"
    )
    query = {**params, "gift_offset": offset}
    if limit_n is not None:
        sql += " LIMIT :gift_limit OFFSET :gift_offset"
        query["gift_limit"] = limit_n
    cursor.execute(sql, query)
    rows = []
    for row in cursor.fetchall():
        item = dict(row)
        item["frames"] = int(item["frames"] or 0)
        item["repeat_sum"] = _diamonds(item["repeat_sum"])
        item["diamonds"] = _diamonds(item["diamonds"])
        item["gifters"] = int(item["gifters"] or 0)
        item.update(_payout(item["diamonds"]))
        rows.append(item)
    return rows


def _gifter_rows(cursor, where_sql: str, params: dict, limit_n: Optional[int],
                 offset: int = 0) -> list[dict]:
    sql = (
        "SELECT MAX(user_id) AS user_id, MAX(username) AS username, "
        "MAX(display_name) AS display_name, COUNT(*) AS gifts, "
        f"COALESCE(SUM({_DIAMONDS}), 0) AS diamonds, "
        "MAX(timestamp) AS last_at "
        f"FROM events {where_sql} "
        "GROUP BY COALESCE(user_id, username) "
        "ORDER BY diamonds DESC, gifts DESC, COALESCE(user_id, username) ASC"
    )
    query = {**params, "gifter_offset": offset}
    if limit_n is not None:
        sql += " LIMIT :gifter_limit OFFSET :gifter_offset"
        query["gifter_limit"] = limit_n
    cursor.execute(sql, query)
    rows = []
    for row in cursor.fetchall():
        item = dict(row)
        item["gifts"] = int(item["gifts"] or 0)
        item["diamonds"] = _diamonds(item["diamonds"])
        item.update(_payout(item["diamonds"]))
        rows.append(item)
    return rows


def _by_day(cursor, where_sql: str, params: dict) -> list[dict]:
    cursor.execute(
        "SELECT date(timestamp, 'unixepoch') AS day, COUNT(*) AS frames, "
        f"COALESCE(SUM({_DIAMONDS}), 0) AS diamonds "
        f"FROM events {where_sql} GROUP BY day ORDER BY day ASC",
        params,
    )
    return [
        {"day": row["day"], "frames": int(row["frames"] or 0),
         "diamonds": _diamonds(row["diamonds"])}
        for row in cursor.fetchall()
    ]


def _hourly(cursor, where_sql: str, params: dict) -> list[dict]:
    cursor.execute(
        "SELECT strftime('%Y-%m-%dT%H:00Z', timestamp, 'unixepoch') AS hour, "
        "COUNT(*) AS frames, "
        f"COALESCE(SUM({_DIAMONDS}), 0) AS diamonds "
        f"FROM events {where_sql} GROUP BY hour ORDER BY hour ASC",
        params,
    )
    return [
        {"hour": row["hour"], "frames": int(row["frames"] or 0),
         "diamonds": _diamonds(row["diamonds"])}
        for row in cursor.fetchall()
    ]


def _gift_total(cursor, where_sql: str, params: dict) -> int:
    cursor.execute(f"SELECT COUNT(DISTINCT {_GIFT_NAME}) AS n FROM events {where_sql}", params)
    return int(cursor.fetchone()["n"] or 0)


def _share(part, total) -> Optional[float]:
    if not total:
        return None
    return round(float(part) / float(total), 4)


def _ratio(part, count) -> Optional[float]:
    if not count:
        return None
    return round(float(part) / float(count), 2)


def _identity_key(user_id, name) -> Optional[str]:
    """One comparable key per person: the id when there is one, else the name."""
    for value in (user_id, name):
        if value is None:
            continue
        text = str(value).strip()
        if text:
            return text.lower()
    return None


def _host_handle(conn, stream: Optional[str]) -> tuple[Optional[str], Optional[str]]:
    """The stream's anchor handle from the database, or ``(None, reason)``.

    ``streams`` records a ``streamer_handle``, not the anchor's numeric id, so
    this is the strongest identity the database actually holds. A row whose
    handle is the literal string ``undefined`` (seen in the wild) is treated as
    absent rather than matched against a guest named "undefined".
    """
    if not stream:
        return None, (
            "No stream filter was given, so there is no anchor identity to "
            "compare recipients against."
        )
    try:
        row = conn.execute(
            "SELECT streamer_handle FROM streams WHERE id = ?", (stream,)
        ).fetchone()
    except sqlite3.OperationalError:
        return None, "This database has no streams table, so no anchor is recorded."
    if row is None:
        return None, f"Stream {stream!r} is not registered in the streams table."
    handle = (row["streamer_handle"] or "").strip()
    if not handle or handle.lower() in ("undefined", "null", "none"):
        return None, f"Stream {stream!r} records no usable streamer_handle."
    return handle, None


def _recipient_rows(cursor, where_sql: str, params: dict):
    """One row per recipient, plus the bucket of frames with no recipient.

    A gift with no recorded recipient is *not* attributed to its sender: in a
    guest box that would credit the host for a diamond a guest earned. It lands
    in the returned ``unknown`` bucket, which the caller reports separately.
    """
    present = _events_table_columns(cursor.connection)
    if not all(name in present for name in _RECIPIENT_COLUMNS):
        return [], None

    cursor.execute(
        "SELECT COALESCE(to_user_id, to_username) AS recipient_key, "
        "MAX(to_user_id) AS to_user_id, MAX(to_username) AS to_username, "
        "MAX(to_display_name) AS to_display_name, "
        "COUNT(*) AS entries, "
        f"COALESCE(SUM({_DIAMONDS}), 0) AS diamonds "
        f"FROM events {where_sql} "
        "GROUP BY recipient_key "
        "ORDER BY diamonds DESC, entries DESC, recipient_key ASC",
        params,
    )

    named = []
    unknown_entries = 0
    unknown_diamonds = 0
    for row in cursor.fetchall():
        entries = int(row["entries"] or 0)
        diamonds = _diamonds(row["diamonds"])
        if row["recipient_key"] is None:
            # No recipient recorded on the frame at all.
            unknown_entries += entries
            unknown_diamonds += diamonds
            continue
        username = (row["to_username"] or "").strip()
        display = (row["to_display_name"] or "").strip()
        item = {
            "recipient_key": row["recipient_key"],
            "to_user_id": row["to_user_id"],
            "to_username": username or display or f"unknown ({row['recipient_key']})",
            "to_display_name": display or None,
            "entries": entries,
            "diamonds": diamonds,
        }
        item.update(_payout(diamonds))
        named.append(item)

    unknown = {"entries": unknown_entries, "diamonds": unknown_diamonds}
    return named, unknown


def _bucket(entries: int, diamonds: int, total: int) -> dict:
    item = {"entries": int(entries), "diamonds": int(diamonds)}
    item.update(_payout(diamonds))
    item["share_of_diamonds"] = _share(diamonds, total)
    return item


def _split(recipients: list[dict], unknown, diamonds_total: int,
           host_handle: Optional[str], host_reason: Optional[str],
           recipients_available: bool = True) -> dict:
    """Host vs guests vs unattributed.

    ``to_host`` is only populated when the database names the anchor and a
    recipient matches it. Otherwise it stays at zero and ``host_unknown`` says
    so, so a page can label every recipient honestly instead of calling the
    first guest "the host".
    """
    host_entries = 0
    host_diamonds = 0
    guest_entries = 0
    guest_diamonds = 0
    for row in recipients:
        is_host = (
            host_handle is not None
            and (row.get("to_username") or "").strip().lower() == host_handle.lower()
        )
        if is_host:
            host_entries += row["entries"]
            host_diamonds += row["diamonds"]
        else:
            guest_entries += row["entries"]
            guest_diamonds += row["diamonds"]

    unknown_bucket = _bucket(
        (unknown or {}).get("entries", 0),
        (unknown or {}).get("diamonds", 0),
        diamonds_total,
    )

    # With no recipient columns there is nothing to compare the anchor against,
    # so the host is unknown by definition even when streams names a handle.
    host_unknown = host_handle is None or not recipients_available
    if not recipients_available:
        note = _NO_RECIPIENT_DATA_NOTE
    elif host_handle is None:
        note = host_reason or _HOST_UNKNOWN_NOTE
    else:
        note = None

    return {
        "to_host": _bucket(host_entries, host_diamonds, diamonds_total),
        "to_guests": _bucket(guest_entries, guest_diamonds, diamonds_total),
        "unknown_recipient": unknown_bucket,
        "host_unknown": host_unknown,
        "host_identity": (
            {"streamer_handle": host_handle} if host_handle is not None else None
        ),
        "note": note,
    }


def _revenue_metrics(totals: dict, all_gifters: list[dict],
                     recipients: list[dict], split: dict) -> dict:
    diamonds = totals["diamonds"]
    gifter_keys = {
        _identity_key(row.get("user_id"), row.get("username")) for row in all_gifters
    }
    recipient_keys = {
        _identity_key(row.get("to_user_id"), row.get("to_username"))
        for row in recipients
    }
    gifter_keys.discard(None)
    recipient_keys.discard(None)
    top = max((row["diamonds"] for row in recipients), default=0)
    return {
        "diamonds_per_gifter": _ratio(diamonds, totals["unique_gifters"]),
        "diamonds_per_recipient": _ratio(diamonds, len(recipients)),
        # The guest-swap pattern: someone who was a guest on the box is now a
        # gifter in their own right.
        "gifters_who_also_received": len(gifter_keys & recipient_keys),
        "received_by_non_host_share": (
            None if split["host_unknown"]
            else _share(diamonds - split["to_host"]["diamonds"], diamonds)
        ),
        # Concentration: how much of the window's diamonds one recipient took.
        "top_recipient_share": _share(top, diamonds),
    }


def _revenue_payload(stream, since, until, last, gift_limit, gift_offset,
                     gifter_limit, gifter_offset, recipient_limit=None,
                     recipient_offset=None) -> dict:
    filters, capped, where_sql, params = _revenue_filters(stream, since, until, last)

    gift_offset_n = _page("gift_offset", gift_offset, 0, _EXPORT_LIMIT_MAX * 100)
    gift_limit_n = _page("gift_limit", gift_limit, _GIFT_LIMIT_DEFAULT, _GIFT_LIMIT_MAX)
    if gift_limit_n == 0:
        gift_limit_n = _GIFT_LIMIT_DEFAULT
    default_gifter = min(max(config.GIFTER_LIMIT_DEFAULT, 1), _GIFTER_LIMIT_MAX)
    gifter_offset_n = _page("gifter_offset", gifter_offset, 0, _EXPORT_LIMIT_MAX * 100)
    gifter_limit_n = _page("gifter_limit", gifter_limit, default_gifter, _GIFTER_LIMIT_MAX)
    if gifter_limit_n == 0:
        gifter_limit_n = default_gifter
    # Recipients page on the same discipline as gifters: one row per person,
    # 25 to a page by default, 100 at most.
    recipient_offset_n = _page("recipient_offset", recipient_offset, 0,
                               _EXPORT_LIMIT_MAX * 100)
    recipient_limit_n = _page("recipient_limit", recipient_limit, default_gifter,
                              _GIFTER_LIMIT_MAX)
    if recipient_limit_n == 0:
        recipient_limit_n = default_gifter

    conn = get_connection()
    try:
        cursor = conn.cursor()
        totals = _revenue_totals(cursor, where_sql, params)
        by_gift = _gift_rows(cursor, where_sql, params, gift_limit_n, gift_offset_n)
        gift_total = _gift_total(cursor, where_sql, params)
        all_gifters = _gifter_rows(cursor, where_sql, params, None)
        all_recipients, unknown_recipient = _recipient_rows(cursor, where_sql, params)
        by_day = _by_day(cursor, where_sql, params)
        hourly = _hourly(cursor, where_sql, params)
        host_handle, host_reason = _host_handle(conn, filters["stream"])
    finally:
        conn.close()

    recipients_available = unknown_recipient is not None
    if not recipients_available:
        # No recipient columns on this box. Nothing is attributed -- the whole
        # window is reported as unknown rather than copied from the sender.
        unknown_recipient = {"entries": totals["frames"], "diamonds": totals["diamonds"]}

    diamonds_total = totals["diamonds"]
    for row in all_recipients:
        row["share_of_diamonds"] = _share(row["diamonds"], diamonds_total)

    split = _split(all_recipients, unknown_recipient, diamonds_total,
                   host_handle, host_reason, recipients_available)
    metrics = _revenue_metrics(totals, all_gifters, all_recipients, split)
    totals["split"] = split
    totals["metrics"] = metrics

    by_gifter = all_gifters[gifter_offset_n:gifter_offset_n + gifter_limit_n]
    by_recipient = all_recipients[recipient_offset_n:recipient_offset_n + recipient_limit_n]

    return {
        "stream": filters["stream"],
        "range": {"since": filters["since"], "until": filters["until"], "capped": capped},
        "totals": totals,
        "by_gift": by_gift,
        "by_gift_total": gift_total,
        "by_gift_more": max(0, gift_total - gift_offset_n - len(by_gift)),
        "by_gifter": by_gifter,
        "by_gifter_total": len(all_gifters),
        "by_gifter_more": max(0, len(all_gifters) - gifter_offset_n - len(by_gifter)),
        "by_recipient": by_recipient,
        "by_recipient_total": len(all_recipients),
        "by_recipient_more": max(
            0, len(all_recipients) - recipient_offset_n - len(by_recipient)
        ),
        "by_day": by_day,
        "hourly": hourly,
        "pagination": {
            "gift_limit": gift_limit_n,
            "gift_offset": gift_offset_n,
            "gifter_limit": gifter_limit_n,
            "gifter_offset": gifter_offset_n,
            "recipient_limit": recipient_limit_n,
            "recipient_offset": recipient_offset_n,
        },
        "schema_version": exports.SCHEMA_VERSION,
    }


@router.get("/api/revenue")
def revenue(
    request: Request,
    stream: Optional[str] = Query(None, description="Limit to one stream; omit for all streams"),
    since: Optional[str] = Query(None),
    until: Optional[str] = Query(None),
    last: Optional[str] = Query(None, description="30m, 6h, 7d; default 24h window"),
    gift_limit: Optional[str] = Query(None, description="1..200 (default 20)"),
    gift_offset: Optional[str] = Query(None, description="Rows to skip in by_gift"),
    gifter_limit: Optional[str] = Query(None, description="1..100 (default 25)"),
    gifter_offset: Optional[str] = Query(None, description="Rows to skip in by_gifter"),
    recipient_limit: Optional[str] = Query(None, description="1..100 (default 25)"),
    recipient_offset: Optional[str] = Query(None, description="Rows to skip in by_recipient"),
):
    """What the gift frames in a window were worth, priced server-side.

    Every figure is derived from stored gift frames with the same ``build_where``
    the feed and ``/gifts`` use, so a frame counted there is a frame counted
    here. Diamonds are summed once per frame and never multiplied by the streak
    count (see the accounting note on ``/api/events/gifts``).

    ``totals.split`` says who earned the diamonds: the host, the guests, or
    nobody the database can name. On a box whose ``events`` table has no
    recipient columns yet, ``by_recipient`` is empty and every diamond is
    reported as ``unknown_recipient`` -- never attributed to the sender.
    """
    return _revenue_payload(
        _export_stream(request, stream),
        since, until, last, gift_limit, gift_offset,
        gifter_limit, gifter_offset, recipient_limit,
        recipient_offset,
    )


# ---------------------------------------------------------------------------
# Revenue export
# ---------------------------------------------------------------------------

_TOTALS_COLUMNS = [
    exports.column("label", "field"),
    exports.column("value", "value"),
]

_GIFT_EXPORT_COLUMNS = [
    exports.column("gift_name", "gift_name", pdf_width=120),
    exports.column("frames", "frames", "int", pdf_width=52),
    exports.column("repeat_sum", "repeat_sum", "int", pdf_width=64),
    exports.column("diamonds", "diamonds", "int", pdf_width=62),
    exports.column("gifters", "gifters", "int", pdf_width=52),
    exports.column("est_payout_low_usd", "est_payout_low_usd", "float", pdf_width=90),
    exports.column("est_payout_mid_usd", "est_payout_mid_usd", "float", pdf_width=90),
    exports.column("est_payout_high_usd", "est_payout_high_usd", "float", pdf_width=90),
]

_GIFTER_EXPORT_COLUMNS = [
    exports.column("user_id", "user_id", pdf_width=90),
    exports.column("username", "username", pdf_width=100),
    exports.column("display_name", "display_name", pdf_width=100),
    exports.column("gifts", "gifts", "int", pdf_width=44),
    exports.column("diamonds", "diamonds", "int", pdf_width=58),
    exports.column("est_payout_low_usd", "est_payout_low_usd", "float", pdf_width=90),
    exports.column("est_payout_mid_usd", "est_payout_mid_usd", "float", pdf_width=90),
    exports.column("est_payout_high_usd", "est_payout_high_usd", "float", pdf_width=90),
]

_DAY_COLUMNS = [
    exports.column("day", "day", pdf_width=110),
    exports.column("frames", "frames", "int", pdf_width=60),
    exports.column("diamonds", "diamonds", "int", pdf_width=70),
]

_RECIPIENT_EXPORT_COLUMNS = [
    exports.column("to_username", "to_username", pdf_width=110),
    exports.column("to_display_name", "to_display_name", pdf_width=100),
    exports.column("entries", "entries", "int", pdf_width=50),
    exports.column("diamonds", "diamonds", "int", pdf_width=60),
    exports.column("est_payout_low_usd", "est_payout_low_usd", "float", pdf_width=90),
    exports.column("est_payout_mid_usd", "est_payout_mid_usd", "float", pdf_width=90),
    exports.column("est_payout_high_usd", "est_payout_high_usd", "float", pdf_width=90),
    exports.column("share_of_diamonds", "share_of_diamonds", "float", pdf_width=80),
]


def _totals_rows(totals: dict) -> list[dict]:
    """Flatten the totals block, including the split and metrics sub-objects.

    Nested dicts of dicts (``split.host_identity``) are skipped: they are
    structure, not numbers, and the note beside them already says what matters.
    """
    rows = []
    for key, value in totals.items():
        if isinstance(value, dict):
            for sub_key, sub_value in value.items():
                if isinstance(sub_value, (dict, list)):
                    continue
                rows.append({"label": f"{key}.{sub_key}", "value": sub_value})
        else:
            rows.append({"label": key, "value": value})
    return rows


@router.get("/api/revenue/export")
def export_revenue(
    request: Request,
    format: str = Query(..., description="csv, json, xlsx or pdf"),
    stream: Optional[str] = Query(None),
    since: Optional[str] = Query(None),
    until: Optional[str] = Query(None),
    last: Optional[str] = Query(None, description="30m, 6h, 7d; default 24h window"),
):
    """Download the revenue report: totals, by gift, by gifter, by day.

    The pagination parameters do not exist here on purpose: a download is the
    whole window, not one page of it.
    """
    fmt = _format_or_400(format)
    stream = _export_stream(request, stream)
    filters, capped, where_sql, params = _revenue_filters(stream, since, until, last)

    conn = get_connection()
    try:
        cursor = conn.cursor()
        totals = _revenue_totals(cursor, where_sql, params)
        by_gift = _gift_rows(cursor, where_sql, params, None)
        by_gifter = _gifter_rows(cursor, where_sql, params, None)
        by_recipient, unknown_recipient = _recipient_rows(cursor, where_sql, params)
        by_day = _by_day(cursor, where_sql, params)
        host_handle, host_reason = _host_handle(conn, filters["stream"])
    finally:
        conn.close()

    recipients_available = unknown_recipient is not None
    if not recipients_available:
        unknown_recipient = {"entries": totals["frames"], "diamonds": totals["diamonds"]}
    for row in by_recipient:
        row["share_of_diamonds"] = _share(row["diamonds"], totals["diamonds"])
    split = _split(by_recipient, unknown_recipient, totals["diamonds"],
                   host_handle, host_reason, recipients_available)
    totals["split"] = split
    totals["metrics"] = _revenue_metrics(totals, by_gifter, by_recipient, split)

    notes = []
    truncated = False
    if len(by_gifter) > _GIFTER_EXPORT_MAX:
        truncated = True
        notes.append(
            f"by gifter is capped at {_GIFTER_EXPORT_MAX:,} rows "
            f"({len(by_gifter):,} gifters in the window); "
            "use the JSON API to page through the rest."
        )
        by_gifter = by_gifter[:_GIFTER_EXPORT_MAX]
    if len(by_recipient) > _GIFTER_EXPORT_MAX:
        truncated = True
        notes.append(
            f"by recipient is capped at {_GIFTER_EXPORT_MAX:,} rows "
            f"({len(by_recipient):,} recipients in the window)."
        )
        by_recipient = by_recipient[:_GIFTER_EXPORT_MAX]
    if split["host_unknown"]:
        notes.append(
            "Recipient split: the host identity is not recorded "
            f"({split['note']}) so host and guest diamonds are not separated."
        )

    applied = {"stream": filters["stream"]} if filters["stream"] else {}
    if filters["since"] is not None:
        applied["since"] = filters["since"]
    if filters["until"] is not None:
        applied["until"] = filters["until"]

    meta = {
        "title": f"TikBox revenue — {filters['stream'] or 'all streams'}",
        "subtitle": [
            f"Window: {exports.iso_z(exports.utc_datetime(filters['since']))} → "
            f"{exports.iso_z(exports.utc_datetime(filters['until']))} UTC"
            + (" (window capped to 7 days)" if capped else ""),
            "Payouts are estimates in ranges; see totals.rate_label.",
        ],
        "stream": filters["stream"],
        "window": {
            "since": filters["since"],
            "until": filters["until"],
            "since_iso": exports.iso_z(exports.utc_datetime(filters["since"])),
            "until_iso": exports.iso_z(exports.utc_datetime(filters["until"])),
            "capped": capped,
        },
        "filters_applied": applied,
        "total": totals["frames"],
        "exported_at": _now_iso(),
        "schema_version": exports.SCHEMA_VERSION,
        "footer": "Export "
        + _now_iso()
        + " · stream=" + (filters["stream"] or "all")
        + " · filters=" + json.dumps(applied, ensure_ascii=False, default=str),
    }

    tables = [
        exports.table("totals", "Totals", _TOTALS_COLUMNS, _totals_rows(totals),
                      layout="kv"),
        exports.table("by_gift", "By gift", _GIFT_EXPORT_COLUMNS, by_gift),
        exports.table("by_gifter", "By gifter", _GIFTER_EXPORT_COLUMNS, by_gifter),
        exports.table("by_recipient", "By recipient", _RECIPIENT_EXPORT_COLUMNS,
                      by_recipient),
        exports.table("by_day", "By day (UTC)", _DAY_COLUMNS, by_day),
    ]

    headers = _download_headers(filters["stream"], "revenue", fmt, totals["frames"],
                                truncated)

    if fmt == "csv":
        return StreamingResponse(exports.csv_chunks(tables),
                                 media_type=_FORMAT_MEDIA[fmt], headers=headers)
    if fmt == "json":
        return StreamingResponse(exports.json_chunks(meta, tables),
                                 media_type=_FORMAT_MEDIA[fmt], headers=headers)
    if fmt == "xlsx":
        return Response(exports.xlsx_bytes(meta, tables),
                        media_type=_FORMAT_MEDIA[fmt], headers=headers)
    return Response(exports.pdf_bytes(meta, tables, notes),
                    media_type=_FORMAT_MEDIA[fmt], headers=headers)
