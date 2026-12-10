"""Ingest daemon status — read only, by design.

There is deliberately no start/stop route here. The ingest daemon is a separate
Node process owned by systemd (``deploy/tikbox-ingest.service``); this backend
must not spawn or kill it without a supervisor (see ``app/ingest_monitor.py``,
which explains the reasoning). This endpoint exists so the operator key can
*show* the live state instead of pretending to control a process it cannot.
"""

from fastapi import APIRouter, Depends, Header, HTTPException

from ..auth import bearer_token, require_admin, verify_ingest_token
from ..ingest_monitor import ingest_monitor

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
            used = row.get("attempts_used_today")
            entry["attempts_used_today"] = int(used) if isinstance(used, (int, float)) else None
            # The daemon knows the sign-server budget per window; the operator
            # needs the same numbers the daemon used to decide to back off.
            for name in ("remaining_minute", "remaining_hour", "remaining_day"):
                value = row.get(name)
                entry[name] = int(value) if isinstance(value, (int, float)) else None
            allowed_at = row.get("next_allowed_at")
            entry["next_allowed_at"] = (
                float(allowed_at) / 1000.0 if isinstance(allowed_at, (int, float)) and allowed_at else None
            )
            entry["last_failure_class"] = (
                str(row["last_failure_class"])[:32] if row.get("last_failure_class") else None
            )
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
            "attempts_used_today": row.get("attempts_used_today"),
            "remaining_minute": row.get("remaining_minute"),
            "remaining_hour": row.get("remaining_hour"),
            "remaining_day": row.get("remaining_day"),
            "next_allowed_at": row.get("next_allowed_at"),
            "last_failure_class": row.get("last_failure_class"),
            "budget_exhausted": row.get("budget_exhausted", False),
            "dropped_messages": row.get("dropped_messages"),
            "dropped_by_method": row.get("dropped_by_method", {}),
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
