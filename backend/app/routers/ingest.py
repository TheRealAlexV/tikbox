"""Ingest daemon status — read only, by design.

There is deliberately no start/stop route here. The ingest daemon is a separate
Node process owned by systemd (``deploy/tikbox-ingest.service``); this backend
must not spawn or kill it without a supervisor (see ``app/ingest_monitor.py``,
which explains the reasoning). This endpoint exists so the operator key can
*show* the live state instead of pretending to control a process it cannot.
"""

import logging

from fastapi import APIRouter, Depends, Header, HTTPException

from ..auth import bearer_token, require_admin, verify_ingest_token
from ..db import record_room_id_in_db
from ..ingest_monitor import ingest_monitor

logger = logging.getLogger("tikbox.ingest.routes")

router = APIRouter(prefix="/api/ingest", tags=["ingest"])


# Admin-gated: this exposes the streamer handle and connection timing, which is
# operator state, not public status. Read-only is not a reason to leave it open;
# the plugin sends its bearer token, so the connect key keeps working.
@router.get("/status", dependencies=[Depends(require_admin)])
async def ingest_status():
    payload = dict(ingest_monitor.status())
    payload["streams"] = stream_status.snapshot_all()
    return payload


# --- The daemon's stream list ------------------------------------------------
# Everything below this comment lives under the route above so that the pinned
# ``ingest.py:21`` line in plugin/com.alex.tikbox.sdPlugin/app.js (ROUTES) keeps
# pointing at the /status decorator.
#
# Imports are deliberately here rather than at the top of the file for the same
# reason: adding a line above the pinned decorator moves it and breaks the pin.
import hashlib
import json
import time
import zlib
from contextlib import closing

from ..db import get_connection


def _as_int(value):
    """int for a finite number, else None. A frame is untrusted input."""
    return int(value) if isinstance(value, (int, float)) and not isinstance(value, bool) else None


#: Caps mirror the daemon's own bounds, so a hostile or buggy frame cannot
#: grow the stored status row past a fixed shape.
_MEMBER_LABEL_CAP = 200
_MEMBER_SAMPLE_CAP = 20


def _sanitize_member_probe(raw):
    """The daemon's in-memory member probe, sanitised for the status API.

    Depth-limited to the three shapes it actually has (label->count maps,
    a three-field follower split, and a sample list), ints only, capped. A
    daemon that does not send the field yields ``None``.
    """
    if not isinstance(raw, dict):
        return None

    def _label_map(value):
        if not isinstance(value, dict):
            return {}
        out = {}
        for key, count in list(value.items())[:_MEMBER_LABEL_CAP]:
            count = _as_int(count)
            if count is not None:
                out[str(key)[:64]] = count
        return out

    followers = raw.get("followers_vs_not")
    safe_followers = {"follower": 0, "non_follower": 0, "unknown": 0}
    if isinstance(followers, dict):
        for key in safe_followers:
            value = _as_int(followers.get(key))
            safe_followers[key] = value if value is not None else 0

    samples = []
    raw_samples = raw.get("sample_log")
    if isinstance(raw_samples, list):
        for item in raw_samples[:_MEMBER_SAMPLE_CAP]:
            if not isinstance(item, dict):
                continue
            samples.append(
                {
                    "enter_type": (
                        str(item.get("enter_type"))[:32]
                        if item.get("enter_type") is not None
                        else None
                    ),
                    "client_enter_source": (
                        str(item.get("client_enter_source"))[:64]
                        if item.get("client_enter_source") is not None
                        else None
                    ),
                    "client_enter_type": (
                        str(item.get("client_enter_type"))[:64]
                        if item.get("client_enter_type") is not None
                        else None
                    ),
                    "first_seen": _as_int(item.get("first_seen")),
                    "last_seen": _as_int(item.get("last_seen")),
                    "count": _as_int(item.get("count")),
                }
            )

    return {
        "member_frames": _as_int(raw.get("member_frames")),
        "member_malformed": _as_int(raw.get("member_malformed")),
        "window_start": _as_int(raw.get("window_start")),
        "window_ms": _as_int(raw.get("window_ms")),
        "by_enter_source": _label_map(raw.get("by_enter_source")),
        "by_enter_type": _label_map(raw.get("by_enter_type")),
        "by_client_enter_type": _label_map(raw.get("by_client_enter_type")),
        "distinct_users_by_source": _label_map(raw.get("distinct_users_by_source")),
        "followers_vs_not": safe_followers,
        "sample_log": samples,
    }


