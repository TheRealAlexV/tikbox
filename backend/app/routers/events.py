from fastapi import APIRouter, HTTPException, Query, Request, Response
from fastapi.responses import FileResponse, HTMLResponse, RedirectResponse
from pathlib import Path
from typing import List, Optional
import base64
import binascii
import json
import re
import time
from .. import config, scoping
from ..db import get_connection, fetch_arrivals
from ..heart_me import fetch_states, state_for
from ..names import resolve_page_names
from ..models import TikTokEvent

# events.stream_id is NOT NULL DEFAULT 'default' (see the db.py migration), so a
# row older than the column reads back as 'default' rather than NULL. No null branch.

router = APIRouter(prefix="/api/events", tags=["events"])

#: The operator event log at ``GET /events``. It is a diagnostic page, not an OBS
#: widget, so it lives beside ``frontend/overlays/`` rather than inside it:
#: ``overlay.py`` serves only widgets and their asset suffixes from that
#: directory, and its directory-walk test fails for any file it would refuse.
EVENTS_PAGE = Path(__file__).resolve().parents[3] / "frontend" / "events.html"

#: The gift accounting page at ``GET /gifts``. Same directory, same reasons, and
#: the same gate as ``/events`` -- it is served by ``gifts_page`` just below
#: ``event_log_page`` so the two can never drift apart.
GIFTS_PAGE = Path(__file__).resolve().parents[3] / "frontend" / "gifts.html"

page_router = APIRouter(tags=["events"])

# Every event type the contract names, in contract order. by_type always carries
# all eleven keys, including the zeros, so a client can sum the toggles it has on.
_EVENT_TYPES = (
    "chat",
    "gift",
    "like",
    "follow",
    "subscribe",
    "share",
    "join",
    # Co-host and multi-guest box. Emitted by the ingest daemon from the link
    # layer (WebcastLinkLayerMessage / WebcastLinkMicLayoutStateMessage); see
    # ingest/src/link_events.js for which of them are observed and which are
    # inferred from a roster diff.
    "guest_join",
    "guest_leave",
    "cohost_start",
    "cohost_end",
)

_MAX_LIMIT = 200
_DEFAULT_LIMIT = 50
_MAX_WINDOW_SECONDS = 7 * 24 * 3600
_DEFAULT_WINDOW_SECONDS = 24 * 3600
_LAST_PATTERN = re.compile(r"([1-9]\d{0,3})([smhd])")
_UNIT_SECONDS = {"s": 1, "m": 60, "h": 3600, "d": 86400}

# Gift accounting (/gifts). The by_gift table is a top list, not a full table:
# 20 names is what the picker shows above the fold, and `more` reports the rest so
# the count is never a lie. The gifter table pages instead, because every name in
# it is a person the operator may want to look up.
_GIFT_TOP = 20
_GIFTER_LIMIT_MAX = 100

# What a diamond pays the streamer is a third-party estimate; what a gift costs the
# viewer is a different, wider estimate. Both labels travel with the numbers so no
# client can render either as a fact, and neither is ever collapsed to one figure.
_RATE_LABEL = (
    "estimated payout — not an official TikTok figure; TikTok publishes no "
    "conversion rate and the real amount varies by region and rewards programme"
)
_GIFT_COST_LABEL = (
    "estimated gift cost to viewers — coin price varies by pack, region and "
    "in-app purchase"
)

# A gift's catalogue value is ~1 coin per diamond, and a coin sells for about
# $0.0105 on web and up to ~$0.0152 in-app. Not config: these bracket a price
# TikTok does not publish either, and only the payout side is operator-tunable.
_COIN_USD_LOW = 0.0105
_COIN_USD_HIGH = 0.0152

# ---------------------------------------------------------------------------
# JSON access. Every path below is a literal fixed here in the module; none of
# them is ever built from a request parameter, so a caller cannot steer the
# JSON walk. json_valid() keeps json_type/json_extract off a payload that is not
# JSON at all (a pre-column row, or a corrupt one), and the outer CASE turns it
# into NULL rather than an error.
# ---------------------------------------------------------------------------

def _json_text(path: str) -> str:
    return (
        "CASE WHEN json_valid(raw_payload) THEN "
        f"json_extract(raw_payload, '{path}') END"
    )


def _json_number(path: str) -> str:
    # A range only considers a real JSON number. Text, bool, null or a missing
    # key is NULL here, and a NULL comparison is never true, so a range excludes
    # it exactly as the contract asks.
    return (
        "CASE WHEN json_valid(raw_payload) THEN "
        f"CASE WHEN json_type(raw_payload, '{path}') IN ('integer', 'real') "
        f"THEN json_extract(raw_payload, '{path}') ELSE NULL END END"
    )


_COMMENT = _json_text("$.data.comment")
_GIFT_NAME = _json_text("$.data.gift_name")
_IS_COMMAND = _json_text("$.data.is_command")
_DIAMONDS = _json_number("$.data.diamond_count")
_REPEAT = _json_number("$.data.repeat_count")
_LIKE = _json_number("$.data.like_count")
_TOTAL_LIKES = _json_number("$.data.total_likes")

# The free-text `user` filter is a case-insensitive substring of the same three
# fields the live feed matches against, concatenated so one LIKE covers them.
_USER_BLOB = (
    "lower(coalesce(username, '') || ' ' || coalesce(display_name, '') "
    "|| ' ' || coalesce(user_id, ''))"
)


def _bad(detail: str):
    """Every invalid parameter is a 400, never FastAPI's default 422."""
    raise HTTPException(status_code=400, detail=detail)


def _safe_payload(raw_text):
    """Parse the stored envelope, but never let a corrupt row 500 the feed.

    A pre-column row or a half-written payload is returned as the raw string;
    the client's own reader treats a non-object as "no body", so one bad row
    costs one row, not the whole page.
    """
    if not raw_text:
        return {}
    try:
        return json.loads(raw_text)
    except (ValueError, TypeError):
        return raw_text


