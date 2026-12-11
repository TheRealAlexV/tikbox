"""Operator CRUD for streams — the rows the ingest daemon reconciles against.

One row is one TikTok room. ``default`` is load-bearing: an event or client with
no ``stream_id`` maps to it (see ``app/models.py``), so it can be edited but
never deleted.

Secrets: ``euler_api_key`` is write-only here. No response ever carries it --
only ``has_key`` and the last four characters, which is enough for an operator
to tell two keys apart without handing one to every caller of the list route.
The daemon reads a per-stream key from a 0600 file (``config.STREAM_KEYS_DIR``)
because ``GET /api/ingest/streams`` is deliberately secret-free.
"""

from __future__ import annotations

import logging
import os
import re
import time
from contextlib import closing
from typing import Optional
from urllib.parse import quote

from fastapi import APIRouter, Depends, Header, HTTPException, Request
from pydantic import BaseModel

from .. import config, streamaccess
from ..auth import bearer_token, require_operator
from ..db import get_connection
from ..gamification import forget_stream
from .ingest import stream_status

logger = logging.getLogger("tikbox.streams")

#: How long a recorded room id stays "fresh". The connector reports it on every
#: status frame (~10 s), so a value older than this means no successful connect
#: for a day -- the stream is off, or the daemon stopped reporting. Kept a
#: module seam so a test can inject a clock instead of sleeping.
ROOM_ID_FRESH_SECONDS = 24 * 3600

def _now() -> float:
    return time.time()

def _room_id_fresh(row, now: float | None = None) -> bool:
    """True when ``last_room_id`` was recorded within the last 24 h."""
    stamp = row["last_room_id_at"] if "last_room_id_at" in row.keys() else None
    if not row["last_room_id"] or stamp is None:
        return False
    if now is None:
        now = _now()
    try:
        return 0 <= now - float(stamp) < ROOM_ID_FRESH_SECONDS
    except (TypeError, ValueError):
        return False


async def require_operator_401(request: Request, authorization: str = Header("")) -> None:
    """``require_operator``, with 401 for a request that presented no credential.

    ``require_operator`` answers 403 when the cookie path is unavailable (no
    owner configured), which is right for a browser holding a stale session but
    says nothing useful to an anonymous API caller. The suite-wide guard in
    ``tests/test_auth.py`` also requires every mutating route to answer 401 to
    an anonymous request. So: no bearer and no cookie -> 401; anything else
    keeps ``require_operator``'s own verdict, including its CSRF check.
    """
    try:
        await require_operator(request, authorization)
    except HTTPException as exc:
        if exc.status_code == 403 and not bearer_token(authorization) and not request.cookies:
            logger.warning("Streams auth rejected: no credential presented")
            raise HTTPException(status_code=401, detail="Authentication required")
        raise


router = APIRouter(
    prefix="/api/streams",
    tags=["streams"],
    dependencies=[Depends(require_operator_401)],
)

DEFAULT_STREAM_ID = "default"
# A slug, not a free string: the id is the daemon's key, a file name and part
# of a URL, so it must never need escaping.
_SLUG = re.compile(r"^[a-z0-9][a-z0-9_-]{0,63}$")


class StreamCreate(BaseModel):
    id: str
    display_name: Optional[str] = None
    streamer_handle: str
    enabled: bool = True
    euler_api_key: Optional[str] = None
    sort_order: int = 0


class StreamPatch(BaseModel):
    # Present only so a caller that tries to rename a stream gets a clear
    # refusal instead of a silent no-op: the id is immutable.
    id: Optional[str] = None
    display_name: Optional[str] = None
    streamer_handle: Optional[str] = None
    enabled: Optional[bool] = None
    euler_api_key: Optional[str] = None
    sort_order: Optional[int] = None


def _validate_slug(stream_id: str) -> None:
    if not _SLUG.match(stream_id or ""):
        raise HTTPException(
            status_code=400,
            detail=(
                "id must be a slug: lowercase letters, digits, '-' or '_', "
                "starting with a letter or digit, at most 64 characters"
            ),
        )


