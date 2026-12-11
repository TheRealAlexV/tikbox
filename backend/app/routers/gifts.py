"""Forensic gift and revenue accounting: every gift, by session and by gifter.

Three read-only routes over the stored ``events`` gift frames:

* ``GET /api/gifts/summary`` -- totals plus the three groupings (session,
  gifter, gift) in one response.
* ``GET /api/gifts/ledger`` -- the raw frames, newest first, names resolved.
* ``GET /api/gifts/export`` -- the summary as CSV or XLSX, one section per table.

WHAT THE STORED DATA ACTUALLY SAYS
----------------------------------
A gift frame is an ``events`` row with ``event_type='gift'``; its payload is
``data.{gift_id, gift_name, diamond_count, repeat_count, repeat_end,
group_id}``.

``diamond_count`` is the gift's **per-unit price** in diamonds -- the values on
production rows are the catalogue prices (Rose 1, Finger Heart 5, Doughnut 30,
Hand Hearts 100, Black Wolf 15,000, Lion 29,999), and a 200-combo Christmas tree
keeps ``diamond_count=1`` on every frame. ``repeat_count`` is the streak's
**running total**, not the units on that frame: the same streak arrives as
frames carrying 1, 5, 9, ... 200. Therefore a frame credits:

* ``units`` = ``repeat_count`` minus the highest ``repeat_count`` already seen
  for the same streak. The streak key is ``data.group_id`` when the frame has
  one, else the (stream, gifter, gift) run; a reordered or duplicate frame
  (``repeat_count`` at or below the running maximum) credits 0.
* ``diamonds`` = ``diamond_count`` (per-unit price) x ``units``.

Summed over a streak this is the terminal frame's ``diamond_count x
repeat_count``: the streak is paid once. Neither of the two tempting shortcuts
is correct -- summing ``diamond_count`` once per frame under-counts every combo,
and ``SUM(diamond_count * repeat_count)`` over every frame multiplies a
cumulative counter again and can over-count a long streak by two orders of
magnitude. ``gifts``, ``diamonds`` and every per-row figure use this one rule,
so the ledger's ``diamonds`` column sums to the summary total for the same
range.

* ``gifts`` counts **items**: the credited units. ``1,2,3,4,5`` is five roses;
  one frame of ``repeat_count=100`` is one hundred roses.
* ``sends`` counts **taps**: the start of each streak. One tap of 100 and 100
  taps of 1 both total 100 gifts but differ in ``sends`` and ``repeat_gifts``.
* ``repeat_gifts`` counts **sends whose streak reached more than one unit** --
  "one tap became a combo" -- which is a different fact from 100 separate taps.

``repeat_count`` absent or non-positive is read as 1, mirroring the ingest
default (``data.repeatCount || 1``).

SESSIONS
--------
This database keeps no connect/disconnect record: ``streams`` has no
``last_connected_at``, ``stream_viewers.updated_at`` is a last-seen stamp, and
no event type marks a stream starting or ending. A session is therefore a
**calendar day** in the requested timezone, and the response says so
(``session_definition: "calendar_day"``). ``start``/``end`` are the first and
last gift inside that day and ``duration_s`` is that observed span -- it is
*not* stream uptime, because no uptime data exists to report.

MONEY
-----
The rate is the app's own configured estimate (``config.USD_PER_DIAMOND`` and
its low/high band), never a literal in this module. A payout is a range, so the
response carries ``amount`` (mid), ``amount_min`` and ``amount_max``. If the
configured rate is not positive the block is ``null`` -- no rate is invented.

RECIPIENT
---------
``events.to_user_*`` is populated only for frames whose source carried the
``toUser`` side channel; every existing row is NULL (see ``db.py``). Frames with
no recipient are still counted as gifts and reported with ``recipient: null``
in the ledger -- never dropped, never attributed to the sender.

AUTH
----
The same dependency the event log uses: ``events._read_scope`` plus
``events._scoped_stream``. Nothing weaker is applied here, and nothing stronger
(new refusals) either.
"""

from __future__ import annotations

import re
import time
from collections import defaultdict
from datetime import datetime, timezone
from typing import Optional
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from fastapi import APIRouter, HTTPException, Query, Request
from fastapi.responses import Response, StreamingResponse

from .. import config, exports, names
from ..db import get_connection
from ..exports import iso_z, utc_datetime
from .events import (
    _DIAMONDS,
    _GIFT_NAME,
    _REPEAT,
    _bad,
    _json_number,
    _json_text,
    _read_scope,
    _scoped_stream,
)

router = APIRouter(prefix="/api/gifts", tags=["gifts"])