def _escape_like(text: str) -> str:
    """Escape the LIKE metacharacters so ``%`` and ``_`` are literals."""
    return text.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


def _parse_int(name: str, value) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        _bad(f"{name} must be an integer")


def _parse_float(name: str, value) -> float:
    try:
        return float(value)
    except (TypeError, ValueError):
        _bad(f"{name} must be a number")


def _opt_int(name: str, value):
    return None if value is None else _parse_int(name, value)


def _opt_text(value):
    return None if value in (None, "") else value


def _encode_cursor(timestamp, event_id: str) -> str:
    raw = f"{timestamp!r}|{event_id}".encode("utf-8")
    return base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")


def _decode_cursor(token: str):
    if not re.fullmatch(r"[A-Za-z0-9_-]+", token):
        _bad("invalid cursor")
    padding = "=" * (-len(token) % 4)
    try:
        raw = base64.urlsafe_b64decode(token + padding).decode("utf-8")
    except (binascii.Error, ValueError, UnicodeDecodeError):
        _bad("invalid cursor")
    timestamp_text, sep, event_id = raw.rpartition("|")
    if not sep or not event_id:
        _bad("invalid cursor")
    try:
        timestamp = float(timestamp_text)
    except ValueError:
        _bad("invalid cursor")
    return timestamp, event_id


def _parse_event_types(event_type) -> List[str]:
    """Split, validate and de-duplicate the repeatable/comma-separated type list.

    Shared by the feed, the stats roll-up and the gift accounting route so an
    unknown type is the same 400 everywhere.
    """
    types: List[str] = []
    for chunk in event_type or []:
        for part in chunk.split(","):
            part = part.strip()
            if not part:
                continue
            if part not in _EVENT_TYPES:
                _bad(f"unknown event_type: {part}")
            if part not in types:
                types.append(part)
    return types


def _parse_filters(
    *, stream, event_type, user_id, user, q, gift,
    min_diamonds, max_diamonds, min_repeat, max_repeat, min_like, max_like,
    since, until, last, is_command, order, limit, cursor,
):
    """Validate and normalise every query parameter into one dict.

    Both endpoints call this and then ``build_where`` so the feed and the
    stats roll-up cannot drift apart.
    """
    filters = {}

    filters["stream"] = _opt_text(stream)

    types = _parse_event_types(event_type)

    q_text = _opt_text(q)
    if q_text is not None:
        if types and "chat" not in types:
            _bad("q matches chat comments and requires event_type=chat")
        if not types:
            types = ["chat"]
    filters["types"] = types or None
    filters["q"] = q_text

    filters["user_id"] = _opt_text(user_id)
    filters["user"] = _opt_text(user)
    filters["gifts"] = [g for g in (gift or []) if g != ""] or None

    filters["min_diamonds"] = _opt_int("min_diamonds", min_diamonds)
    filters["max_diamonds"] = _opt_int("max_diamonds", max_diamonds)
    filters["min_repeat"] = _opt_int("min_repeat", min_repeat)
    filters["max_repeat"] = _opt_int("max_repeat", max_repeat)
    filters["min_like"] = _opt_int("min_like", min_like)
    filters["max_like"] = _opt_int("max_like", max_like)

    for lo_name, lo, hi_name, hi in (
        ("min_diamonds", filters["min_diamonds"], "max_diamonds", filters["max_diamonds"]),
        ("min_repeat", filters["min_repeat"], "max_repeat", filters["max_repeat"]),
        ("min_like", filters["min_like"], "max_like", filters["max_like"]),
    ):
        if lo is not None and hi is not None and lo > hi:
            _bad(f"{lo_name} must not exceed {hi_name}")

    since_value = None if since is None else _parse_float("since", since)
    until_value = None if until is None else _parse_float("until", until)

    if last is not None:
        if since_value is not None:
            _bad("last and since are mutually exclusive")
        match = _LAST_PATTERN.fullmatch(last)
        if match is None:
            _bad("last must look like 30m or 7d")
        seconds = int(match.group(1)) * _UNIT_SECONDS[match.group(2)]
        if seconds > _MAX_WINDOW_SECONDS:
            _bad("last must be 7d or less")
        now = time.time()
        since_value = now - seconds
        until_value = now
    elif since_value is not None and until_value is not None:
        if not (since_value < until_value):
            _bad("since must be before until")

    # until is a ceiling, so pinning it to now is a clamp, never a rejection.
    if until_value is not None:
        now = time.time()
        if until_value > now:
            until_value = now
    filters["since"] = since_value
    filters["until"] = until_value

    if is_command is None:
        filters["is_command"] = None
    elif is_command == "true":
        filters["is_command"] = True
    elif is_command == "false":
        filters["is_command"] = False
    else:
        _bad("is_command must be true or false")

    if order is None:
        filters["order"] = None
    elif order in ("asc", "desc"):
        filters["order"] = order
    else:
        _bad("order must be asc or desc")

    if limit is None:
        filters["limit"] = None
    else:
        parsed_limit = _parse_int("limit", limit)
        if parsed_limit < 1 or parsed_limit > _MAX_LIMIT:
            _bad(f"limit must be between 1 and {_MAX_LIMIT}")
        filters["limit"] = parsed_limit

    filters["cursor"] = None if cursor is None else _decode_cursor(cursor)
    return filters


#: Sources TikTok labels as "recommended". ``homepage_hot`` is TikTok's own
#: string for the For-You (recommended) feed — observed live values were
#: ``homepage_hot-live_cell`` and ``homepage_hot-video_head``. Matching is by
#: prefix so a new sub-surface under it stays classified without another
#: deploy. Nothing else is guessed: a source outside this list is reported as
#: itself, never rewritten.
#: ``follow_recommend`` is deliberately excluded: it is a different surface
#: (the recommendation list reached from the Following tab, observed value
#: ``follow_recommend-message``), the page renders it as its own row, and the
#: rollup must agree with that table.
_RECOMMENDED_SOURCE_PREFIXES = ("homepage_hot",)

