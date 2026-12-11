"""Inferred Heart Me state for a viewer, built from this app's own gift history.

TikTok's wire does not say whether a viewer has a heart available today. One
captured room populated ``User.fansClub``/``fansClubInfo`` on 0 of 248 user
slots, and no other field expresses "heart available today", so there is
nothing to read. What *is* observable is the Heart Me gift itself
(``gift_id 7934``): every send we recorded is evidence that the viewer had a
heart and spent it. Everything here is therefore OUR inference from OUR
history, never TikTok's state, and every payload carries
``source: "inferred"`` so no client can present it as the platform's answer.

The day boundary is UTC, not the viewer's local midnight. TikTok's own reset
time is unknowable from the wire, and a wrong local reset silently moves a
heart between "today" and "earlier" -- a stated UTC boundary is the smaller
error, so ``day_boundary: "UTC"`` rides along in every state object.

Matching is by id, never by display name: the gift name can be renamed or
localised. The name check exists only as a fallback for a frame with no id at
all, and it logs whenever id and name disagree so the drift stays visible.
"""

import logging
import time
from datetime import datetime, timezone

logger = logging.getLogger("tikbox.heart_me")

#: The gift whose sends we count. An id is stable; a name is not.
HEART_ME_GIFT_ID = 7934
#: Fallback only, case-folded, for a frame that carried no gift id.
HEART_ME_GIFT_NAME = "heart me"

#: Stated on every state object; see the module docstring for why UTC.
DAY_BOUNDARY = "UTC"