#: ``data.gift_id`` is an integer on the wire; stringify it for the response so
#: every id in the contract is a string and a client never has to guess a type.
_GIFT_ID = _json_number("$.data.gift_id")

#: ``repeat_end`` is a JSON boolean; json_extract returns 1/0 and a legacy row
#: may carry the literal text. Null means "the frame did not say", never false.
_REPEAT_END = (
    "CASE WHEN json_valid(e.raw_payload) THEN "
    "CASE WHEN json_type(e.raw_payload, '$.data.repeat_end') IN "
    "('true', 'false', 'integer') "
    "THEN json_extract(e.raw_payload, '$.data.repeat_end') ELSE NULL END END"
)

#: v3 ``WebcastGiftMessage.groupId``: unique per streak, forwarded by ingest.
#: This is what makes the streak boundary exact rather than a guess from
#: ``repeat_count`` running backwards. Older rows carry ``"0"`` or nothing and
#: fall back to the (stream, gifter, gift) run heuristic.
_GROUP_ID = _json_text("$.data.group_id")

_DEFAULT_LIMIT = 200
_MAX_LIMIT = 1000

_RATE_NOTE = (
    "estimated payout: the midpoint is diamonds x the configured "
    "TIKBOX_USD_PER_DIAMOND rate, and amount_min/amount_max are diamonds x the "
    "configured low/high rate; not an official TikTok figure and not a "
    "platform revenue share"
)


# ---------------------------------------------------------------------------
# Parameters
# ---------------------------------------------------------------------------

def _parse_when(name: str, value) -> Optional[float]:
    """ISO-8601 (``Z`` or an offset, naive means UTC) or a unix timestamp."""
    if value is None:
        return None
    text = str(value).strip()
    if not text:
        return None
    try:
        return float(text)
    except ValueError:
        pass
    if text.endswith(("Z", "z")):
        text = text[:-1] + "+00:00"
    try:
        moment = datetime.fromisoformat(text)
    except ValueError:
        _bad(f"{name} must be an ISO-8601 timestamp or a unix timestamp")
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=timezone.utc)
    return moment.timestamp()


def _parse_range(from_, to) -> tuple[float, float]:
    """Inclusive window; omitted ends mean "all history through now"."""
    start = _parse_when("from", from_)
    end = _parse_when("to", to)
    if start is None:
        start = 0.0
    if end is None:
        end = time.time()
    if start > end:
        _bad("from must be earlier than to")
    return start, end


def _parse_tz(value) -> str:
    name = (value or "UTC").strip() or "UTC"
    try:
        ZoneInfo(name)
    except (ZoneInfoNotFoundError, ValueError):
        _bad(f"unknown timezone: {value!r}")
    return name


def _parse_page(name: str, value, default: int, maximum: int) -> int:
    if value is None or (isinstance(value, str) and not value.strip()):
        return default
    try:
        parsed = int(value)
    except (TypeError, ValueError):
        _bad(f"{name} must be an integer")
    if parsed < 0:
        _bad(f"{name} must be 0 or more")
    return min(parsed, maximum)


def _stream_filter(request: Request, stream: Optional[str]) -> Optional[str]:
    return _scoped_stream(_read_scope(request), stream)


# ---------------------------------------------------------------------------
# Reading frames
# ---------------------------------------------------------------------------

_FRAME_COLUMNS = f"""
    e.id AS id,
    e.timestamp AS timestamp,
    e.stream_id AS stream_id,
    e.user_id AS user_id,
    e.username AS username,
    e.display_name AS display_name,
    e.to_user_id AS to_user_id,
    e.to_username AS to_username,
    e.to_display_name AS to_display_name,
    COALESCE({_GIFT_ID}, '') AS gift_id,
    COALESCE({_GIFT_NAME}, '') AS gift_name,
    COALESCE({_GROUP_ID}, '') AS group_id,
    {_DIAMONDS} AS diamonds,
    {_REPEAT} AS repeat_count,
    {_REPEAT_END} AS repeat_end,
    e.is_simulated AS is_simulated
"""


def _fetch_frames(conn, stream: Optional[str], start: float, end: float,
                  desc: bool = False, limit: Optional[int] = None,
                  offset: int = 0) -> list:
    """One statement for the whole window; the caller groups it in Python.

    The window predicate is served by ``idx_events_type_time`` (event_type,
    timestamp), added for this read because the existing indexes lead with
    stream_id and cannot answer an all-stream, type-and-time query.
    """
    where = ["e.event_type = 'gift'", "e.timestamp >= :start", "e.timestamp <= :end"]
    params = {"start": float(start), "end": float(end)}
    if stream:
        where.append("e.stream_id = :stream")
        params["stream"] = stream
    direction = "DESC" if desc else "ASC"
    sql = (
        f"SELECT {_FRAME_COLUMNS} FROM events e WHERE "
        + " AND ".join(where)
        + f" ORDER BY e.timestamp {direction}, e.id {direction}"
    )
    if limit is not None:
        sql += " LIMIT :limit OFFSET :offset"
        params["limit"] = int(limit)
        params["offset"] = int(offset)
    return conn.execute(sql, params).fetchall()