def _clean_handle(value: str) -> str:
    handle = (value or "").strip().lstrip("@").lower()
    if not handle:
        raise HTTPException(status_code=400, detail="streamer_handle must not be empty")
    if len(handle) > 100:
        raise HTTPException(status_code=400, detail="streamer_handle is too long")
    return handle


def _clean_key(value: Optional[str]) -> Optional[str]:
    if value is None:
        return None
    key = value.strip()
    if not key:
        return None
    if len(key) > 512:
        raise HTTPException(status_code=400, detail="euler_api_key is too long")
    return key


def _key_path(stream_id: str) -> str:
    return os.path.join(config.STREAM_KEYS_DIR, f"{stream_id}.key")


def _write_key_file(stream_id: str, key: Optional[str]) -> None:
    """Publish (or remove) the daemon-readable key file for one stream.

    The file is the only channel that carries the secret; the API never does.
    A failure here is logged without the value and leaves the previous file in
    place rather than silently pretending the key changed.
    """
    path = _key_path(stream_id)
    try:
        if not key:
            try:
                os.remove(path)
            except FileNotFoundError:
                pass
            return
        os.makedirs(config.STREAM_KEYS_DIR, exist_ok=True)
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(key)
        os.chmod(path, 0o600)
    except OSError as exc:
        logger.error("stream %s: could not write key file (%s)", stream_id, exc.__class__.__name__)


def _overlay_key_state(stream_id: str):
    """Latest live overlay key (metadata only) or None.

    The token itself and its hash are never selected: metadata is all the
    settings page needs to say "2 min ago from 10.100.0.200" or "never used".
    """
    with closing(get_connection()) as conn:
        return conn.execute(
            "SELECT created_at, last_used_at, last_used_ip "
            "FROM stream_overlay_keys "
            "WHERE stream_id = ? AND purpose = 'overlay' AND revoked_at IS NULL "
            "ORDER BY id DESC LIMIT 1",
            (stream_id,),
        ).fetchone()


def _public(row, status: dict, overlay_key=None) -> dict:
    """Row -> API shape. ``euler_api_key`` itself never leaves the backend."""
    key = row["euler_api_key"] or ""
    return {
        "id": row["id"],
        "display_name": row["display_name"],
        "streamer_handle": row["streamer_handle"],
        "enabled": bool(row["enabled"]),
        "has_key": bool(key),
        "key_last4": key[-4:] if key else None,
        "sort_order": row["sort_order"],
        "created_at": row["created_at"],
        "updated_at": row["updated_at"],
        "has_access_code": streamaccess.code_is_protected(row["access_code_hash"]),
        "overlay_key_required": bool(row["overlay_key_required"]),
        "overlay_local_url": bool(row["overlay_local_url"]),
        "overlay_key_active": overlay_key is not None,
        "overlay_key_created_at": overlay_key["created_at"] if overlay_key else None,
        "overlay_key_last_used_at": overlay_key["last_used_at"] if overlay_key else None,
        "overlay_key_last_used_ip": overlay_key["last_used_ip"] if overlay_key else None,
        # The numeric TikTok live room id, learned by the ingest daemon at
        # connect time and written by the status report. Read-only here: the
        # backend never invents one, and Euler's details endpoint cannot be
        # called without it. ``room_id_fresh`` says whether it is less than a
        # day old, which is the only honest read on "will analytics work".
        "last_room_id": row["last_room_id"] if "last_room_id" in row.keys() else None,
        "room_id_fresh": _room_id_fresh(row),
        "status": status,
    }


def _fetch(conn, stream_id: str):
    return conn.execute("SELECT * FROM streams WHERE id = ?", (stream_id,)).fetchone()


def _handle_taken(conn, handle: str, exclude_id: Optional[str] = None) -> bool:
    if exclude_id is None:
        row = conn.execute(
            "SELECT 1 FROM streams WHERE LOWER(streamer_handle) = LOWER(?)", (handle,)
        ).fetchone()
    else:
        row = conn.execute(
            "SELECT 1 FROM streams WHERE LOWER(streamer_handle) = LOWER(?) AND id <> ?",
            (handle, exclude_id),
        ).fetchone()
    return row is not None


