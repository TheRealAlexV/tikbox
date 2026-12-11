"""Euler live-analytics details: fetch, refresh, cache, normalise.

One endpoint, one owner-scoped grant:

``GET https://api.eulerstream.com/webcast/anchors/me/rooms/{room_id}/details``
with ``x-oauth-token: <access token>``. The token is bound to the TikTok account
that scanned the QR code, so the path segment ``me`` is that account, not TikBox.

Two things about the payload are load-bearing and easy to lose:

* Euler's own spec misspells the section breakdown as ``views_by_setion``. We
  accept that spelling (and the correct one if it ever appears) and report which
  one we saw as ``raw_misspelled_section``.
* Euler has already misspelled a field once. A payload without
  ``traffic_info.total`` is a **shape change**, not "no traffic": callers get a
  structured error naming the keys that are actually present. Returning an empty
  object here would show an operator a zeroed dashboard and look like a quiet
  night.

``x-oauth-token`` is never sent alongside ``x-cookie-header``: the two auth
mechanisms are mutually exclusive on Euler's side, and mixing them yields a
confusing 401.
"""

from __future__ import annotations

import logging
import time
from typing import Any, Optional
from urllib.parse import quote

import httpx

from . import euler_oauth

logger = logging.getLogger("tikbox.euler.analytics")

#: Same host order as the token endpoint: the alias is a fallback, not a copy.
ANALYTICS_HOSTS = euler_oauth.TOKEN_HOSTS
DETAILS_PATH = "/webcast/anchors/me/rooms/{room_id}/details"

#: A busy room's numbers move every few seconds; 60 s keeps Euler calls cheap
#: enough for a dashboard poll without showing an operator stale figures across
#: a whole ad break.
CACHE_TTL_SECONDS = 60

TRAFFIC_KEYS = ("following", "live_recomm", "others", "share", "video_recomm")
CONVERSION_KEYS = ("unique_viewers", "impression_viewers", "gifters")
VIEWER_KEYS = ("follower", "non_follower")

_cache: dict[str, tuple[float, dict]] = {}


class ShapeChangedError(RuntimeError):
    """The payload no longer has ``traffic_info.total``.

    ``present`` names the keys that *are* there, at the level that failed, so a
    future Euler rename is a one-line fix instead of a guessing game.
    """

    def __init__(self, where: str, present: list[str]) -> None:
        self.where = where
        self.present = present
        super().__init__(
            f"Euler analytics payload changed: {where} is missing; present keys: "
            + (", ".join(present) if present else "<none>")
        )


async def _request(method: str, url: str, **kwargs: Any) -> httpx.Response:
    """Transport seam; tests replace this and never touch the network."""
    async with httpx.AsyncClient(timeout=10) as client:
        return await client.request(method, url, **kwargs)


def clear_cache() -> None:
    _cache.clear()


def _cache_get(room_id: str, now: float) -> Optional[dict]:
    hit = _cache.get(room_id)
    if not hit:
        return None
    stamped, value = hit
    if stamped + CACHE_TTL_SECONDS <= now:
        _cache.pop(room_id, None)
        return None
    return dict(value)


def _cache_put(room_id: str, value: dict, now: float) -> None:
    _cache[room_id] = (now, dict(value))


def _int(value: Any) -> int:
    """Coerce a count. ``bool`` is refused: JSON ``true`` is not a viewer count."""
    if isinstance(value, bool) or value is None:
        return 0
    try:
        return int(value)
    except (TypeError, ValueError):
        try:
            return int(float(value))
        except (TypeError, ValueError):
            return 0


def _pick(source: dict, keys: tuple[str, ...]) -> dict:
    return {key: _int(source.get(key)) for key in keys}