def _int_or_none(value) -> Optional[int]:
    if value is None or isinstance(value, bool):
        return None
    try:
        return int(round(float(value)))
    except (TypeError, ValueError):
        return None


def _repeat_units(value) -> int:
    parsed = _int_or_none(value)
    return parsed if parsed and parsed > 0 else 1


def _gifter_key(row) -> tuple[tuple, Optional[str]]:
    """Identity: the user id when present, else a namespaced username.

    Two people sharing a display name stay two people; a frame with neither id
    nor name still forms its own anonymous bucket rather than joining someone
    else's.
    """
    uid = (row["user_id"] or "").strip()
    if uid:
        return ("id", uid), uid
    uname = (row["username"] or "").strip().lower()
    if uname:
        return ("name", uname), None
    return ("anon", ""), None


def _text(value) -> str:
    """A trimmed string from whatever JSON handed back (ids may be numbers)."""
    if value is None or isinstance(value, bool):
        return ""
    if isinstance(value, float) and value.is_integer():
        value = int(value)
    return str(value).strip()


def _gift_key(row) -> tuple[str, str]:
    gift_id = _text(row["gift_id"])
    name = _text(row["gift_name"])
    if gift_id:
        return (f"id:{gift_id}", name or gift_id)
    if name:
        return (f"name:{name.lower()}", name)
    return ("unknown", "")


def _frame_day(ts: float, tz: ZoneInfo) -> str:
    return datetime.fromtimestamp(ts, tz).strftime("%Y-%m-%d")


def _iso_local(ts: float, tz: ZoneInfo) -> str:
    return datetime.fromtimestamp(ts, tz).isoformat(timespec="seconds")


def _iso_utc(ts: float) -> str:
    return iso_z(utc_datetime(ts))


# ---------------------------------------------------------------------------
# Aggregation
# ---------------------------------------------------------------------------

def _payout(diamonds: int):
    """The configured rate as an explicit rate *spread*, never a hidden basis.

    ``amount_min``/``amount_max`` are ``diamonds x rate_low`` and
    ``diamonds x rate_high``; both rates travel in the object, so the page can
    reproduce the band from the fields alone. It is not a platform share: the
    midpoint is ``rate_per_diamond`` and the spread is the configured plausible
    exchange range (``TIKBOX_USD_PER_DIAMOND_LOW`` .. ``_HIGH``).
    """
    try:
        rate = float(config.USD_PER_DIAMOND)
        low = float(config.USD_PER_DIAMOND_LOW)
        high = float(config.USD_PER_DIAMOND_HIGH)
    except (TypeError, ValueError):
        return None
    if rate <= 0 or low <= 0 or high <= 0:
        return None
    low, high = min(low, high), max(low, high)
    return {
        "code": "USD",
        "basis": "rate_spread",
        "rate_per_diamond": rate,
        "rate_per_diamond_low": low,
        "rate_per_diamond_high": high,
        "amount": round(diamonds * rate, 2),
        "amount_min": round(diamonds * low, 2),
        "amount_max": round(diamonds * high, 2),
        "note": _RATE_NOTE,
    }