_ARRIVAL_DEFAULT_WINDOW_SECONDS = _DEFAULT_WINDOW_SECONDS


def _arrival_user_key(row) -> Optional[str]:
    """Stable per-viewer key: ``user_id`` when present, else the username.

    The wire's member frames do not always carry a top-level ``user_id`` (which
    is why the in-memory probe once exported an empty map), so a row that only
    has a username still counts as one viewer. The ``name:`` prefix keeps the
    two namespaces from colliding.
    """
    if row["user_id"]:
        return str(row["user_id"])
    if row["username"]:
        return "name:" + str(row["username"])
    return None


def _parse_arrival_window(stream, since, until, last) -> dict:
    """Window for ``/api/events/arrivals``, reusing the feed's validators.

    Default is the last 24 h. ``last`` (``30m``, ``7d``) is a shortcut for
    ``since=now-last``; it is refused together with an explicit ``since`` so the
    window is never ambiguous. ``until`` is a ceiling, so pinning it to now is a
    clamp and not an error.
    """
    now = time.time()
    since_value = None if since is None else _parse_float("since", since)
    until_value = None if until is None else _parse_float("until", until)

    if last is not None:
        if since_value is not None:
            _bad("last and since are mutually exclusive")
        match = _LAST_PATTERN.fullmatch(last)
        if match is None:
            _bad("last must look like 30m or 7d")
        seconds = int(match.group(1)) * _UNIT_SECONDS[match.group(2)]
        if seconds > _MAX_WINDOW_SECONDS:
            _bad("last must be 7d or less")
        since_value = now - seconds
        until_value = now

    if until_value is None:
        until_value = now
    if until_value > now:
        until_value = now
    if since_value is None:
        since_value = until_value - _ARRIVAL_DEFAULT_WINDOW_SECONDS
    if not (since_value < until_value):
        _bad("since must be before until")

    return {"stream": _opt_text(stream), "since": since_value, "until": until_value}


