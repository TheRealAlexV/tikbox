"""The single tenant boundary: which stream may this request see?

Every route that reads or writes stream-scoped state should ask this module once
and then use the answer. The point is that the answer comes from **server-side
state only** -- a cookie, a header, a query parameter naming a *key* whose hash
is in the database -- never from anything the caller asserts about itself:

* operator session           -> ``ALL``
* streamcode cookie          -> ``STREAM(id)`` if the row still exists, is
                                enabled, and its ``code_version`` matches
* streamer cookie            -> ``STREAM(id)`` from ``stream_owners`` (the grant
                                is re-read on every call, so a DELETE revokes)
* overlay key                -> ``STREAM(id)``, and only for an overlay purpose
* anything else              -> ``NONE``

``apply`` then turns a ``Scope`` plus the caller's ``?stream=`` request into the
one id to query. A scoped credential asking for a different stream is refused
with 403 -- never silently downgraded to its own stream, because a caller that
believes it is reading stream B must not be shown stream A's data.

Nothing here enforces at the WebSocket accept boundary yet: enforcement is a
separate switch (``TIKBOX_WS_REQUIRE_SCOPE``). This module is the foundation.
"""

from __future__ import annotations

import logging
from contextlib import closing
from dataclasses import dataclass

from fastapi import HTTPException

from . import auth, config, streamaccess, streamer_auth
from .db import get_connection

logger = logging.getLogger("tikbox.scoping")

PURPOSE_APP = "app"
PURPOSE_OVERLAY = "overlay"


@dataclass(frozen=True)
class Scope:
    """What a caller may see: everything, one stream, or nothing."""

    kind: str  # "all" | "stream" | "none"
    stream_id: str | None = None

    def is_all(self) -> bool:
        return self.kind == "all"

    def is_none(self) -> bool:
        return self.kind == "none"

    def is_stream(self) -> bool:
        return self.kind == "stream"

    def allows(self, stream_id: str | None) -> bool:
        """True if this scope may receive an event stamped ``stream_id``.

        A frame with no stream (control frames: overlay visibility, settings
        broadcasts) is not tenant data, so every non-NONE scope may see it.
        """
        if self.kind == "all":
            return True
        if self.kind == "stream":
            return stream_id is None or str(stream_id) == self.stream_id
        return False

    def __repr__(self) -> str:  # keeps logs readable without leaking anything
        if self.kind == "stream":
            return f"Scope(stream={self.stream_id!r})"
        return f"Scope({self.kind})"


ALL = Scope("all")
NONE = Scope("none")


def for_stream(stream_id: str) -> Scope:
    return Scope("stream", str(stream_id))


# --- Server-side state --------------------------------------------------------


def _stream_row(stream_id: str):
    with closing(get_connection()) as conn:
        return conn.execute(
            "SELECT id, enabled, code_version FROM streams WHERE id = ?",
            (stream_id,),
        ).fetchone()


def stream_is_visible(stream_id: str) -> bool:
    row = _stream_row(stream_id)
    return row is not None and bool(row["enabled"])


def first_enabled_stream() -> str | None:
    with closing(get_connection()) as conn:
        row = conn.execute(
            "SELECT id FROM streams WHERE enabled = 1 "
            "ORDER BY sort_order ASC, id ASC LIMIT 1"
        ).fetchone()
    return row["id"] if row is not None else None


def _operator_scope(request) -> Scope | None:
    cookies = getattr(request, "cookies", None) or {}
    value = cookies.get(auth.SESSION_COOKIE)
    if not value:
        return None
    if auth.verify_session(value, config.TIKBOX_SESSION_SECRET, config.TIKBOX_OWNER_EMAIL):
        return ALL
    return None


def _streamcode_scope(request) -> Scope | None:
    cookies = getattr(request, "cookies", None) or {}
    session = streamaccess.verify_code_session(cookies.get(streamaccess.COOKIE_NAME))
    if session is None:
        return None
    row = _stream_row(session.stream_id)
    if row is None or not bool(row["enabled"]):
        return None
    # A rotated code bumps code_version; every cookie minted for the old code
    # stops matching without a session store to purge.
    if int(row["code_version"] or 0) != session.code_version:
        return None
    return for_stream(session.stream_id)