@router.get("")
def list_streams():
    with closing(get_connection()) as conn:
        rows = conn.execute("SELECT * FROM streams ORDER BY sort_order, id").fetchall()
    return {
        "streams": [
            _public(
                row,
                stream_status.snapshot_one(row["id"]),
                _overlay_key_state(row["id"]),
            )
            for row in rows
        ],
        "max_streams": config.TIKBOX_MAX_STREAMS,
    }


@router.post("", status_code=201)
def create_stream(body: StreamCreate):
    stream_id = (body.id or "").strip()
    _validate_slug(stream_id)
    handle = _clean_handle(body.streamer_handle)
    display_name = (body.display_name or "").strip() or stream_id
    key = _clean_key(body.euler_api_key)
    now = time.time()

    with closing(get_connection()) as conn:
        if _fetch(conn, stream_id) is not None:
            raise HTTPException(status_code=409, detail=f"stream '{stream_id}' already exists")
        if _handle_taken(conn, handle):
            raise HTTPException(
                status_code=409,
                detail=f"streamer_handle '{handle}' is already used by another stream",
            )
        count = conn.execute("SELECT COUNT(*) FROM streams").fetchone()[0]
        if count >= config.TIKBOX_MAX_STREAMS:
            raise HTTPException(
                status_code=409,
                detail=(
                    f"stream limit reached ({config.TIKBOX_MAX_STREAMS}); delete a stream "
                    "or raise TIKBOX_MAX_STREAMS"
                ),
            )
        conn.execute(
            "INSERT INTO streams "
            "(id, display_name, streamer_handle, enabled, euler_api_key, sort_order, "
            " created_at, updated_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            (
                stream_id,
                display_name,
                handle,
                1 if body.enabled else 0,
                key,
                int(body.sort_order),
                now,
                now,
            ),
        )
        conn.commit()
        row = _fetch(conn, stream_id)

    _write_key_file(stream_id, key)
    logger.info("stream created: id=%s enabled=%s has_key=%s", stream_id, body.enabled, bool(key))
    return _public(row, stream_status.snapshot_one(stream_id))


@router.patch("/{stream_id}")
def update_stream(stream_id: str, body: StreamPatch):
    updates = body.model_dump(exclude_unset=True)
    if "id" in updates:
        raise HTTPException(
            status_code=400,
            detail="a stream's id is immutable; delete it and create a new one instead",
        )

    with closing(get_connection()) as conn:
        row = _fetch(conn, stream_id)
        if row is None:
            raise HTTPException(status_code=404, detail=f"stream '{stream_id}' does not exist")

        fields: dict = {}
        if "display_name" in updates:
            display_name = (updates["display_name"] or "").strip()
            if not display_name:
                raise HTTPException(status_code=400, detail="display_name must not be empty")
            fields["display_name"] = display_name
        if "streamer_handle" in updates:
            handle = _clean_handle(updates["streamer_handle"])
            if _handle_taken(conn, handle, exclude_id=stream_id):
                raise HTTPException(
                    status_code=409,
                    detail=f"streamer_handle '{handle}' is already used by another stream",
                )
            fields["streamer_handle"] = handle
        if "enabled" in updates:
            fields["enabled"] = 1 if updates["enabled"] else 0
        if "sort_order" in updates:
            fields["sort_order"] = int(updates["sort_order"])
        key_changed = "euler_api_key" in updates
        if key_changed:
            fields["euler_api_key"] = _clean_key(updates["euler_api_key"])

        if fields:
            fields["updated_at"] = time.time()
            assignments = ", ".join(f"{column} = ?" for column in fields)
            conn.execute(
                f"UPDATE streams SET {assignments} WHERE id = ?",
                (*fields.values(), stream_id),
            )
            conn.commit()
            row = _fetch(conn, stream_id)

    if key_changed:
        _write_key_file(stream_id, fields["euler_api_key"])
    logger.info(
        "stream updated: id=%s fields=%s has_key=%s",
        stream_id,
        sorted(fields),
        bool(row["euler_api_key"]),
    )
    return _public(row, stream_status.snapshot_one(stream_id))