def _aggregate(rows, tz: ZoneInfo) -> dict:
    """Fold one window of frames into totals and the three groupings.

    A frame continues a streak when its ``repeat_count`` is above the highest
    already seen for that streak; it then credits the difference. The streak key
    is ``data.group_id`` when the frame carries a real one (exact, v3), else the
    (stream, gifter, gift) run (legacy heuristic). A frame that does not advance
    the streak credits 0 units -- it is the same combo reported again
    (reordering or a duplicate), not another send. The run is closed lazily;
    open runs are flushed at the end, so a streak cut off by the window still
    counts.
    """
    totals = {
        "gifts": 0,
        "sends": 0,
        "diamonds": 0,
        "repeat_gifts": 0,
        "unknown_price_frames": 0,
    }
    sessions: dict[str, dict] = {}
    gifters: dict[tuple, dict] = {}
    gift_rows: dict[str, dict] = {}

    #: per-frame credited units, so the ledger prices a row with the same rule
    #: the totals use instead of a second, drifting formula.
    credits: dict[str, int] = {}

    # per-session helpers: who sent, and how much of each gift
    session_gifter_diamonds: dict[str, dict[tuple, int]] = defaultdict(
        lambda: defaultdict(int)
    )
    session_gift_items: dict[str, dict[str, int]] = defaultdict(
        lambda: defaultdict(int)
    )
    session_gift_diamonds: dict[str, dict[str, int]] = defaultdict(
        lambda: defaultdict(int)
    )
    session_gifts: dict[str, dict[str, dict]] = defaultdict(dict)

    # open streak per group id, or per (stream, gifter, gift) on legacy rows
    open_runs: dict[tuple, dict] = {}

    def close_run(skey: tuple) -> None:
        run = open_runs.pop(skey, None)
        if run is None or run["repeat"] <= 1:
            return
        totals["repeat_gifts"] += 1
        gifter = gifters.get(run["gifter"])
        if gifter is not None:
            gifter["repeat_gifts"] += 1

    for row in rows:
        ts = float(row["timestamp"])
        day = _frame_day(ts, tz)
        gkey, gid = _gifter_key(row)
        gift_key, gift_label = _gift_key(row)
        repeat = _repeat_units(row["repeat_count"])
        price = _int_or_none(row["diamonds"])

        # --- streak / units -------------------------------------------------
        group = (row["group_id"] or "").strip()
        if group and group != "0":
            skey = ("group", row["stream_id"], group)
        else:
            skey = ("run", row["stream_id"], gkey, gift_key)
        previous = open_runs.get(skey)
        if previous is None:
            units = repeat
            is_send = 1
            open_runs[skey] = {"repeat": repeat, "gifter": gkey}
        elif repeat > previous["repeat"]:
            units = repeat - previous["repeat"]
            is_send = 0
            previous["repeat"] = repeat
        elif skey[0] == "group":
            # same streak, older counter: a reordered or repeated frame
            units = 0
            is_send = 0
        else:
            # legacy run: a counter that does not advance opens a new send
            close_run(skey)
            units = repeat
            is_send = 1
            open_runs[skey] = {"repeat": repeat, "gifter": gkey}

        # The price is per unit, so the frame is paid for the units it adds.
        if price is None:
            totals["unknown_price_frames"] += 1
            price = 0
        diamonds = price * units
        credits[row["id"]] = units

        totals["gifts"] += units
        totals["sends"] += is_send
        totals["diamonds"] += diamonds

        username = (row["username"] or "").strip()
        display_name = (row["display_name"] or "").strip()

        # --- gifter ---------------------------------------------------------
        gifter = gifters.get(gkey)
        if gifter is None:
            gifter = {
                "user_id": gid or None,
                "username": username,
                "display_name": display_name,
                "gifts": 0,
                "sends": 0,
                "diamonds": 0,
                "repeat_gifts": 0,
                "sessions": set(),
                "first_at": ts,
                "last_at": ts,
                "per_gift": defaultdict(int),
                "per_gift_diamonds": defaultdict(int),
            }
            gifters[gkey] = gifter
        else:
            if not gifter["username"] and username:
                gifter["username"] = username
            if not gifter["display_name"] and display_name:
                gifter["display_name"] = display_name
            if ts < gifter["first_at"]:
                gifter["first_at"] = ts
            if ts > gifter["last_at"]:
                gifter["last_at"] = ts
        gifter["gifts"] += units
        gifter["sends"] += is_send
        gifter["diamonds"] += diamonds
        gifter["sessions"].add(day)
        gifter["per_gift"][gift_key] += units
        gifter["per_gift_diamonds"][gift_key] += diamonds

        # --- gift -----------------------------------------------------------
        gift = gift_rows.get(gift_key)
        if gift is None:
            gift = {
                "gift_id": _text(row["gift_id"]) or None,
                "name": gift_label,
                "gifts": 0,
                "sends": 0,
                "diamonds": 0,
                "senders": set(),
            }
            gift_rows[gift_key] = gift
        elif not gift["name"] and gift_label:
            gift["name"] = gift_label
        gift["gifts"] += units
        gift["sends"] += is_send
        gift["diamonds"] += diamonds
        gift["senders"].add(gkey)

        # --- session --------------------------------------------------------
        session = sessions.get(day)
        if session is None:
            session = {
                "session_id": day,
                "start": ts,
                "end": ts,
                "gifts": 0,
                "sends": 0,
                "diamonds": 0,
                "gifters": set(),
                "top_gift_items": defaultdict(int),
            }
            sessions[day] = session
        if ts < session["start"]:
            session["start"] = ts
        if ts > session["end"]:
            session["end"] = ts
        session["gifts"] += units
        session["sends"] += is_send
        session["diamonds"] += diamonds
        session["gifters"].add(gkey)
        session["top_gift_items"][gift_key] += units
        session_gifter_diamonds[day][gkey] += diamonds
        session_gift_items[day][gift_key] += units
        session_gift_diamonds[day][gift_key] += diamonds
        session_gifts[day][gift_key] = gift_label

    # streaks still open at the end of the window are still real sends
    for skey in list(open_runs):
        close_run(skey)

    return {
        "totals": totals,
        "sessions": sessions,
        "gifters": gifters,
        "gifts": gift_rows,
        "session_gifter_diamonds": session_gifter_diamonds,
        "session_gift_items": session_gift_items,
        "session_gift_diamonds": session_gift_diamonds,
        "session_gifts": session_gifts,
        "credits": credits,
    }