def _hour_floor(timestamp: float) -> int:
    return int(timestamp // 3600) * 3600


def build_where(filters) -> tuple[str, dict]:
    """One ``WHERE`` clause for the feed and the stats roll-up alike."""
    clauses: List[str] = []
    params: dict = {}

    if filters["stream"] is not None:
        clauses.append("stream_id = :stream")
        params["stream"] = filters["stream"]

    if filters["types"]:
        placeholders = []
        for index, value in enumerate(filters["types"]):
            key = f"type_{index}"
            placeholders.append(f":{key}")
            params[key] = value
        clauses.append(f"event_type IN ({', '.join(placeholders)})")

    if filters["user_id"] is not None:
        clauses.append("user_id = :user_id")
        params["user_id"] = filters["user_id"]

    if filters["user"] is not None:
        clauses.append(f"{_USER_BLOB} LIKE :user ESCAPE '\\'")
        params["user"] = "%" + _escape_like(filters["user"].lower()) + "%"

    if filters["q"] is not None:
        clauses.append(f"({_COMMENT}) LIKE :q ESCAPE '\\'")
        params["q"] = "%" + _escape_like(filters["q"]) + "%"

    if filters["gifts"]:
        placeholders = []
        for index, value in enumerate(filters["gifts"]):
            key = f"gift_{index}"
            placeholders.append(f":{key}")
            params[key] = value
        clauses.append(f"({_GIFT_NAME}) IN ({', '.join(placeholders)})")

    if filters["min_diamonds"] is not None:
        clauses.append(f"({_DIAMONDS}) >= :min_diamonds")
        params["min_diamonds"] = filters["min_diamonds"]
    if filters["max_diamonds"] is not None:
        clauses.append(f"({_DIAMONDS}) <= :max_diamonds")
        params["max_diamonds"] = filters["max_diamonds"]

    if filters["min_repeat"] is not None:
        clauses.append(f"({_REPEAT}) >= :min_repeat")
        params["min_repeat"] = filters["min_repeat"]
    if filters["max_repeat"] is not None:
        clauses.append(f"({_REPEAT}) <= :max_repeat")
        params["max_repeat"] = filters["max_repeat"]

    if filters["min_like"] is not None:
        clauses.append(f"({_LIKE}) >= :min_like")
        params["min_like"] = filters["min_like"]
    if filters["max_like"] is not None:
        clauses.append(f"({_LIKE}) <= :max_like")
        params["max_like"] = filters["max_like"]

    if filters["is_command"] is not None:
        # Only a chat comment can carry the key; the explicit type keeps the
        # filter honest when another type was also requested.
        clauses.append("event_type = 'chat'")
        if filters["is_command"]:
            clauses.append(f"({_IS_COMMAND}) = 1")
        else:
            clauses.append(f"({_IS_COMMAND}) IS NOT 1")

    if filters["since"] is not None:
        clauses.append("timestamp >= :since")
        params["since"] = filters["since"]
    if filters["until"] is not None:
        clauses.append("timestamp <= :until")
        params["until"] = filters["until"]

    if not clauses:
        return "", params
    return "WHERE " + " AND ".join(clauses), params


def _and(where_sql: str, extra: str) -> str:
    return f"{where_sql} AND {extra}" if where_sql else f"WHERE {extra}"


def _resolve_window(filters, now: float) -> bool:
    """Pin the reporting window and write it back into ``filters``.

    Returns whether the window had to be capped. Shared by /stats and /gifts so
    the two can never report different windows for the same query string, and the
    caller must call it before ``build_where`` so the window reaches the SQL.
    """
    window_since = filters["since"]
    window_until = filters["until"]
    capped = False

    if window_since is None and window_until is None:
        window_until = now
        window_since = window_until - _DEFAULT_WINDOW_SECONDS
    elif window_until is None:
        window_until = now
    elif window_since is None:
        window_since = window_until - _DEFAULT_WINDOW_SECONDS

    if window_until > now:
        window_until = now
        capped = True
    if (window_until - window_since) > _MAX_WINDOW_SECONDS:
        capped = True

    filters["since"] = window_since
    filters["until"] = window_until
    return capped


@page_router.get("/events", response_class=HTMLResponse, include_in_schema=False)
async def event_log_page(request: Request):
    """Serve the log page; the data it shows comes from /api/events and /ws.

    A scoped caller gets the same page with its own stream pinned: the switcher
    is hidden and the initial state is the stream the scope names, never the
    first enabled stream. An operator, or an unscoped caller while both
    ``TIKBOX_REQUIRE_SCOPE`` and ``TIKBOX_EVENTS_REQUIRE_SESSION`` are off, gets
    the file untouched -- today's page.
    """
    if not EVENTS_PAGE.is_file():
        raise HTTPException(status_code=404, detail="event log page is missing")
    scope = scoping.resolve_scope(request, purpose=scoping.PURPOSE_APP)
    if scope.is_none() and config.events_require_session():
        # Same landing a JSON route's 401 sends a browser to: the login redirect.
        return RedirectResponse("/stream/login?next=/events", status_code=302)
    if scope.is_stream():
        return HTMLResponse(
            _pinned_page(scope.stream_id), headers={"Cache-Control": "no-store"}
        )
    return FileResponse(EVENTS_PAGE, headers={"Cache-Control": "no-store"})


@page_router.get("/gifts", response_class=HTMLResponse, include_in_schema=False)
async def gifts_page(request: Request):
    """Serve the gift accounting page; its data comes from ``/api/gifts/*``.

    The gate is ``event_log_page``'s, line for line: a scoped caller gets the
    page with their stream pinned and the switcher hidden, an operator or an
    unscoped caller (while the session gate is off) gets the file, and an
    anonymous caller while it is on is sent to the login. ``events_require_session``
    -- not the raw ``TIKBOX_REQUIRE_SCOPE`` flag -- so this page follows the same
    boundary as ``/events`` when only ``TIKBOX_EVENTS_REQUIRE_SESSION`` is set,
    which is the shape production runs.
    """
    if not GIFTS_PAGE.is_file():
        raise HTTPException(status_code=404, detail="gift accounting page is missing")
    scope = scoping.resolve_scope(request, purpose=scoping.PURPOSE_APP)
    if scope.is_none() and config.events_require_session():
        return RedirectResponse("/stream/login?next=/gifts", status_code=302)
    if scope.is_stream():
        return HTMLResponse(
            _pinned_page(scope.stream_id, GIFTS_PAGE), headers={"Cache-Control": "no-store"}
        )
    return FileResponse(GIFTS_PAGE, headers={"Cache-Control": "no-store"})


#: Hides the stream picker when the page is pinned; both nodes are matched by
#: the markup events.html already ships (see the picker block in that file).
_PIN_STYLE = '<style>#stream,label[for="stream"]{display:none !important}</style>'


def _pinned_page(stream_id: str, page: Path = None) -> str:
    """``events.html`` with the stream pre-pinned and the switcher hidden.

    The page takes its initial stream from ``location.search`` (see the inline
    script), so pinning means replacing the URL *before* that script runs. No
    frontend edit and no second template that could drift: the served file is
    the one in the repo, plus one style block and one small script. A scoped
    caller cannot widen it either, because /api/events refuses ``?stream=``
    other than its own for the same scope.
    """
    text = (page or EVENTS_PAGE).read_text(encoding="utf-8")
    pin = (
        _PIN_STYLE
        + "<script>(function(){var id="
        + json.dumps(stream_id)
        + ";try{var u=new URL(location.href);u.searchParams.set('stream',id);"
        "history.replaceState(null,'',u.toString());}catch(e){}})();</script>"
    )
    return text.replace("</head>", pin + "</head>", 1)


def _read_scope(request: Request):
    """Resolve the caller's read scope for every ``/api/events`` route.

    ``TIKBOX_REQUIRE_SCOPE`` and ``TIKBOX_EVENTS_REQUIRE_SESSION`` off (the
    default) means **no new refusals** for a caller with no credential -- never
    "no filtering": the scope is still resolved and still used to narrow (see
    :func:`_scoped_stream`), so a code session already reads only its stream. It
    only means that an anonymous request keeps exactly today's answer. Either
    switch on makes an anonymous read a 401 "login required", which is what the
    edge relies on when it exempts the log from Google.

    An overlay **key** is a different case and is refused in both modes: these
    routes are the operator event log, and a key is not a credential for it
    (the same rule ``exports.py`` applies). The key still verifies under the
    overlay purpose, so a non-NONE scope there means "a valid key was sent".
    """
    scope = scoping.resolve_scope(request, purpose=scoping.PURPOSE_APP)
    if not scope.is_none():
        return scope
    if not scoping.resolve_scope(request, purpose=scoping.PURPOSE_OVERLAY).is_none():
        raise HTTPException(
            status_code=403, detail="An overlay key may not read the event log"
        )
    if config.events_require_session():
        raise HTTPException(status_code=401, detail="login required")
    return scope


def _scoped_stream(scope, requested: Optional[str]) -> Optional[str]:
    """``requested`` narrowed to ``scope``; ``None`` stays "every stream".

    An ALL scope (operator) keeps today's meaning exactly. A stream scope is
    applied through :func:`scoping.apply`, which answers 403 -- never a silent
    fallback -- when the caller asks for a stream it does not own.
    """
    if scope.is_stream():
        return scoping.apply(scope, requested)
    return requested



# NOTE: this GET is intentionally unauthenticated. It is read-only, exposes no
# control surface, and the overlay/Stream Deck clients that poll it cannot attach
# a header. The real boundary is the network layer: uvicorn binds 127.0.0.1 only
# (see package.json) and a reverse proxy terminates auth in front of the backend.
@router.get("", response_model=List[dict])
async def list_events(
    response: Response,
    request: Request = None,
    stream: Optional[str] = Query(None, description="Limit to one stream; omit for all streams"),
    event_type: Optional[List[str]] = Query(None, description="Repeatable or comma-separated"),
    user_id: Optional[str] = Query(None, description="Exact user id"),
    user: Optional[str] = Query(None, description="Case-insensitive name/id substring"),
    q: Optional[str] = Query(None, description="Case-insensitive comment substring; implies chat"),
    gift: Optional[List[str]] = Query(None, description="Repeatable exact gift name"),
    min_diamonds: Optional[str] = Query(None),
    max_diamonds: Optional[str] = Query(None),
    min_repeat: Optional[str] = Query(None),
    max_repeat: Optional[str] = Query(None),
    min_like: Optional[str] = Query(None),
    max_like: Optional[str] = Query(None),
    since: Optional[str] = Query(None, description="Epoch seconds"),
    until: Optional[str] = Query(None, description="Epoch seconds; clamped to now"),
    last: Optional[str] = Query(None, description="Window like 30m or 7d"),
    is_command: Optional[str] = Query(None, description="true or false"),
    order: Optional[str] = Query(None, description="asc or desc (default desc)"),
    limit: Optional[str] = Query(None, description="1..200 (default 50)"),
    cursor: Optional[str] = Query(None, description="Opaque keyset cursor"),
):
    """Filtered event feed. The body stays a bare array; the next page's cursor
    rides in ``X-Next-Cursor``."""
    if request is not None:  # the streamer page calls this directly, already
        stream = _scoped_stream(_read_scope(request), stream)  # narrowed by principal
    filters = _parse_filters(
        stream=stream, event_type=event_type, user_id=user_id, user=user, q=q,
        gift=gift, min_diamonds=min_diamonds, max_diamonds=max_diamonds,
        min_repeat=min_repeat, max_repeat=max_repeat, min_like=min_like,
        max_like=max_like, since=since, until=until, last=last,
        is_command=is_command, order=order, limit=limit, cursor=cursor,
    )
    page_size = filters["limit"] if filters["limit"] is not None else _DEFAULT_LIMIT
    direction = "ASC" if filters["order"] == "asc" else "DESC"

    where_sql, params = build_where(filters)

    cursor_value = filters["cursor"]
    if cursor_value is not None:
        comparator = "<" if direction == "DESC" else ">"
        predicate = (
            f"(timestamp {comparator} :cur_ts OR "
            f"(timestamp = :cur_ts AND id {comparator} :cur_id))"
        )
        where_sql = _and(where_sql, predicate)
        params["cur_ts"] = cursor_value[0]
        params["cur_id"] = cursor_value[1]

    params["fetch_limit"] = page_size + 1
    sql = (
        f"SELECT * FROM events {where_sql} "
        f"ORDER BY timestamp {direction}, id {direction} LIMIT :fetch_limit"
    )

    conn = get_connection()
    try:
        cursor = conn.cursor()
        cursor.execute(sql, params)
        rows = cursor.fetchall()

        next_cursor = None
        if len(rows) > page_size:
            rows = rows[:page_size]
            last_row = rows[-1]
            next_cursor = _encode_cursor(last_row["timestamp"], last_row["id"])

        result = []
        for row in rows:
            raw = _safe_payload(row["raw_payload"])
            stored_source = None
            if isinstance(raw, dict):
                data = raw.get("data")
                if isinstance(data, dict):
                    stored_source = data.get("name_source")
            named = bool((row["username"] or "").strip())
            result.append({
                "id": row["id"],
                "event_type": row["event_type"],
                "timestamp": row["timestamp"],
                "user_id": row["user_id"],
                "username": row["username"],
                "display_name": row["display_name"],
                "raw_payload": raw,
                "processed": bool(row["processed"]),
                "stream_id": row["stream_id"],
                # Where the name on this row came from. The daemon writes
                # `roster`/`frame` into data.name_source; `history` is filled
                # by resolve_page_names below; `none` means genuinely
                # nameless. Never a guess.
                "name_source": (
                    stored_source
                    or ("frame" if named else "none")
                ),
            })
        if next_cursor is not None:
            response.headers["X-Next-Cursor"] = next_cursor
        # Fill empty usernames from names we already store for that uid. One
        # batched query for the whole page, never one per row; a row that stays
        # nameless is still emitted with name_source "none".
        resolve_page_names(conn, result)
        # One batched lookup for the whole page, not one per row. The state is
        # OUR inference from this stream's gift history (source: "inferred"),
        # never TikTok's own "heart available" flag -- the wire has no such flag.
        states = fetch_states(conn, filters["stream"], [row["user_id"] for row in rows])
        for item in result:
            item["heart_me"] = state_for(states, item["user_id"])
        return result
    finally:
        conn.close()


@router.get("/stats")
async def events_stats(
    request: Request = None,
    stream: Optional[str] = Query(None),
    event_type: Optional[List[str]] = Query(None),
    user_id: Optional[str] = Query(None),
    user: Optional[str] = Query(None),
    q: Optional[str] = Query(None),
    gift: Optional[List[str]] = Query(None),
    min_diamonds: Optional[str] = Query(None),
    max_diamonds: Optional[str] = Query(None),
    min_repeat: Optional[str] = Query(None),
    max_repeat: Optional[str] = Query(None),
    min_like: Optional[str] = Query(None),
    max_like: Optional[str] = Query(None),
    since: Optional[str] = Query(None),
    until: Optional[str] = Query(None),
    last: Optional[str] = Query(None),
    is_command: Optional[str] = Query(None),
):
    """Aggregate the same filtered set the feed would return.

    Shares ``build_where`` with ``list_events`` so a count here and a row there
    can never describe different sets. ``total`` is the sum of ``by_type`` so the
    keys and the headline always agree.
    """
    if request is not None:  # the streamer page calls this directly, already
        stream = _scoped_stream(_read_scope(request), stream)  # narrowed by principal
    filters = _parse_filters(
        stream=stream, event_type=event_type, user_id=user_id, user=user, q=q,
        gift=gift, min_diamonds=min_diamonds, max_diamonds=max_diamonds,
        min_repeat=min_repeat, max_repeat=max_repeat, min_like=min_like,
        max_like=max_like, since=since, until=until, last=last,
        is_command=is_command, order=None, limit=None, cursor=None,
    )

    now = time.time()
    capped = _resolve_window(filters, now)

    where_sql, params = build_where(filters)

    conn = get_connection()
    try:
        cursor = conn.cursor()

        cursor.execute(
            f"SELECT event_type, COUNT(*) AS n FROM events {where_sql} "
            "GROUP BY event_type",
            params,
        )
        by_type = {name: 0 for name in _EVENT_TYPES}
        for row in cursor.fetchall():
            if row["event_type"] in by_type:
                by_type[row["event_type"]] = row["n"]
        total = sum(by_type.values())

        like_where = _and(where_sql, "event_type = 'like'")
        cursor.execute(
            f"SELECT COALESCE(SUM({_LIKE}), 0) AS n FROM events {like_where}",
            params,
        )
        like_increment_total = cursor.fetchone()["n"] or 0

        cursor.execute(
            f"SELECT MAX({_TOTAL_LIKES}) AS n FROM events {like_where}",
            params,
        )
        like_room_max = cursor.fetchone()["n"]

        gift_where = _and(
            where_sql,
            f"event_type = 'gift' AND ({_GIFT_NAME}) IS NOT NULL "
            f"AND ({_GIFT_NAME}) != ''",
        )
        cursor.execute(
            f"SELECT ({_GIFT_NAME}) AS gift_name, COUNT(*) AS frames, "
            f"COALESCE(SUM({_DIAMONDS}), 0) AS diamonds, "
            f"COALESCE(SUM({_REPEAT}), 0) AS repeat_sum "
            f"FROM events {gift_where} GROUP BY gift_name "
            "ORDER BY frames DESC, diamonds DESC LIMIT 8",
            params,
        )
        by_gift = [dict(row) for row in cursor.fetchall()]
    finally:
        conn.close()

    return {
        "total": total,
        "by_type": by_type,
        "like_increment_total": int(like_increment_total),
        "like_room_max": like_room_max,
        "by_gift": by_gift,
        "range": {"since": float(filters["since"]), "until": float(filters["until"])},
        "capped": capped,
    }


# Gift accounting. Read-only and unauthenticated for the same reason /stats is
# (see the NOTE above list_events). It exists because the stats block above says
# how many gift frames a room saw and nothing about what they were worth, and
# pricing diamonds in the browser is how two clients end up disagreeing.
@router.get("/gifts")
async def events_gifts(
    request: Request = None,
    stream: Optional[str] = Query(None, description="Limit to one stream; omit for all streams"),
    event_type: Optional[List[str]] = Query(None, description="Validated, then forced to gift"),
    user_id: Optional[str] = Query(None, description="Exact user id"),
    user: Optional[str] = Query(None, description="Substring of username, display name or user id"),
    q: Optional[str] = Query(None, description="Substring of the gift name"),
    gift: Optional[List[str]] = Query(None, description="Repeatable or comma-separated"),
    min_diamonds: Optional[str] = Query(None),
    max_diamonds: Optional[str] = Query(None),
    min_repeat: Optional[str] = Query(None),
    max_repeat: Optional[str] = Query(None),
    min_like: Optional[str] = Query(None),
    max_like: Optional[str] = Query(None),
    since: Optional[str] = Query(None),
    until: Optional[str] = Query(None),
    last: Optional[str] = Query(None, description="30m, 6h, 7d; default 24h window"),
    gifter_limit: Optional[str] = Query(None, description="1..100 (default 25)"),
    gifter_offset: Optional[str] = Query(None, description="Rows to skip in by_gifter"),
):
    """What a room's gifts were worth over the window, priced server-side.

    Same validator and the same ``build_where`` as ``/stats``, so a frame counted
    here is a frame counted there. ``event_type`` is accepted for query-string
    compatibility and then forced to ``gift``: the tokens are still validated (an
    unknown one is a 400) but no other type can narrow or widen the answer.

    Diamonds are only ever taken from a real JSON number. The guarded ``_DIAMONDS``
    expression is NULL for a missing, absent or non-numeric price, so SUM skips it
    and ``unknown_price_frames`` counts it: such a frame contributes 0 diamonds
    and is reported, never quietly priced as a free gift.

    The totals sum ``diamond_count`` once per stored frame and deliberately do NOT
    multiply it by ``repeat_count``. ``repeat_count`` is the streak's running
    total (see actions_engine), so a 5x combo arrives as frames carrying 1, 2, 3,
    4, 5 and multiplying each frame would bill the same diamonds several times.
    ``repeat_sum`` is reported beside the diamonds so combo length stays visible
    without inflating the payout.

    Money is a range, never a single number dressed as fact. TikTok publishes no
    diamond-to-dollar rate (its virtual-items policy says diamonds are not money),
    so ``est_payout_usd`` is the configured midpoint estimate, ``_low_usd`` and
    ``_high_usd`` bracket the spread, each is echoed with the rate that produced
    it, and ``rate_label`` says so in words. What viewers spent is a different,
    wider estimate: a gift's catalogue value is ~1 coin per diamond, but a coin
    sells for about $0.0105 on web and up to ~$0.0152 in-app, hence
    ``est_gift_cost_low_usd``/``est_gift_cost_high_usd`` under their own label.
    Every by_gift and by_gifter row carries the same three payout fields, so the
    rows add up to the headline.

    ``by_gift`` is a top list of 20 names with a ``more`` count for the remainder;
    ``by_gifter`` pages over all of them and reports ``by_gifter_total`` so a
    client can say "37 gifters" without downloading 37 rows. Gifters are keyed by
    ``COALESCE(user_id, username)``, so two people sharing a display name stay
    two people, and a frame is attributed to its user id whenever the payload has
    one.
    """
    # Validate the caller's types (so a typo is still a 400), then ignore them:
    # this route answers for gifts only.
    _parse_event_types(event_type)

    if request is not None:
        stream = _scoped_stream(_read_scope(request), stream)
    filters = _parse_filters(
        stream=stream, event_type=["gift"], user_id=user_id, user=user, q=None,
        gift=gift, min_diamonds=min_diamonds, max_diamonds=max_diamonds,
        min_repeat=min_repeat, max_repeat=max_repeat, min_like=min_like,
        max_like=max_like, since=since, until=until, last=last,
        is_command=None, order=None, limit=None, cursor=None,
    )
    capped = _resolve_window(filters, time.time())

    q_text = _opt_text(q)
    where_sql, params = build_where(filters)
    if q_text is not None:
        # A gift frame carries no comment, so the free-text box matches the one
        # text field a gift has: its stored name.
        where_sql = _and(
            where_sql,
            f"lower(coalesce({_GIFT_NAME}, '')) LIKE :gift_q ESCAPE '\\'",
        )
        params["gift_q"] = "%" + _escape_like(q_text.lower()) + "%"

    default_limit = min(max(config.GIFTER_LIMIT_DEFAULT, 1), _GIFTER_LIMIT_MAX)
    if gifter_limit is None or gifter_limit.strip() == "":
        limit_n = default_limit
    else:
        limit_n = _parse_int("gifter_limit", gifter_limit)
        if limit_n < 1 or limit_n > _GIFTER_LIMIT_MAX:
            _bad(f"gifter_limit must be between 1 and {_GIFTER_LIMIT_MAX}")

    if gifter_offset is None or gifter_offset.strip() == "":
        offset_n = 0
    else:
        offset_n = _parse_int("gifter_offset", gifter_offset)
        if offset_n < 0:
            _bad("gifter_offset must not be negative")

    rate = float(config.USD_PER_DIAMOND)
    rate_low = float(config.USD_PER_DIAMOND_LOW)
    rate_high = float(config.USD_PER_DIAMOND_HIGH)
    gift_where = _and(where_sql, f"{_GIFT_NAME} IS NOT NULL")

    conn = get_connection()
    try:
        cursor = conn.cursor()

        cursor.execute(
            "SELECT COUNT(*) AS frames, "
            f"COALESCE(SUM({_DIAMONDS}), 0) AS diamonds, "
            f"COALESCE(SUM({_REPEAT}), 0) AS repeat_sum, "
            f"COALESCE(SUM(CASE WHEN {_DIAMONDS} IS NULL THEN 1 ELSE 0 END), 0) "
            "AS unknown_price_frames, "
            "COUNT(DISTINCT COALESCE(user_id, username)) AS unique_gifters "
            f"FROM events {where_sql}",
            params,
        )
        totals = cursor.fetchone()

        cursor.execute(
            f"SELECT {_GIFT_NAME} AS gift_name, COUNT(*) AS frames, "
            f"COALESCE(SUM({_REPEAT}), 0) AS repeat_sum, "
            f"COALESCE(SUM({_DIAMONDS}), 0) AS diamonds, "
            "COUNT(DISTINCT COALESCE(user_id, username)) AS gifters, "
            "MAX(timestamp) AS last_at "
            f"FROM events {gift_where} "
            "GROUP BY gift_name "
            "ORDER BY diamonds DESC, frames DESC, gift_name ASC "
            f"LIMIT {_GIFT_TOP}",
            params,
        )
        by_gift = [dict(row) for row in cursor.fetchall()]

        # COUNT(DISTINCT expr) ignores NULL, so a frame with no gift name at all
        # is left out of the top list's denominator instead of inventing a name.
        cursor.execute(
            f"SELECT COUNT(DISTINCT {_GIFT_NAME}) AS n FROM events {where_sql}",
            params,
        )
        by_gift_total = int(cursor.fetchone()["n"] or 0)

        cursor.execute(
            "SELECT MAX(user_id) AS user_id, MAX(username) AS username, "
            "MAX(display_name) AS display_name, COUNT(*) AS gifts, "
            f"COALESCE(SUM({_DIAMONDS}), 0) AS diamonds, "
            "MAX(timestamp) AS last_at "
            f"FROM events {where_sql} "
            "GROUP BY COALESCE(user_id, username) "
            "ORDER BY diamonds DESC, gifts DESC, COALESCE(user_id, username) ASC "
            "LIMIT :gifter_limit OFFSET :gifter_offset",
            {**params, "gifter_limit": limit_n, "gifter_offset": offset_n},
        )
        by_gifter = [dict(row) for row in cursor.fetchall()]
    finally:
        conn.close()

    def _count(value) -> int:
        # diamond_count may be stored as a real (5.0); the contract is integers.
        return int(round(float(value or 0)))

    def _payouts(diamonds: int) -> dict:
        """The three payout estimates for one diamond total, rounded to cents.

        Same three constants for the headline and for every row, so a client can
        add the rows up and land on the total.
        """
        return {
            "est_payout_usd": round(float(diamonds) * rate, 2),
            "est_payout_low_usd": round(float(diamonds) * rate_low, 2),
            "est_payout_high_usd": round(float(diamonds) * rate_high, 2),
        }

    frames = _count(totals["frames"])
    diamonds = _count(totals["diamonds"])
    unique_gifters = _count(totals["unique_gifters"])

    for row in by_gift:
        row["frames"] = _count(row["frames"])
        row["repeat_sum"] = _count(row["repeat_sum"])
        row["diamonds"] = _count(row["diamonds"])
        row["gifters"] = _count(row["gifters"])
        row.update(_payouts(row["diamonds"]))

    for row in by_gifter:
        row["gifts"] = _count(row["gifts"])
        row["diamonds"] = _count(row["diamonds"])
        row.update(_payouts(row["diamonds"]))

    return {
        "window": {
            "since": float(filters["since"]),
            "until": float(filters["until"]),
            "capped": capped,
        },
        "totals": {
            "frames": frames,
            "diamonds": diamonds,
            "unique_gifters": unique_gifters,
            **_payouts(diamonds),
            "usd_per_diamond": rate,
            "usd_per_diamond_low": rate_low,
            "usd_per_diamond_high": rate_high,
            "unknown_price_frames": _count(totals["unknown_price_frames"]),
            "rate_label": _RATE_LABEL,
            "est_gift_cost_low_usd": round(float(diamonds) * _COIN_USD_LOW, 2),
            "est_gift_cost_high_usd": round(float(diamonds) * _COIN_USD_HIGH, 2),
            "gift_cost_label": _GIFT_COST_LABEL,
        },
        "by_gift": by_gift,
        "by_gift_total": by_gift_total,
        "more": max(0, by_gift_total - len(by_gift)),
        "by_gifter": by_gifter,
        "by_gifter_total": unique_gifters,
    }


@router.get("/arrivals")
def get_arrivals(
    request: Request = None,
    stream: Optional[str] = Query(None, description="Limit to one stream; omit for all streams"),
    since: Optional[str] = Query(None, description="Window start, epoch seconds"),
    until: Optional[str] = Query(None, description="Window end, epoch seconds (clamped to now)"),
    last: Optional[str] = Query(None, description="Shortcut window: 30m, 6h, 7d (max 7d)"),
):
    """Arrival sources over a window, from durable member frames.

    Every number here counts **observed entries**, not viewers: ``share`` is the
    share of observed entries, not of concurrent viewers, so it says what part
    of the arrivals we saw came through a given surface — never how many people
    were watching. ``unique_users`` is a per-source distinct count keyed on
    ``user_id`` and, when the wire omitted it, on the username.

    ``recommended`` groups the For-You surfaces (see
    ``_RECOMMENDED_SOURCE_PREFIXES``); ``unlabelled`` is every entry whose
    ``clientEnterSource`` carried no label: a source that is ``null`` (absent on
    the wire) or the literal string ``'unknown'`` (case-insensitive), which
    means the same thing to a reader. Neither is guessed into a label, and the
    ``unknown`` row stays in ``by_source`` so the summary and the table agree.
    """
    window = _parse_arrival_window(
        _scoped_stream(_read_scope(request), stream) if request is not None else stream,
        since, until, last,
    )
    rows = fetch_arrivals(window["stream"], window["since"], window["until"])

    total = len(rows)
    all_users = set()
    by_source: dict = {}
    by_client: dict = {}
    followers = {"follower": 0, "non_follower": 0, "unknown": 0}
    recommended_entries = 0
    recommended_users = set()
    recommended_sources: dict = {}
    unlabelled_entries = 0
    hourly_counts: dict = {}

    for row in rows:
        key = _arrival_user_key(row)
        if key is not None:
            all_users.add(key)

        source = row["source"]
        bucket = by_source.setdefault(source, {"entries": 0, "users": set()})
        bucket["entries"] += 1
        if key is not None:
            bucket["users"].add(key)

        client_type = row["client_type"]
        by_client[client_type] = by_client.get(client_type, 0) + 1

        if row["is_follower"] is None:
            followers["unknown"] += 1
        elif row["is_follower"]:
            followers["follower"] += 1
        else:
            followers["non_follower"] += 1

        # A null source and the literal "unknown" are the same fact said two
        # ways: TikTok did not tell us. Counting only the null rows made the
        # summary disagree with the table, which lists "unknown" as its own
        # (honest) row, so both land here. Case-insensitive because the wire
        # has sent "Unknown" too.
        if source is None or source.strip().lower() == "unknown":
            unlabelled_entries += 1
        elif source.startswith(_RECOMMENDED_SOURCE_PREFIXES):
            recommended_entries += 1
            recommended_sources[source] = recommended_sources.get(source, 0) + 1
            if key is not None:
                recommended_users.add(key)

        hour = _hour_floor(float(row["timestamp"]))
        hourly_counts[hour] = hourly_counts.get(hour, 0) + 1

    def _share(count: int) -> float:
        return round(count / total, 3) if total else 0.0

    start_hour = _hour_floor(window["since"])
    end_hour = _hour_floor(window["until"])
    hourly = []
    hour = start_hour
    while hour <= end_hour:
        label = time.strftime("%Y-%m-%dT%H:00:00Z", time.gmtime(hour))
        hourly.append({"hour": label, "entries": hourly_counts.get(hour, 0)})
        hour += 3600

    return {
        "window": {
            "stream": window["stream"],
            "since": window["since"],
            "until": window["until"],
            "seconds": window["until"] - window["since"],
        },
        "total": total,
        "unique_users": len(all_users),
        "by_source": [
            {"source": source, "entries": bucket["entries"], "users": len(bucket["users"])}
            for source, bucket in sorted(
                by_source.items(),
                key=lambda item: (-item[1]["entries"], item[0] or ""),
            )
        ],
        "by_client_type": [
            {"client_type": client_type, "entries": entries}
            for client_type, entries in sorted(
                by_client.items(),
                key=lambda item: (-item[1], item[0] or ""),
            )
        ],
        "followers": followers,
        "recommended": {
            "entries": recommended_entries,
            "users": len(recommended_users),
            "share": _share(recommended_entries),
            "sources": [
                source
                for source, _ in sorted(
                    recommended_sources.items(), key=lambda item: (-item[1], item[0])
                )
            ],
        },
        "unlabelled": {
            "entries": unlabelled_entries,
            "share": _share(unlabelled_entries),
        },
        "hourly": hourly,
    }