@router.delete("/{stream_id}")
def delete_stream(stream_id: str):
    if stream_id == DEFAULT_STREAM_ID:
        raise HTTPException(
            status_code=400,
            detail=(
                "the 'default' stream cannot be deleted: it is what every legacy "
                "caller and every event without a stream_id maps to"
            ),
        )

    with closing(get_connection()) as conn:
        # Delete, don't refuse: the whole point of the route is cleanup, and the
        # test streams it is about to remove already carry dependent rows. The
        # stream id is reusable, so leaving user_points/gamification/events
        # behind would silently hand a recreated id every old viewer balance.
        # point_events is the ledger the weekly and stream boards sum: left
        # behind, a deleted stream keeps scoring on both boards and a recreated
        # id inherits the rows.
        # One transaction: either the stream and all its rows go, or nothing.
        deleted = conn.execute("DELETE FROM streams WHERE id = ?", (stream_id,)).rowcount
        if deleted:
            # The streamer grant names the stream in its own row; left behind it
            # would resolve an open_id to a stream that no longer exists (the FK
            # is declarative here, not enforced), so it goes with the stream.
            conn.execute("DELETE FROM stream_owners WHERE stream_id = ?", (stream_id,))
            conn.execute("DELETE FROM user_points WHERE stream_id = ?", (stream_id,))
            conn.execute("DELETE FROM gamification WHERE stream_id = ?", (stream_id,))
            conn.execute("DELETE FROM viewer_activity WHERE stream_id = ?", (stream_id,))
            conn.execute("DELETE FROM events WHERE stream_id = ?", (stream_id,))
            conn.execute("DELETE FROM point_events WHERE stream_id = ?", (stream_id,))
        conn.commit()

    if not deleted:
        raise HTTPException(status_code=404, detail=f"stream '{stream_id}' does not exist")

    _write_key_file(stream_id, None)
    stream_status.forget(stream_id)
    forget_stream(stream_id)
    logger.info("stream deleted: id=%s", stream_id)
    return {"deleted": stream_id}


# --- stream ownership: the streamer surface's ACL ---------------------------
#
# A grant is one row in ``stream_owners``: open_id -> stream_id. It is what
# ``streamer_auth.require_streamer`` reads on every request, so writing here is
# the only way a TikTok account gets a streamer page and deleting here revokes
# it on the next request (no cookie carries the mapping).
#
# Where the operator gets ``open_id``: TikTok's basic scope returns no handle,
# so the person signs in at /stream/login and the page tells them "not linked
# yet" with a truncated id, while the backend journal carries the full value on
# the line ``Streamer login complete: open_id=...``. The operator copies that
# value here. (The grant cannot be created from the page: a mutating streamer
# route is exactly the surface this design keeps at zero.)


class StreamOwner(BaseModel):
    open_id: str


def _owner_or_404(conn, stream_id: str):
    """One stream's grant row, or None. A missing *stream* is a 404 first."""
    exists = conn.execute("SELECT 1 FROM streams WHERE id = ?", (stream_id,)).fetchone()
    if exists is None:
        raise HTTPException(status_code=404, detail=f"stream '{stream_id}' does not exist")
    return conn.execute(
        "SELECT open_id, granted_at FROM stream_owners WHERE stream_id = ?",
        (stream_id,),
    ).fetchone()


@router.get("/{stream_id}/owner")
def get_stream_owner(stream_id: str):
    """The grant for one stream, or ``null`` when nobody owns it yet."""
    with closing(get_connection()) as conn:
        row = _owner_or_404(conn, stream_id)
    if row is None:
        return None
    return {"open_id": row["open_id"], "granted_at": row["granted_at"]}