def _top_gift(per_gift: dict[str, int], labels: dict[str, str],
              diamonds_by_key: Optional[dict] = None) -> Optional[dict]:
    if not per_gift:
        return None
    gift_key, count = max(
        per_gift.items(), key=lambda item: (item[1], labels.get(item[0], ""))
    )
    return {
        "gift_id": gift_key[3:] if gift_key.startswith("id:") else None,
        "name": labels.get(gift_key) or (gift_key[3:] if gift_key.startswith("id:") else ""),
        "count": count,
        "diamonds": int((diamonds_by_key or {}).get(gift_key, 0)),
    }


def _resolve_gifter_names(conn, gifters: dict) -> dict[tuple, dict]:
    """Fill empty usernames from history in ONE query, with provenance.

    Reuses ``names.resolve_page_names``, the same helper the link-event read
    path uses, so the vocabulary stays ``frame`` / ``history`` / ``none``.
    """
    items = []
    keys = []
    for gkey, gifter in gifters.items():
        item = {
            "user_id": gifter["user_id"],
            "username": gifter["username"],
            "display_name": gifter["display_name"],
            "name_source": "frame" if (gifter["username"] or "").strip() else None,
        }
        keys.append(gkey)
        items.append(item)
    if items:
        names.resolve_page_names(conn, items)
    return dict(zip(keys, items))


# ---------------------------------------------------------------------------
# Response builders
# ---------------------------------------------------------------------------

def _summary(conn, stream, start, end, tz_name: str) -> dict:
    tz = ZoneInfo(tz_name)
    rows = _fetch_frames(conn, stream, start, end)
    folded = _aggregate(rows, tz)
    resolved = _resolve_gifter_names(conn, folded["gifters"])

    gifter_out = []
    labels = {key: (val["name"] if val["name"] else key[3:])
              for key, val in folded["gifts"].items()}
    for gkey, g in folded["gifters"].items():
        name_item = resolved.get(gkey, {})
        # `name` is the display name the page shows; `handle` is the stable
        # @username it keeps in the tooltip and the event-log link.
        name = (g["display_name"] or name_item.get("display_name")
                or g["username"] or name_item.get("username") or "")
        handle = (g["username"] or name_item.get("username") or "")
        gifter_out.append({
            "user_id": g["user_id"],
            "name": name,
            "handle": handle or None,
            "resolved": bool(g["user_id"] or handle or name),
            "name_source": name_item.get("name_source") or "none",
            "gifts": g["gifts"],
            "sends": g["sends"],
            "diamonds": g["diamonds"],
            "sessions": len(g["sessions"]),
            "first_at": _iso_utc(g["first_at"]),
            "last_at": _iso_utc(g["last_at"]),
            "top_gift": _top_gift(g["per_gift"], labels, g["per_gift_diamonds"]),
            "repeat_gifts": g["repeat_gifts"],
        })
    gifter_out.sort(key=lambda item: (
        -item["gifts"], -item["diamonds"], item["name"].lower(),
        item["user_id"] or "",
    ))

    gift_out = []
    for gift in folded["gifts"].values():
        gift_out.append({
            "gift_id": gift["gift_id"],
            "name": gift["name"],
            "gifts": gift["gifts"],
            "sends": gift["sends"],
            "count": gift["gifts"],
            "diamonds": gift["diamonds"],
            "unique_senders": len(gift["senders"]),
        })
    gift_out.sort(key=lambda item: (
        -item["gifts"], -item["diamonds"], (item["name"] or "").lower(),
    ))

    session_out = []
    for day, session in sorted(folded["sessions"].items()):
        gifter_diamonds = folded["session_gifter_diamonds"].get(day, {})
        top_gifter = None
        if gifter_diamonds:
            top_key, top_diamonds = max(
                gifter_diamonds.items(),
                key=lambda item: (item[1], folded["gifters"][item[0]]["gifts"]),
            )
            top_person = resolved.get(top_key, {})
            top_name = (folded["gifters"][top_key]["display_name"]
                        or top_person.get("display_name")
                        or folded["gifters"][top_key]["username"]
                        or top_person.get("username") or "")
            top_gifter = {
                "user_id": folded["gifters"][top_key]["user_id"],
                "name": top_name,
                "handle": (
                    folded["gifters"][top_key]["username"]
                    or top_person.get("username") or None
                ),
                "diamonds": top_diamonds,
            }
        session_out.append({
            "session_id": day,
            "start": _iso_local(session["start"], tz),
            "end": _iso_local(session["end"], tz),
            "duration_s": int(session["end"] - session["start"]),
            "gifts": session["gifts"],
            "sends": session["sends"],
            "diamonds": session["diamonds"],
            "unique_gifters": len(session["gifters"]),
            "top_gifter": top_gifter,
            "top_gift": _top_gift(
                folded["session_gift_items"].get(day, {}),
                folded["session_gifts"].get(day, {}),
                folded["session_gift_diamonds"].get(day, {}),
            ),
        })

    totals = folded["totals"]
    return {
        "range": {
            "from": _iso_utc(start),
            "to": _iso_utc(end),
            "tz": tz_name,
        },
        "session_definition": "calendar_day",
        "totals": {
            "gifts": totals["gifts"],
            "sends": totals["sends"],
            "diamonds": totals["diamonds"],
            "unique_gifters": len(folded["gifters"]),
            "sessions": len(folded["sessions"]),
            "repeat_gifts": totals["repeat_gifts"],
            "unknown_price_frames": totals["unknown_price_frames"],
            "currency": _payout(totals["diamonds"]),
        },
        "by_session": session_out,
        "by_gifter": gifter_out,
        "by_gift": gift_out,
    }