#: Plain per-stream counters the daemon tallies. Passed through verbatim; the
#: page decides how to render a missing one (an em dash, never a zero).
COUNTER_FIELDS = (
    "timestamp_fallbacks",
    "emote_events",
    "emote_malformed",
    "emote_url_rejected",
    # Chat frames that arrived with no text field and were emitted as `comment:
    # ''`. A non-zero count means TikTok sent a text-less chat message; without
    # it those frames look like ordinary empty comments.
    "chat_without_text",
    "social_unclassified",
    "refunded_today",
    "switches_today",
    "pool_attempts_hour",
    "pool_ceiling",
    # Device handshake refusals (TikTok `handshake-msg: DEVICE_BLOCKED`). Kept
    # out of the attempt budget and out of attempts_wasted on the daemon, so this
    # counter is the only place they are visible.
    "device_blocked_today",
)


class StreamStatusRegistry:
    """Latest per-stream state, as reported by the daemon.

    The backend cannot observe a stream's connect attempts or its last TikTok
    error: both happen inside the Node daemon. So the daemon sends a
    ``{"type": "stream_status", "streams": [...]}`` frame over the same socket
    it sends events on, and this registry keeps the last report per stream id.
    An event frame updates ``last_event_at`` for its own stream only.
    """

    def __init__(self) -> None:
        self._reports: dict = {}

    def on_event(self, stream_id: str) -> None:
        row = self._reports.setdefault(stream_id or "default", {})
        row["last_event_at"] = time.time()

    def apply_report(self, rows) -> None:
        for row in rows or []:
            if not isinstance(row, dict) or not row.get("id"):
                continue
            entry = self._reports.setdefault(str(row["id"]), {})
            entry["state"] = str(row.get("state") or "unknown")[:32]
            entry["last_error"] = str(row["last_error"])[:300] if row.get("last_error") else None
            # The numeric room id the daemon learned at connect time. Reported
            # on every status frame, but the DB write happens only when the
            # value differs (``record_room_id_in_db``), not every 10 s. A
            # frame that has not connected yet carries none, so it leaves both
            # the report and the stored id untouched.
            room_id = row.get("room_id")
            if room_id not in (None, ""):
                entry["room_id"] = str(room_id)[:32]
            else:
                # The daemon only sends the key once it has connected; a later
                # frame without it must not blank the last value the operator saw
                # (the DB row is kept too, because record_room_id_in_db is only
                # called for a non-empty id).
                entry.setdefault("room_id", None)
            if entry["room_id"]:
                try:
                    record_room_id_in_db(str(row["id"]), entry["room_id"])
                except Exception as exc:  # noqa: BLE001 - a write must not drop the frame
                    logger.warning(
                        "room id write failed for stream %s: %s", row["id"], exc
                    )
            used = row.get("attempts_used_today")
            entry["attempts_used_today"] = int(used) if isinstance(used, (int, float)) else None
            # The cap the daemon actually enforced, so the page cannot print
            # "2% of 1200" against a number no process uses.
            cap = row.get("attempts_cap")
            entry["attempts_cap"] = int(cap) if isinstance(cap, (int, float)) and cap > 0 else None
            # The daemon knows the sign-server budget per window; the operator
            # needs the same numbers the daemon used to decide to back off.
            for name in ("remaining_minute", "remaining_hour", "remaining_day"):
                value = row.get(name)
                entry[name] = int(value) if isinstance(value, (int, float)) else None
            # Charges the daemon handed back because the attempt was free (the
            # room was offline: the offline check runs before the signed fetch).
            refunded = row.get("refunded_today")
            entry["refunded_today"] = (
                int(refunded) if isinstance(refunded, (int, float)) and refunded >= 0 else None
            )
            # The steady interval an offline room is re-probed at, so the page
            # can say how stale "offline" is.
            recheck = row.get("offline_recheck_ms")
            entry["offline_recheck_ms"] = (
                int(recheck) if isinstance(recheck, (int, float)) and recheck > 0 else None
            )
            allowed_at = row.get("next_allowed_at")
            entry["next_allowed_at"] = (
                float(allowed_at) / 1000.0 if isinstance(allowed_at, (int, float)) and allowed_at else None
            )
            entry["last_failure_class"] = (
                str(row["last_failure_class"])[:32] if row.get("last_failure_class") else None
            )
            # How much of the pool the stream can walk, and which member it is
            # on right now. The id is the daemon's masked display id (first
            # four + last four, or a digest prefix), never the key itself; the
            # length clamp is a second guard so a malformed frame cannot paste a
            # long secret into the page or the status payload.
            keys_total = row.get("keys_total")
            entry["keys_total"] = int(keys_total) if isinstance(keys_total, (int, float)) and keys_total >= 0 else None
            keys_available = row.get("keys_available")
            entry["keys_available"] = (
                int(keys_available) if isinstance(keys_available, (int, float)) and keys_available >= 0 else None
            )
            entry["key_id"] = str(row["key_id"])[:32] if row.get("key_id") else None
            # When that pin started and how long it has held. The daemon logs
            # "pinned for 24 h" while the status said nothing, so the page could
            # only repeat the claim. ``key_pinned_at`` is epochs-ms on the wire
            # (like ``next_allowed_at``); the frame already carries the age in
            # seconds, and both are kept so a reader needs no clock of its own.
            pinned_at = row.get("key_pinned_at")
            entry["key_pinned_at"] = (
                float(pinned_at) / 1000.0
                if isinstance(pinned_at, (int, float))
                and not isinstance(pinned_at, bool)
                and pinned_at > 0
                else None
            )
            pin_age = _as_int(row.get("key_pin_age_s"))
            entry["key_pin_age_s"] = pin_age if isinstance(pin_age, int) and pin_age >= 0 else None
            # Attempts that ended in a failure classification (not_live, auth,
            # rate_limited, unknown) rather than in a connection. Derived by the
            # daemon from its per-class failure counters; see connector
            # ``getStatus``.
            wasted = row.get("attempts_wasted")
            entry["attempts_wasted"] = int(wasted) if isinstance(wasted, (int, float)) and wasted >= 0 else None
            # The per-class split behind ``attempts_wasted``: which failure
            # classification ate the budget. Keys are the daemon's own class
            # names, bounded and clamped because a status frame is untrusted.
            by_class = row.get("attempts_wasted_by_class")
            entry["attempts_wasted_by_class"] = (
                {
                    str(k)[:32]: int(v)
                    for k, v in by_class.items()
                    if isinstance(v, (int, float)) and not isinstance(v, bool) and v >= 0
                }
                if isinstance(by_class, dict) else {}
            )
            # Ingest counters. Each is a plain tally on the daemon; anything
            # that is not a number stays None so the page prints an em dash.
            # A missing number is not a zero, and that difference is what stops
            # a silently dead code path from looking healthy.
            for name in COUNTER_FIELDS:
                entry[name] = _as_int(row.get(name))
            # Sticky-key guards: how many rotations happened today, whether the
            # daily cap that bounds them is reached, and the pool-wide guards
            # (attempts this hour against the ceiling, and whether every key is
            # parked at once). ``pool_cooled_until`` arrives in epochs-ms like
            # ``next_allowed_at``; seconds is what the page compares against.
            switches = row.get("switches_today")
            entry["switches_today"] = (
                int(switches) if isinstance(switches, (int, float)) and not isinstance(switches, bool) and switches >= 0 else None
            )
            reached = row.get("switch_cap_reached")
            entry["switch_cap_reached"] = bool(reached) if isinstance(reached, bool) else None
            cooled = row.get("pool_cooled_down")
            entry["pool_cooled_down"] = bool(cooled) if isinstance(cooled, bool) else None
            cooled_until = row.get("pool_cooled_until")
            entry["pool_cooled_until"] = (
                float(cooled_until) / 1000.0
                if isinstance(cooled_until, (int, float)) and not isinstance(cooled_until, bool) and cooled_until
                else None
            )
            # Optional per-key breakdown. The daemon does not emit it yet, so the
            # page synthesises one row from the active key; when it does, this
            # is the shape it must send:
            #   keys: [{key_id, remaining_minute, remaining_hour, remaining_day,
            #           attempts_used_today, streams: [stream_id, ...]}]
            keys = row.get("keys")
            entry["keys"] = [
                {
                    "key_id": str(k.get("key_id"))[:32] if k.get("key_id") else None,
                    "remaining_minute": _as_int(k.get("remaining_minute")),
                    "remaining_hour": _as_int(k.get("remaining_hour")),
                    "remaining_day": _as_int(k.get("remaining_day")),
                    "attempts_used_today": _as_int(k.get("attempts_used_today")),
                    "streams": [str(s)[:64] for s in k.get("streams", [])] if isinstance(k.get("streams"), list) else [],
                }
                for k in keys
                if isinstance(k, dict)
            ] if isinstance(keys, list) else []
            entry["budget_exhausted"] = bool(row.get("budget_exhausted"))
            # Frames the daemon's vendored library shim dropped, and the split by
            # message method. Optional: a daemon older than this field simply
            # reports None/empty, which the snapshot surfaces as zero.
            dropped = row.get("dropped_messages")
            entry["dropped_messages"] = int(dropped) if isinstance(dropped, (int, float)) else None
            by_method = row.get("dropped_by_method")
            entry["dropped_by_method"] = (
                {str(k): int(v) for k, v in by_method.items() if isinstance(v, (int, float))}
                if isinstance(by_method, dict) else {}
            )
            # Member-frame probe. Optional, capped and ints-only; older daemons
            # simply omit it and the page treats it as absent.
            entry["member_probe"] = _sanitize_member_probe(row.get("member_probe"))
            entry["reported_at"] = time.time()
            # A row the daemon marked ``stopped=True`` is one it has just taken
            # down: disabled, deleted, or backed out of. Keeping its old state
            # and last_event_at would leave the operator looking at a
            # "connected" stream that is not running, so drop it outright. The
            # frame stays backward compatible: a daemon that never sends the
            # flag (or sends ``stopped: false``) merges exactly as before.
            if row.get("stopped"):
                self._reports.pop(str(row["id"]), None)

    def snapshot_one(self, stream_id: str) -> dict:
        row = self._reports.get(stream_id, {})
        return {
            "state": row.get("state", "unknown"),
            "last_event_at": row.get("last_event_at"),
            "last_error": row.get("last_error"),
            # Operator visibility only: Euler reads streams.last_room_id from the
            # DB. Stored by ``apply_report`` above; without this line the daemon's
            # reported value never reaches the status route (a silent omission of
            # a field the daemon does send).
            "room_id": row.get("room_id"),
            "attempts_used_today": row.get("attempts_used_today"),
            "attempts_cap": row.get("attempts_cap"),
            "remaining_minute": row.get("remaining_minute"),
            "remaining_hour": row.get("remaining_hour"),
            "remaining_day": row.get("remaining_day"),
            "next_allowed_at": row.get("next_allowed_at"),
            # How long an offline room waits between probes. Stored by
            # ``apply_report`` above; without this line the daemon's value never
            # reaches the route, and the page cannot say how stale "offline" is.
            "offline_recheck_ms": row.get("offline_recheck_ms"),
            "last_failure_class": row.get("last_failure_class"),
            "budget_exhausted": row.get("budget_exhausted", False),
            "dropped_messages": row.get("dropped_messages"),
            "dropped_by_method": row.get("dropped_by_method", {}),
            # Member-frame probe (measurement only; None when the daemon does
            # not report it). Already sanitised on ingest.
            "member_probe": row.get("member_probe"),
            # Pool identity and size: which masked key this stream is on, how
            # many it can walk, how many have capacity right now. Optional for
            # an older daemon (None), so the page can say "no pool report".
            "key_id": row.get("key_id"),
            # The pin behind that id: when it started (epoch seconds) and how
            # long it has held. None on an older daemon, or when the stream has
            # no pin yet; the page must not invent a countdown from nothing.
            "key_pinned_at": row.get("key_pinned_at"),
            "key_pin_age_s": row.get("key_pin_age_s"),
            "keys_total": row.get("keys_total"),
            "keys_available": row.get("keys_available"),
            # Attempts that ended in a failure class instead of a connection.
            "attempts_wasted": row.get("attempts_wasted"),
            # ...and the per-class split, so waste can be attributed.
            "attempts_wasted_by_class": row.get("attempts_wasted_by_class", {}),
            # Ingest counters (see COUNTER_FIELDS). None means "not reported".
            **{name: row.get(name) for name in COUNTER_FIELDS},
            "switch_cap_reached": row.get("switch_cap_reached"),
            "pool_cooled_down": row.get("pool_cooled_down"),
            "pool_cooled_until": row.get("pool_cooled_until"),
            # Optional per-key breakdown; empty when the daemon sends none.
            "keys": row.get("keys", []),
        }

    def snapshot_all(self) -> list:
        # Only streams the operator still has: an id remembered from a deleted
        # stream (a report frame already in flight when it was removed) must not
        # reappear in the operator's status page.
        with closing(get_connection()) as conn:
            rows = conn.execute(
                "SELECT id FROM streams ORDER BY sort_order, id"
            ).fetchall()
        return [{"id": r["id"], **self.snapshot_one(r["id"])} for r in rows]

    def forget(self, stream_id: str) -> None:
        self._reports.pop(stream_id, None)