_SCHEMA = (
    """
    CREATE TABLE IF NOT EXISTS viewer_heart_me (
        stream_id TEXT NOT NULL DEFAULT 'default',
        user_id TEXT NOT NULL,
        last_heart_me_at REAL,
        send_count INTEGER NOT NULL DEFAULT 0,
        PRIMARY KEY (stream_id, user_id)
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_viewer_heart_me_time "
    "ON viewer_heart_me (stream_id, last_heart_me_at)",
)

_UPSERT = (
    "INSERT INTO viewer_heart_me (stream_id, user_id, last_heart_me_at, send_count) "
    "VALUES (?, ?, ?, 1) "
    "ON CONFLICT(stream_id, user_id) DO UPDATE SET "
    "last_heart_me_at = MAX(viewer_heart_me.last_heart_me_at, excluded.last_heart_me_at), "
    "send_count = viewer_heart_me.send_count + 1"
)

# A stored gift row can carry the id as an integer, a real or a numeric string.
# A non-numeric string casts to 0, so it can never equal the id. The name branch
# is entered only when the id is absent from the payload.
_GIFT_ID_EXPR = (
    "CASE WHEN json_valid(raw_payload) AND "
    "json_type(raw_payload, '$.data.gift_id') IN ('integer', 'real', 'text') "
    "THEN CAST(json_extract(raw_payload, '$.data.gift_id') AS INTEGER) END"
)
_GIFT_NAME_EXPR = (
    "CASE WHEN json_valid(raw_payload) "
    "THEN json_extract(raw_payload, '$.data.gift_name') END"
)


def init_schema(conn) -> None:
    """Idempotent DDL, called from ``db.init_db`` on every start."""
    for statement in _SCHEMA:
        conn.execute(statement)


def _as_gift_id(value):
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    try:
        return int(str(value).strip())
    except (TypeError, ValueError):
        return None


def _is_heart_me_name(name) -> bool:
    return isinstance(name, str) and name.strip().casefold() == HEART_ME_GIFT_NAME


def record_heart_me(conn, event) -> bool:
    """Upsert one gift event into ``viewer_heart_me``; True when it counted.

    Called from the single event writer (``record_event_in_db``), so the live
    ingest socket and the simulator share one rule. Matching is by id only;
    the name is consulted when the id is missing and logs on disagreement.
    """
    if getattr(event, "event_type", None) != "gift":
        return False
    data = getattr(event, "data", None) or {}
    gift_id = _as_gift_id(data.get("gift_id"))
    name = data.get("gift_name")
    name_match = _is_heart_me_name(name)

    if gift_id is None:
        if not name_match:
            return False
        # No id at all: count on the name, and say so -- if the id shows up in
        # a later frame with a different name we have already logged the drift.
        logger.warning(
            "Heart Me counted by name only (no gift_id in the frame): %r", name
        )
    elif gift_id != HEART_ME_GIFT_ID:
        if name_match:
            # Id wins: a renamed/localised label must not inflate the count, and
            # a name that says Heart Me under another id is worth a line in the log.
            logger.warning(
                "gift_id %s disagrees with gift_name %r; not counted as Heart Me",
                gift_id, name,
            )
        return False
    elif name and not name_match:
        logger.warning(
            "gift_id %s disagrees with gift_name %r; counted by id", gift_id, name
        )

    user_id = getattr(event, "user_id", None)
    if user_id in (None, ""):
        return False
    stream_id = getattr(event, "stream_id", None) or "default"
    timestamp = getattr(event, "timestamp", None)
    conn.execute(
        _UPSERT,
        (str(stream_id), str(user_id), float(timestamp if timestamp is not None else time.time())),
    )
    return True


def _tz_label(tz) -> str:
    try:
        return tz.tzname(datetime.now(tz)) or DAY_BOUNDARY
    except Exception:  # a caller's exotic tzinfo must not break a read
        return DAY_BOUNDARY


def heart_me_state(last_at, now=None, tz=timezone.utc) -> dict:
    """One viewer's inferred state; the single place the classification lives.

    ``never`` (no row), ``sent_today`` (last send on the current day) or
    ``sent_earlier`` (an earlier day, with ``days_since`` and ``last_sent``).
    Always an object -- never ``None`` -- so clients do not need two shapes.
    A future timestamp (clock skew) clamps to ``sent_today`` rather than
    producing a negative ``days_since``.
    """
    now_value = time.time() if now is None else float(now)
    state = {
        "state": "never",
        "last_heart_me_at": None,
        "days_since": None,
        "last_sent": None,
        "day_boundary": _tz_label(tz),
        "source": "inferred",
    }
    if last_at is None:
        return state
    last_value = float(last_at)
    last_dt = datetime.fromtimestamp(last_value, tz)
    now_dt = datetime.fromtimestamp(now_value, tz)
    days = (now_dt.date() - last_dt.date()).days
    if days < 0:
        days = 0
    state.update(
        state="sent_today" if days == 0 else "sent_earlier",
        last_heart_me_at=last_value,
        days_since=days,
        last_sent=last_dt.date().isoformat(),
    )
    return state


def fetch_states(conn, stream_id, user_ids, now=None) -> dict:
    """States for a whole page in ONE query, keyed by str(user_id).

    ``stream_id`` None means "every stream the caller may read": the caller has
    already resolved its scope, and this then takes each user's latest send
    across those streams. One ``IN (...)`` query per response, never per row.
    """
    ids = []
    seen = set()
    for value in user_ids or ():
        if value in (None, ""):
            continue
        key = str(value)
        if key in seen:
            continue
        seen.add(key)
        ids.append(key)
    if not ids:
        return {}

    placeholders = ", ".join("?" for _ in ids)
    sql = (
        "SELECT user_id, MAX(last_heart_me_at) AS last_at FROM viewer_heart_me "
        f"WHERE user_id IN ({placeholders})"
    )
    params = list(ids)
    if stream_id is not None:
        sql += " AND stream_id = ?"
        params.append(str(stream_id))
    sql += " GROUP BY user_id"
    rows = conn.execute(sql, params).fetchall()
    return {str(row["user_id"]): heart_me_state(row["last_at"], now=now) for row in rows}


def state_for(states: dict, user_id) -> dict:
    """The page's consistent shape: an object even when the viewer never sent."""
    if user_id in (None, ""):
        return heart_me_state(None)
    return states.get(str(user_id)) or heart_me_state(None)


def backfill(conn) -> dict:
    """Seed ``viewer_heart_me`` from stored gift rows. Re-runnable.

    Recomputes ``last_heart_me_at``/``send_count`` from ``events``, so a second
    run replaces rather than doubles the counts. Returns before/after row and
    distinct-user figures so the operator sees what it touched.
    """
    before_count, before_users = conn.execute(
        "SELECT COUNT(*), COUNT(DISTINCT user_id) FROM viewer_heart_me"
    ).fetchone()

    user_expr = "COALESCE(user_id, json_extract(raw_payload, '$.user_id'))"
    rows = conn.execute(
        f"SELECT stream_id, {user_expr} AS user_id, MAX(timestamp) AS last_at, "
        f"COUNT(*) AS n FROM events "
        f"WHERE event_type = 'gift' "
        f"AND {user_expr} IS NOT NULL AND {user_expr} != '' "
        f"AND ({_GIFT_ID_EXPR} = ? "
        f"     OR ({_GIFT_ID_EXPR} IS NULL AND "
        f"         lower(trim({_GIFT_NAME_EXPR})) = ?)) "
        f"GROUP BY stream_id, {user_expr}",
        (HEART_ME_GIFT_ID, HEART_ME_GIFT_NAME),
    ).fetchall()

    touched = 0
    touched_users = set()
    for row in rows:
        stream_id = row["stream_id"] or "default"
        user_id = str(row["user_id"])
        conn.execute(
            "INSERT INTO viewer_heart_me "
            "(stream_id, user_id, last_heart_me_at, send_count) VALUES (?, ?, ?, ?) "
            "ON CONFLICT(stream_id, user_id) DO UPDATE SET "
            "last_heart_me_at = excluded.last_heart_me_at, "
            "send_count = excluded.send_count",
            (stream_id, user_id, float(row["last_at"]), int(row["n"])),
        )
        touched += 1
        touched_users.add(user_id)

    after_count, after_users = conn.execute(
        "SELECT COUNT(*), COUNT(DISTINCT user_id) FROM viewer_heart_me"
    ).fetchone()
    return {
        "touched_rows": touched,
        "touched_users": len(touched_users),
        "before_rows": int(before_count),
        "before_users": int(before_users),
        "after_rows": int(after_count),
        "after_users": int(after_users),
    }