# ---------------------------------------------------------------------------
# Routes
# ---------------------------------------------------------------------------

@router.get("/summary")
def gift_summary(
    request: Request,
    stream: Optional[str] = Query(None, description="Limit to one stream; omit for all streams"),
    from_: Optional[str] = Query(None, alias="from", description="ISO-8601 or unix; inclusive"),
    to: Optional[str] = Query(None, description="ISO-8601 or unix; inclusive"),
    tz: Optional[str] = Query(None, description="IANA timezone for session days (default UTC)"),
):
    """Totals, sessions, gifters and gifts for one window.

    Every grouping comes from the same single frame read, so the three tables
    and the totals cannot disagree, and a 10k-gift window costs one query (plus
    at most one for name resolution).
    """
    stream_id = _stream_filter(request, stream)
    start, end = _parse_range(from_, to)
    tz_name = _parse_tz(tz)

    conn = get_connection()
    try:
        return _summary(conn, stream_id, start, end, tz_name)
    finally:
        conn.close()


@router.get("/ledger")
def gift_ledger(
    request: Request,
    stream: Optional[str] = Query(None),
    from_: Optional[str] = Query(None, alias="from"),
    to: Optional[str] = Query(None),
    limit: Optional[str] = Query(None, description=f"1..{_MAX_LIMIT} (default {_DEFAULT_LIMIT})"),
    offset: Optional[str] = Query(None, description="Rows to skip, newest first"),
):
    """The stored frames, newest first, in the agreed ledger contract.

    ``{"rows": [...], "total": n, "limit": n, "offset": n, "more": bool}``.
    Each row carries ``gifter`` (user_id/name/name_source), ``gift``
    (gift_id/name/count/diamonds) and ``recipient`` as an object or ``null``
    when the frame never named one -- a missing recipient is still a gift.
    ``gift.count`` and ``gift.diamonds`` are the units and diamonds this frame
    credits under the same per-unit price rule the summary uses, so the ledger's
    diamonds column sums to the summary total for the same range.
    """
    stream_id = _stream_filter(request, stream)
    start, end = _parse_range(from_, to)
    limit_n = _parse_page("limit", limit, _DEFAULT_LIMIT, _MAX_LIMIT)
    offset_n = _parse_page("offset", offset, 0, 10_000_000)

    conn = get_connection()
    try:
        # The whole window is folded once so a frame's credited units are exact
        # even on a later page (a streak's earlier frames may be off-page).
        window = _fetch_frames(conn, stream_id, start, end)
        credits = _aggregate(window, ZoneInfo("UTC"))["credits"]
        total = len(window)
        newest = window[::-1]
        rows = newest[offset_n:offset_n + limit_n]

        items = []
        for row in rows:
            username = (row["username"] or "").strip()
            units = credits.get(row["id"], 0)
            price = _int_or_none(row["diamonds"]) or 0
            recipient = None
            if ((row["to_user_id"] or "").strip()
                    or (row["to_username"] or "").strip()
                    or (row["to_display_name"] or "").strip()):
                recipient = {
                    "user_id": (row["to_user_id"] or "").strip() or None,
                    "name": (
                        (row["to_display_name"] or "").strip()
                        or (row["to_username"] or "").strip()
                        or None
                    ),
                }
            items.append({
                "id": row["id"],
                "timestamp": _iso_utc(row["timestamp"]),
                "stream_id": row["stream_id"],
                "gifter": {
                    "user_id": (row["user_id"] or "").strip() or None,
                    "name": (
                        (row["display_name"] or "").strip()
                        or username
                        or None
                    ),
                    "handle": username or None,
                    "resolved": bool(
                        (row["user_id"] or "").strip()
                        or username
                        or (row["display_name"] or "").strip()
                    ),
                    "name_source": "frame" if username else "none",
                },
                "gift": {
                    "gift_id": _text(row["gift_id"]) or None,
                    "name": _text(row["gift_name"]) or None,
                    "count": units,
                    "diamonds": price * units,
                },
                "recipient": recipient,
            })

        proxies = [
            {
                "user_id": item["gifter"]["user_id"],
                "username": item["gifter"]["name"] or "",
                "display_name": item["gifter"]["name"] or "",
                "name_source": item["gifter"]["name_source"],
            }
            for item in items
        ]
        names.resolve_page_names(conn, proxies)
        # resolve_page_names mutates its inputs; copy the resolved name and its
        # provenance back so the response says where the name came from.
        for proxy, item in zip(proxies, items):
            if item["gifter"]["name_source"] not in ("frame", "history"):
                item["gifter"]["name"] = (
                    proxy["display_name"] or item["gifter"]["name"]
                    or proxy["username"] or None
                )
                item["gifter"]["handle"] = (
                    item["gifter"]["handle"] or proxy["username"] or None
                )
                item["gifter"]["name_source"] = proxy["name_source"] or "none"
            item["gifter"]["resolved"] = bool(
                item["gifter"]["user_id"] or item["gifter"]["handle"]
                or item["gifter"]["name"]
            )

        return {
            "rows": items,
            "total": total,
            "limit": limit_n,
            "offset": offset_n,
            "more": offset_n + len(items) < total,
        }
    finally:
        conn.close()