stream_status = StreamStatusRegistry()


def _key_fingerprint(key: str | None) -> str | None:
    if not key:
        return None
    return hashlib.sha256(key.encode("utf-8")).hexdigest()[:12]


def _config_version(rows) -> int:
    """A stable integer that changes when the daemon's config changes.

    Hashed rather than counted so it needs no extra write and still moves if a
    row is edited behind the API: the daemon polls, and an unchanged config
    (including its order) must produce the same number on every poll.
    """
    canonical = [
        [r["id"], r["streamer_handle"], _key_fingerprint(r["euler_api_key"])]
        for r in rows
    ]
    return zlib.crc32(json.dumps(canonical, separators=(",", ":")).encode("utf-8"))


@router.get("/streams")
async def ingest_stream_config(authorization: str = Header("")):
    """The daemon's own stream config: ingest token, not operator auth.

    Deliberately secret-free: it says whether a per-stream key is set, never
    what it is. The daemon reads the key itself from a 0600 file (see
    ``config.STREAM_KEYS_DIR``).
    """
    if not verify_ingest_token(bearer_token(authorization)):
        raise HTTPException(status_code=401, detail="Authentication required")

    with closing(get_connection()) as conn:
        rows = conn.execute(
            "SELECT id, streamer_handle, euler_api_key FROM streams "
            "WHERE enabled = 1 ORDER BY sort_order, id"
        ).fetchall()

    return {
        "config_version": _config_version(rows),
        "streams": [
            {
                "id": r["id"],
                "streamer_handle": r["streamer_handle"],
                "has_key": bool(r["euler_api_key"]),
                "key_fingerprint": _key_fingerprint(r["euler_api_key"]),
            }
            for r in rows
        ],
    }