@router.put("/{stream_id}/owner")
def put_stream_owner(stream_id: str, body: StreamOwner):
    """Grant (or move) ownership of one stream to one open_id.

    Both directions are UNIQUE in the table, so a reassignment is two deletes in
    the same transaction: whoever held this stream loses it, and whoever this
    open_id pointed at loses them; then this pair is written. Upserting without
    the first delete would fail on the ``stream_id`` unique index whenever the
    new person is replacing someone.
    """
    open_id = (body.open_id or "").strip()
    if not open_id:
        raise HTTPException(status_code=400, detail="open_id must not be empty")
    if len(open_id) > 200:
        raise HTTPException(status_code=400, detail="open_id is too long")
    now = time.time()
    with closing(get_connection()) as conn:
        _owner_or_404(conn, stream_id)
        conn.execute("DELETE FROM stream_owners WHERE stream_id = ?", (stream_id,))
        conn.execute("DELETE FROM stream_owners WHERE open_id = ?", (open_id,))
        conn.execute(
            "INSERT INTO stream_owners (open_id, stream_id, granted_at, granted_by) "
            "VALUES (?, ?, ?, ?)",
            (open_id, stream_id, now, "operator"),
        )
        conn.commit()
    logger.info("stream owner granted: stream=%s open_id=%s", stream_id, open_id)
    return {"stream_id": stream_id, "open_id": open_id, "granted_at": now}


@router.delete("/{stream_id}/owner")
def delete_stream_owner(stream_id: str):
    """Revoke one stream's grant. Idempotent: no row still reports the outcome."""
    with closing(get_connection()) as conn:
        _owner_or_404(conn, stream_id)
        removed = conn.execute(
            "DELETE FROM stream_owners WHERE stream_id = ?", (stream_id,)
        ).rowcount
        conn.commit()
    if removed:
        logger.info("stream owner revoked: stream=%s", stream_id)
    return {"stream_id": stream_id, "revoked": bool(removed)}


# ---------------------------------------------------------------------------
# Per-stream access: the static code and the overlay key
# ---------------------------------------------------------------------------
#
# Every route here is ``require_operator`` (router-level) plus the shared CSRF
# double-submit, because each one changes who can read a stream. No response
# ever carries a stored hash or an existing token: the only token that leaves
# this module is the one just minted by create/rotate, and it leaves once.

#: Shortest code accepted. Long enough that a 4-digit guess is not the whole
#: space; the limiter is the second line of defence, not the only one.
ACCESS_CODE_MIN = 4
ACCESS_CODE_MAX = 128


class AccessCodeBody(BaseModel):
    code: str = ""


class OverlayPolicyBody(BaseModel):
    overlay_key_required: Optional[bool] = None
    overlay_local_url: Optional[bool] = None


def _stream_or_404(conn, stream_id: str):
    row = _fetch(conn, stream_id)
    if row is None:
        raise HTTPException(status_code=404, detail=f"stream '{stream_id}' does not exist")
    return row


def _overlay_urls(request: Request, stream_id: str, token: str) -> dict:
    """Absolute URLs for every widget, public origin and the LAN plain-HTTP one.

    The hub's widget list is the single source of widget names; importing it
    here (lazily, so router import order cannot cycle) keeps this route from
    growing its own copy of the list.
    """
    try:  # pragma: no cover - import shape is exercised by the hub itself
        from .overlay import OVERLAY_WIDGETS as widgets
    except Exception:  # noqa: BLE001 - a missing list must not break minting
        widgets = ("mostlikes",)
    origin = str(request.base_url).rstrip("/")
    # The API binds loopback on the server, so 127.0.0.1 can never work from
    # the OBS machine. The LAN address is the only plain-HTTP origin offered.
    local_origin = "http://10.100.0.46"
    query = quote(stream_id, safe="")
    key = quote(token, safe="")
    suffix = f"?stream={query}&k={key}"
    return {
        "urls": {w: f"{origin}/overlays/{w}{suffix}" for w in widgets},
        "local_urls": {w: f"{local_origin}/overlays/{w}{suffix}" for w in widgets},
    }


@router.post("/{stream_id}/access-code")
def set_access_code(stream_id: str, body: AccessCodeBody):
    """Set or rotate the static code. Rotating bumps ``code_version``.

    The version bump is what signs out existing sessions: a cookie is minted at
    the version it verified against, and ``scoping`` refuses a mismatch.
    """
    code = (body.code or "").strip()
    if not (ACCESS_CODE_MIN <= len(code) <= ACCESS_CODE_MAX):
        raise HTTPException(
            status_code=400,
            detail=f"a code must be {ACCESS_CODE_MIN}-{ACCESS_CODE_MAX} characters",
        )
    stamp = time.time()
    with closing(get_connection()) as conn:
        _stream_or_404(conn, stream_id)
        conn.execute(
            "UPDATE streams SET access_code_hash = ?, "
            "code_version = COALESCE(code_version, 0) + 1, "
            "access_code_updated_at = ? WHERE id = ?",
            (streamaccess.hash_code(code), stamp, stream_id),
        )
        conn.commit()
        version = conn.execute(
            "SELECT code_version FROM streams WHERE id = ?", (stream_id,)
        ).fetchone()["code_version"]
    logger.info("stream access code set: stream=%s version=%s", stream_id, version)
    return {"stream_id": stream_id, "has_access_code": True, "code_version": version}