def _streamer_scope(request) -> Scope | None:
    cookies = getattr(request, "cookies", None) or {}
    open_id = streamer_auth.verify_streamer_session(
        cookies.get(streamer_auth.COOKIE_NAME)
    )
    if not open_id:
        return None
    stream_id = streamer_auth._granted_stream_id(open_id)
    if not stream_id or not stream_is_visible(stream_id):
        return None
    return for_stream(stream_id)


def _overlay_key_values(request) -> list[str]:
    """Every overlay-key value this request supplied, in a fixed order.

    Only three carriers exist, and all three are tokens the server verifies
    against a hash in the database: the ``k`` query parameter (what the mint
    panel and the overlay hub emit into the URLs they hand out), the older
    ``key`` query parameter, and the ``X-Overlay-Key`` header. A cookie or a
    request body is never consulted: either would let the caller assert an
    identity instead of proving one.
    """
    values: list[str] = []
    params = getattr(request, "query_params", None)
    if params is not None:
        for name in ("k", "key"):
            try:
                value = params.get(name)
            except AttributeError:  # pragma: no cover - non-mapping stub
                value = None
            if value:
                values.append(value)
    headers = getattr(request, "headers", None)
    if headers is not None:
        header = headers.get("x-overlay-key")
        if header:
            values.append(header)
    return values


def _overlay_key_token(request) -> str | None:
    """The one token the caller supplied, or None.

    ``k`` is primary because it is what the product's own URLs carry; ``key``
    and ``X-Overlay-Key`` are accepted as aliases. If two carriers disagree
    there is no safe pick -- honouring one would silently ignore the other -- so
    the request is refused (400) instead of guessed at.
    """
    values = _overlay_key_values(request)
    if not values:
        return None
    first = values[0]
    if any(value != first for value in values[1:]):
        raise HTTPException(
            status_code=400,
            detail="conflicting overlay key values",
        )
    return first


def _overlay_scope(request) -> Scope | None:
    token = _overlay_key_token(request)
    if not token:
        return None
    stream_id = streamaccess.verify_overlay_key(token, purpose=PURPOSE_OVERLAY)
    if not stream_id or not stream_is_visible(stream_id):
        return None
    return for_stream(stream_id)


def resolve_scope(request, *, purpose: str = PURPOSE_APP) -> Scope:
    """Derive the caller's scope from credentials the server can verify.

    Order matters only for cost, not authority: each branch is independently
    sound. Overlay keys are consulted **only** when ``purpose`` is an overlay
    purpose, so a leaked key cannot unlock the events API or /ws.
    """
    scope = _operator_scope(request)
    if scope is not None:
        return scope
    scope = _streamcode_scope(request)
    if scope is not None:
        return scope
    scope = _streamer_scope(request)
    if scope is not None:
        return scope
    if purpose == PURPOSE_OVERLAY:
        scope = _overlay_scope(request)
        if scope is not None:
            return scope
    return NONE


# --- Applying a scope ---------------------------------------------------------


def apply(scope: Scope, requested_stream: str | None = None) -> str | None:
    """The one stream id this request should query.

    ``ALL``     -> ``requested_stream`` or the first enabled stream (today's
                   behaviour for every existing caller).
    ``STREAM``  -> the credential's stream; 403 if the caller asked for another.
    ``NONE``    -> None; the caller decides (401/403/redirect), because this
                   module has no business picking a status for a route it does
                   not own.
    """
    if scope.is_all():
        if requested_stream:
            return requested_stream
        return first_enabled_stream()
    if scope.is_stream():
        if requested_stream and str(requested_stream) != scope.stream_id:
            raise HTTPException(
                status_code=403,
                detail="This credential may only access its own stream",
            )
        return scope.stream_id
    return None
