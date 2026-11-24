"""ShockBox HTTP client (port 8972, routes auto-prefixed with ``/api/<module>``).

Verified against the app source:

  * ``POST /api/wall/cmd`` — ``modules/wall/server.js:1041``. Body is
    ``{cmd, args?, view?}``; the handler answers the module dispatcher's own
    result plus ``ok``/``note``/``delivered``.
  * ``POST /api/notifications/live`` — ``modules/notifications/routes.js:221``.
    Body is ``{origin?, spec?}`` or ``{poolId?}`` or ``{any: true}``.
    There is no ``/api/notifications/push`` route; this client never calls it.
  * ``POST /api/dialogs/live`` — ``modules/dialogs/routes.js:159``. Same
    envelope as notifications, with ``kind: 'dialog'`` specs.
  * Errors come back as ``{ok: false, error: "..."}`` (docs/CONTRACT.md).

The module prefix rule is ``core/registry.mjs:113``: a route path that starts
with ``/api`` is served verbatim, everything else becomes
``/api/<module-id><path>``.
"""

from __future__ import annotations

import logging
from typing import Any, Dict, Optional

import aiohttp

from .. import config

logger = logging.getLogger("tikbox.livebox.shockbox")


class ShockBoxError(Exception):
    """Base class for every ShockBox client failure."""


class ShockBoxUnavailable(ShockBoxError):
    """ShockBox did not answer."""


class ShockBoxRequestError(ShockBoxError):
    """ShockBox answered with an error envelope or a non-2xx status."""

    def __init__(self, status: int, body: str):
        self.status = status
        self.body = body
        super().__init__(f"shockbox returned {status}: {body[:200]}")


# The routes take exactly these top-level keys; anything else is a caller bug.
_LIVE_KEYS = ("origin", "spec", "poolId", "any")


class ShockBoxClient:
    def __init__(self, base_url: Optional[str] = None, timeout: float = 5.0):
        self.base_url = (base_url or config.SHOCKBOX_URL).rstrip("/")
        self.timeout = timeout
        self._session: Optional[aiohttp.ClientSession] = None

    async def _get_session(self) -> aiohttp.ClientSession:
        if self._session is None or self._session.closed:
            self._session = aiohttp.ClientSession(
                timeout=aiohttp.ClientTimeout(total=self.timeout)
            )
        return self._session

    async def close(self) -> None:
        if self._session and not self._session.closed:
            await self._session.close()
        self._session = None

    async def _request(self, method: str, path: str, payload: Optional[Dict[str, Any]] = None) -> Any:
        session = await self._get_session()
        try:
            async with session.request(method, self.base_url + path, json=payload) as resp:
                text = await resp.text()
                try:
                    data = await resp.json(content_type=None)
                except ValueError:
                    data = {"raw": text}
                if resp.status >= 400:
                    raise ShockBoxRequestError(resp.status, text)
                if isinstance(data, dict) and data.get("ok") is False:
                    raise ShockBoxRequestError(resp.status, str(data.get("error") or text))
                return data
        except (aiohttp.ClientError, OSError) as exc:
            raise ShockBoxUnavailable(f"shockbox {method} {path} failed: {exc}") from exc

    async def health(self) -> Any:
        return await self._request("GET", "/health")

    async def wall_cmd(
        self, cmd: str, args: Optional[Dict[str, Any]] = None, view: Optional[str] = None
    ) -> Any:
        """``POST /api/wall/cmd`` — the wall module's command dispatcher."""
        if not cmd or not isinstance(cmd, str):
            raise ShockBoxError("wall_cmd needs a command name")
        payload: Dict[str, Any] = {"cmd": cmd, "args": args or {}}
        if view is not None:
            payload["view"] = view
        return await self._request("POST", "/api/wall/cmd", payload)

    async def live(self, module: str, payload: Dict[str, Any]) -> Any:
        """Fire a live item into the notifications or dialogs module."""
        if module not in ("notifications", "dialogs"):
            raise ShockBoxError(f"unknown live module {module!r}")
        unknown = set(payload) - set(_LIVE_KEYS)
        if unknown:
            raise ShockBoxError(
                f"unknown live payload keys for {module}: {', '.join(sorted(unknown))}"
            )
        if not payload.get("spec") and not payload.get("poolId") and payload.get("any") is not True:
            raise ShockBoxError("live payload needs spec, poolId or any=true")
        return await self._request("POST", f"/api/{module}/live", payload)

    async def notify_live(
        self,
        spec: Optional[Dict[str, Any]] = None,
        pool_id: Optional[str] = None,
        any_message: bool = False,
        origin: str = "tikbox",
    ) -> Any:
        payload: Dict[str, Any] = {"origin": origin}
        if spec is not None:
            payload["spec"] = spec
        if pool_id is not None:
            payload["poolId"] = pool_id
        if any_message:
            payload["any"] = True
        return await self.live("notifications", payload)

    async def dialog_live(
        self,
        spec: Optional[Dict[str, Any]] = None,
        pool_id: Optional[str] = None,
        any_message: bool = False,
        origin: str = "tikbox",
    ) -> Any:
        payload: Dict[str, Any] = {"origin": origin}
        if spec is not None:
            payload["spec"] = spec
        if pool_id is not None:
            payload["poolId"] = pool_id
        if any_message:
            payload["any"] = True
        return await self.live("dialogs", payload)