@router.delete("/{stream_id}/access-code")
def clear_access_code(stream_id: str):
    stamp = time.time()
    with closing(get_connection()) as conn:
        _stream_or_404(conn, stream_id)
        conn.execute(
            "UPDATE streams SET access_code_hash = NULL, "
            "code_version = COALESCE(code_version, 0) + 1, "
            "access_code_updated_at = ? WHERE id = ?",
            (stamp, stream_id),
        )
        conn.commit()
        version = conn.execute(
            "SELECT code_version FROM streams WHERE id = ?", (stream_id,)
        ).fetchone()["code_version"]
    logger.info("stream access code cleared: stream=%s version=%s", stream_id, version)
    return {"stream_id": stream_id, "has_access_code": False, "code_version": version}


@router.post("/{stream_id}/overlay-key")
def create_overlay_key(stream_id: str, request: Request):
    """Mint the first overlay key. The token appears in this response only."""
    with closing(get_connection()) as conn:
        _stream_or_404(conn, stream_id)
    token = streamaccess.mint_overlay_key(
        stream_id, created_by=request.headers.get("X-Auth-Request-Email") or "operator"
    )
    logger.info("overlay key created: stream=%s", stream_id)
    return {"stream_id": stream_id, "key": token, **_overlay_urls(request, stream_id, token)}


@router.post("/{stream_id}/overlay-key/rotate")
def rotate_overlay_key(stream_id: str, request: Request):
    """Replace the key; the old one keeps working through the grace window."""
    with closing(get_connection()) as conn:
        _stream_or_404(conn, stream_id)
    token = streamaccess.rotate_overlay_key(
        stream_id, created_by=request.headers.get("X-Auth-Request-Email") or "operator"
    )
    logger.info("overlay key rotated: stream=%s", stream_id)
    return {"stream_id": stream_id, "key": token, **_overlay_urls(request, stream_id, token)}


@router.delete("/{stream_id}/overlay-key")
def revoke_overlay_key(stream_id: str):
    """Kill the key now -- no grace, unlike a rotation."""
    with closing(get_connection()) as conn:
        _stream_or_404(conn, stream_id)
    removed = streamaccess.revoke_overlay_key(stream_id)
    if removed:
        logger.info("overlay key revoked: stream=%s", stream_id)
    return {"stream_id": stream_id, "revoked": bool(removed)}


@router.patch("/{stream_id}/overlay-policy")
def patch_overlay_policy(stream_id: str, body: OverlayPolicyBody):
    fields = {}
    if body.overlay_key_required is not None:
        fields["overlay_key_required"] = 1 if body.overlay_key_required else 0
    if body.overlay_local_url is not None:
        fields["overlay_local_url"] = 1 if body.overlay_local_url else 0
    if not fields:
        raise HTTPException(status_code=400, detail="nothing to change")
    assignments = ", ".join(f"{column} = ?" for column in fields)
    with closing(get_connection()) as conn:
        _stream_or_404(conn, stream_id)
        conn.execute(
            f"UPDATE streams SET {assignments}, updated_at = ? WHERE id = ?",
            (*fields.values(), time.time(), stream_id),
        )
        conn.commit()
        row = _fetch(conn, stream_id)
    logger.info(
        "overlay policy updated: stream=%s key_required=%s local_url=%s",
        stream_id,
        bool(row["overlay_key_required"]),
        bool(row["overlay_local_url"]),
    )
    return {
        "stream_id": stream_id,
        "overlay_key_required": bool(row["overlay_key_required"]),
        "overlay_local_url": bool(row["overlay_local_url"]),
    }
