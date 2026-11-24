"""JockeyBox local API client.

Verified against the app source:

  * routes: ``src/JockeyBox/Api/CueApiRouter.cs`` — ``GET /cues``,
    ``POST /cue/{deck}/{slot}/{action}`` (deck ``a``|``b``, slot ``1``-``8``,
    ``q`` or ``quick``, action ``recall``|``capture``),
    ``POST /transport/{deck}/playpause``, ``POST /transport/ab``,
    ``POST /transport/sync/{deck|volume|tempo}``;
  * soundboard/state routes: ``src/JockeyBox/Api/LocalApiServer.cs`` —
    ``GET /sounds``, ``GET /state``, ``POST /sounds/add`` (``{path}`` or
    ``{url}``), ``POST /stop-all``;
  * auth: every request carries ``X-JockeyBox-Token`` and any request with an
    ``Origin``/``Referer`` header is rejected (LocalApiServer.cs:353);
  * port: 17890 is a base, the app binds the next free port when it is busy
    (LocalApiServer.cs:35,97), so the client probes upward.
"""

from __future__ import annotations

import logging
from typing import Any, Dict, List, Optional
from urllib.parse import urlsplit, urlunsplit

import aiohttp

from .. import config

logger = logging.getLogger("tikbox.livebox.jockeybox")

DECKS = ("a", "b")
SYNC_NAMES = ("deck", "volume", "tempo")
CUE_ACTIONS = ("recall", "capture")


class JockeyBoxError(Exception):
    """Base class for every JockeyBox client failure."""


class JockeyBoxUnavailable(JockeyBoxError):
    """No JockeyBox answered on the configured port or the ports above it."""


class JockeyBoxRequestError(JockeyBoxError):
    """JockeyBox answered, but refused the request."""

    def __init__(self, status: int, body: str):
        self.status = status
        self.body = body
        super().__init__(f"jockeybox returned {status}: {body[:200]}")


def _slot_text(slot: Any) -> str:
    """Accept 1-8, ``q``/``quick`` (slot 0, the quick cue)."""
    text = str(slot).strip().lower()
    if text in ("q", "quick", "0"):
        return "q"
    try:
        value = int(text)
    except ValueError as exc:
        raise JockeyBoxError(f"invalid cue slot {slot!r}; expected 1-8, q or quick") from exc
    if not 1 <= value <= 8:
        raise JockeyBoxError(f"invalid cue slot {slot!r}; expected 1-8, q or quick")
    return str(value)


def _deck_text(deck: Any) -> str:
    text = str(deck).strip().lower()
    if text not in DECKS:
        raise JockeyBoxError(f"invalid deck {deck!r}; expected a or b")
    return text


def cue_path(deck: Any, slot: Any, action: str) -> str:
    """``/cue/{deck}/{slot}/{action}`` exactly as CueApiRouter.HandleCue parses it."""
    if action not in CUE_ACTIONS:
        raise JockeyBoxError(f"invalid cue action {action!r}; expected recall or capture")
    return f"/cue/{_deck_text(deck)}/{_slot_text(slot)}/{action}"


def transport_path(deck: Any, action: str = "playpause") -> str:
    return f"/transport/{_deck_text(deck)}/{action}"


class JockeyBoxClient:
    def __init__(
        self,
        base_url: Optional[str] = None,
        token: Optional[str] = None,
        port_scan: Optional[int] = None,
        timeout: float = 5.0,
    ):
        self.base_url = (base_url or config.JOCKEYBOX_URL).rstrip("/")
        self.token = config.JOCKEYBOX_TOKEN if token is None else token
        self.port_scan = config.JOCKEYBOX_PORT_SCAN if port_scan is None else port_scan
        self.timeout = timeout
        self._resolved: Optional[str] = None
        self._session: Optional[aiohttp.ClientSession] = None

    # -- plumbing -----------------------------------------------------------

    @property
    def headers(self) -> Dict[str, str]:
        return {"X-JockeyBox-Token": self.token}

    def _candidates(self) -> List[str]:
        parts = urlsplit(self.base_url)
        base_port = parts.port or 80
        scheme = parts.scheme or "http"
        out = [urlunsplit((scheme, parts.netloc, "", "", ""))]
        for offset in range(1, max(0, self.port_scan) + 1):
            netloc = f"{parts.hostname}:{base_port + offset}"
            out.append(urlunsplit((scheme, netloc, "", "", "")))
        return out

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

    async def base(self) -> str:
        """First base URL that answers ``GET /cues`` with the token."""
        if self._resolved:
            return self._resolved
        session = await self._get_session()
        tried = []
        for candidate in self._candidates():
            tried.append(candidate)
            try:
                async with session.get(candidate + "/cues", headers=self.headers) as resp:
                    if resp.status == 200:
                        self._resolved = candidate
                        logger.info("jockeybox found at %s", candidate)
                        return candidate
            except (aiohttp.ClientError, OSError):
                continue
        raise JockeyBoxUnavailable(
            "no JockeyBox answered /cues on " + ", ".join(tried)
        )

    async def _request(self, method: str, path: str, payload: Optional[Dict[str, Any]] = None) -> Any:
        base = await self.base()
        session = await self._get_session()
        try:
            async with session.request(
                method, base + path, json=payload, headers=self.headers
            ) as resp:
                text = await resp.text()
                if resp.status >= 400:
                    raise JockeyBoxRequestError(resp.status, text)
                if not text.strip():
                    return {}
                try:
                    return await resp.json(content_type=None)
                except ValueError:
                    return {"raw": text}
        except (aiohttp.ClientError, OSError) as exc:
            self._resolved = None
            raise JockeyBoxUnavailable(f"jockeybox {method} {path} failed: {exc}") from exc

    # -- cue / transport surface -------------------------------------------

    async def get_cues(self) -> Any:
        return await self._request("GET", "/cues")

    async def recall(self, deck: Any = "a", slot: Any = 1) -> Any:
        return await self._request("POST", cue_path(deck, slot, "recall"))

    async def capture(self, deck: Any = "a", slot: Any = 1) -> Any:
        return await self._request("POST", cue_path(deck, slot, "capture"))

    async def play_pause(self, deck: Any = "a") -> Any:
        return await self._request("POST", transport_path(deck, "playpause"))

    async def set_ab(self, enabled: bool) -> Any:
        return await self._request("POST", "/transport/ab", {"enabled": bool(enabled)})

    async def set_sync(self, name: str, enabled: bool) -> Any:
        if name not in SYNC_NAMES:
            raise JockeyBoxError(f"invalid sync {name!r}; expected deck, volume or tempo")
        return await self._request("POST", f"/transport/sync/{name}", {"enabled": bool(enabled)})

    # -- soundboard / state surface ----------------------------------------

    async def get_sounds(self) -> Any:
        return await self._request("GET", "/sounds")

    async def get_state(self) -> Any:
        return await self._request("GET", "/state")

    async def add_sound(self, path: Optional[str] = None, url: Optional[str] = None) -> Any:
        if not path and not url:
            raise JockeyBoxError("add_sound needs either path or url")
        payload: Dict[str, Any] = {}
        if path:
            payload["path"] = path
        if url:
            payload["url"] = url
        return await self._request("POST", "/sounds/add", payload)

    async def stop_all(self) -> Any:
        return await self._request("POST", "/stop-all")