# ---------------------------------------------------------------------------
# Export
# ---------------------------------------------------------------------------

_TOTALS_COLUMNS = [
    exports.column("key", "metric", "text"),
    exports.column("value", "value", "text"),
]

_SESSION_COLUMNS = [
    exports.column("session_id", "session", "text"),
    exports.column("start", "start", "text"),
    exports.column("end", "end", "text"),
    exports.column("duration_s", "duration_s", "int"),
    exports.column("gifts", "gifts", "int"),
    exports.column("sends", "sends", "int"),
    exports.column("diamonds", "diamonds", "int"),
    exports.column("unique_gifters", "unique_gifters", "int"),
    exports.column("top_gifter_name", "top_gifter", "text"),
    exports.column("top_gifter_diamonds", "top_gifter_diamonds", "int"),
    exports.column("top_gift_name", "top_gift", "text"),
    exports.column("top_gift_count", "top_gift_count", "int"),
]

_GIFTER_COLUMNS = [
    exports.column("user_id", "user_id", "text"),
    exports.column("name", "name", "text"),
    exports.column("name_source", "name_source", "text"),
    exports.column("gifts", "gifts", "int"),
    exports.column("sends", "sends", "int"),
    exports.column("diamonds", "diamonds", "int"),
    exports.column("sessions", "sessions", "int"),
    exports.column("repeat_gifts", "repeat_gifts", "int"),
    exports.column("first_at", "first_at", "text"),
    exports.column("last_at", "last_at", "text"),
    exports.column("top_gift_name", "top_gift", "text"),
    exports.column("top_gift_count", "top_gift_count", "int"),
]

_GIFT_COLUMNS = [
    exports.column("gift_id", "gift_id", "text"),
    exports.column("name", "name", "text"),
    exports.column("gifts", "gifts", "int"),
    exports.column("sends", "sends", "int"),
    exports.column("diamonds", "diamonds", "int"),
    exports.column("unique_senders", "unique_senders", "int"),
]