def normalise(payload: Any) -> dict:
    """Map Euler's details body to the shape TikBox serves.

    Raises :class:`ShapeChangedError` rather than fabricating zeros when the
    documented spine is absent.
    """
    body = payload if isinstance(payload, dict) else {}
    data = body.get("data") if isinstance(body.get("data"), dict) else body

    traffic_info = data.get("traffic_info")
    if not isinstance(traffic_info, dict):
        raise ShapeChangedError("data.traffic_info", sorted(data.keys()))
    total = traffic_info.get("total")
    if not isinstance(total, dict):
        raise ShapeChangedError("data.traffic_info.total", sorted(traffic_info.keys()))

    conversion = data.get("traffic_conversion")
    if not isinstance(conversion, dict):
        raise ShapeChangedError(
            "data.traffic_conversion", sorted(data.keys())
        )

    detailed = data.get("detailed_metrics")
    viewers: dict = {}
    if isinstance(detailed, dict) and isinstance(detailed.get("viewers"), dict):
        viewers = detailed["viewers"]

    misspelled = "views_by_setion" in data
    if not misspelled:
        # A correctly spelled key is accepted too; it is simply not the
        # fingerprint this payload is known by.
        if "views_by_section" in data:
            misspelled = False

    return {
        "traffic": _pick(total, TRAFFIC_KEYS),
        "conversion": _pick(conversion, CONVERSION_KEYS),
        "viewers": _pick(viewers, VIEWER_KEYS),
        "raw_misspelled_section": bool(misspelled),
    }


async def fetch_details(room_id: str, token: str) -> dict:
    """GET the details payload with ``x-oauth-token``. Returns the JSON body."""
    path = DETAILS_PATH.format(room_id=quote(str(room_id), safe="@"))
    headers = {"x-oauth-token": token, "accept": "application/json"}
    last_error: Exception | None = None
    last_status: int | None = None
    last_body = ""
    for host in ANALYTICS_HOSTS:
        try:
            response = await _request("GET", f"{host}{path}", headers=headers)
        except httpx.HTTPError as exc:
            last_error = exc
            continue
        last_status = response.status_code
        if 200 <= response.status_code < 300:
            try:
                body = response.json()
            except ValueError:
                raise EulerAnalyticsError(
                    "analytics endpoint returned non-JSON", response.status_code, response.text
                ) from None
            if not isinstance(body, dict):
                raise EulerAnalyticsError(
                    "analytics endpoint returned a non-object body",
                    response.status_code, response.text,
                )
            return body
        last_body = response.text or ""
        # A 401 is an auth answer, identical on both hosts; do not retry it.
        if response.status_code in (401, 403):
            break
    if last_status in (401, 403):
        raise AuthFailure(last_status)
    raise EulerAnalyticsError(
        "analytics endpoint unreachable or refused", last_status,
        last_body or (str(last_error) if last_error else ""),
    )


class EulerAnalyticsError(RuntimeError):
    def __init__(self, message: str, status: int | None = None, body: str = "") -> None:
        self.status = status
        self.body = (body or "")[:500]
        detail = f"{message} (status={status})" if status is not None else message
        if self.body:
            detail = f"{detail}: {self.body}"
        super().__init__(detail)


class AuthFailure(EulerAnalyticsError):
    """Euler rejected the token (401/403): refresh once, then give up."""


def _token(record: dict | None) -> str:
    if not record or not record.get("access_token"):
        raise euler_oauth.NeedsReauthError("no access token stored; re-authorization required")
    return record["access_token"]


async def get_analytics(room_id: str, now: float | None = None) -> dict:
    """Normalised analytics for one room, cached 60 s, refreshed when stale.

    Refresh happens *before* the call when the token is within
    :data:`euler_oauth.EXPIRY_SKEW_SECONDS` of expiring, and once *after* a 401.
    A refresh failure is :class:`euler_oauth.NeedsReauthError` -- never a retry
    loop, because Euler's refresh token does not renew itself.
    """
    now = now if now is not None else time.time()
    key = str(room_id)
    cached = _cache_get(key, now)
    if cached is not None:
        return cached

    record = euler_oauth.load()
    if euler_oauth.is_expiring(record, now):
        record = await euler_oauth.refresh(now=now)
    token = _token(record)

    try:
        payload = await fetch_details(key, token)
    except AuthFailure:
        # The 401 may be a revoked-but-unexpired token: one refresh, then the
        # operator scans again. No second retry.
        record = await euler_oauth.refresh(now=now)
        payload = await fetch_details(key, _token(record))

    result = normalise(payload)
    _cache_put(key, result, now)
    return result