def _summary_tables(summary: dict) -> list[dict]:
    totals = summary["totals"]
    totals_rows = [
        {"key": "gifts", "value": str(totals["gifts"])},
        {"key": "sends", "value": str(totals["sends"])},
        {"key": "diamonds", "value": str(totals["diamonds"])},
        {"key": "unique_gifters", "value": str(totals["unique_gifters"])},
        {"key": "sessions", "value": str(totals["sessions"])},
        {"key": "repeat_gifts", "value": str(totals["repeat_gifts"])},
        {"key": "unknown_price_frames", "value": str(totals["unknown_price_frames"])},
        {"key": "session_definition", "value": summary["session_definition"]},
        {"key": "range_from", "value": summary["range"]["from"]},
        {"key": "range_to", "value": summary["range"]["to"]},
        {"key": "timezone", "value": summary["range"]["tz"]},
    ]
    currency = totals["currency"]
    if currency is None:
        totals_rows.append({"key": "currency", "value": "unknown (no configured rate)"})
    else:
        totals_rows.extend([
            {"key": "currency_code", "value": currency["code"]},
            {"key": "rate_per_diamond", "value": str(currency["rate_per_diamond"])},
            {"key": "amount", "value": str(currency["amount"])},
            {"key": "amount_min", "value": str(currency["amount_min"])},
            {"key": "amount_max", "value": str(currency["amount_max"])},
        ])

    session_rows = [
        {
            "session_id": row["session_id"],
            "start": row["start"],
            "end": row["end"],
            "duration_s": row["duration_s"],
            "gifts": row["gifts"],
            "sends": row["sends"],
            "diamonds": row["diamonds"],
            "unique_gifters": row["unique_gifters"],
            "top_gifter_name": (row["top_gifter"] or {}).get("name", ""),
            "top_gifter_diamonds": (row["top_gifter"] or {}).get("diamonds", ""),
            "top_gift_name": (row["top_gift"] or {}).get("name", ""),
            "top_gift_count": (row["top_gift"] or {}).get("count", ""),
        }
        for row in summary["by_session"]
    ]
    gifter_rows = [
        {
            **{key: row[key] for key in (
                "user_id", "name", "name_source", "gifts", "sends", "diamonds",
                "sessions", "repeat_gifts", "first_at", "last_at",
            )},
            "top_gift_name": (row["top_gift"] or {}).get("name", ""),
            "top_gift_count": (row["top_gift"] or {}).get("count", ""),
        }
        for row in summary["by_gifter"]
    ]
    return [
        exports.table("totals", "Totals", _TOTALS_COLUMNS, totals_rows, layout="kv"),
        exports.table("by_session", "By session (calendar day)", _SESSION_COLUMNS,
                      session_rows),
        exports.table("by_gifter", "By gifter", _GIFTER_COLUMNS, gifter_rows),
        exports.table("by_gift", "By gift", _GIFT_COLUMNS, summary["by_gift"]),
    ]


@router.get("/export")
def gift_export(
    request: Request,
    format: str = Query(..., description="csv or xlsx"),
    stream: Optional[str] = Query(None),
    from_: Optional[str] = Query(None, alias="from"),
    to: Optional[str] = Query(None),
    tz: Optional[str] = Query(None),
):
    """Download the summary as CSV (labelled sections) or XLSX (one sheet each).

    The rows are the summary endpoint's own, so the file cannot disagree with
    the page it was downloaded from.
    """
    fmt = (format or "").strip().lower()
    if fmt not in ("csv", "xlsx"):
        _bad(f"unknown format: {format}; valid formats: csv, xlsx")

    stream_id = _stream_filter(request, stream)
    start, end = _parse_range(from_, to)
    tz_name = _parse_tz(tz)

    conn = get_connection()
    try:
        summary = _summary(conn, stream_id, start, end, tz_name)
    finally:
        conn.close()

    tables = _summary_tables(summary)
    meta = {
        "kind": "gifts",
        "generated_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "stream": stream_id or "all",
        "from": summary["range"]["from"],
        "to": summary["range"]["to"],
        "timezone": tz_name,
        "session_definition": summary["session_definition"],
    }
    notes = [
        "Session is a calendar day in the requested timezone: no connect or "
        "disconnect record exists, so stream uptime is not reported.",
        "gifts counts items; sends counts taps; repeat_gifts counts sends that "
        "became a combo. Diamonds sum data.diamond_count once per stored frame.",
        "Money is an estimated range, not an official TikTok figure.",
    ]
    safe_stream = re.sub(r"[^A-Za-z0-9_.-]", "_", stream_id) if stream_id else "all"
    headers = {
        "Content-Disposition": (
            f'attachment; filename="tikbox_gifts_{safe_stream}_'
            f'{datetime.now(timezone.utc).strftime("%Y%m%d-%H%M")}.{fmt}"'
        ),
        "Cache-Control": "no-store",
        "X-Total-Count": str(summary["totals"]["gifts"]),
        "Access-Control-Expose-Headers": "X-Total-Count, Content-Disposition",
    }
    if fmt == "csv":
        return StreamingResponse(
            exports.csv_chunks(tables), media_type="text/csv; charset=utf-8",
            headers=headers,
        )
    return Response(
        exports.xlsx_bytes(meta, tables), headers=headers,
        media_type=(
            "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
        ),
    )
