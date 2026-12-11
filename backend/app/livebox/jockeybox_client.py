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
  * port/auth: the app publishes ``{port, token, pid, startedUtc}`` to
    ``%APPDATA%\\JockeyBox\\api-endpoint.json``, rewriting it when it rotates
    the token and removing it on clean shutdown. That file is the primary
    discovery source; 17890-walking remains the fallback when it is absent
    (LocalApiServer.cs:35,97).
"""

from __future__ import annotations

import json
import logging
import os
import time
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


#: Parsed endpoint file, cached for ``JOCKEYBOX_ENDPOINT_TTL`` seconds so a
#: token rotation is picked up without restarting TikBox. ``_endpoint_checked``
#: caches the "no file" answer too, so a missing file is not re-read per tick.
_endpoint_value: Optional[Dict[str, Any]] = None
_endpoint_checked: bool = False
_endpoint_checked_at: float = 0.0

#: Base URLs that already answered ``/cues``, keyed by the configured base.
#: Lives at module level because callers (song ticker, routers) build a fresh
#: client per poll; without this the 17890..17900 sweep repeats every tick.
_resolved_bases: Dict[str, str] = {}

#: Last token source written to the log, so clients built per tick log it once.
_last_logged_source: Optional[str] = None


def endpoint_paths() -> List[str]:
    """Candidate endpoint-file paths, in lookup order.

    Only the environment variable is an override; the configured default is
    tried after ``$APPDATA`` so a native Windows run finds its own file.
    """
    explicit = os.getenv("TIKBOX_JOCKEYBOX_ENDPOINT")
    if explicit:
        return [explicit]
    paths: List[str] = []
    appdata = os.getenv("APPDATA")
    if appdata:
        paths.append(os.path.join(appdata, "JockeyBox", "api-endpoint.json"))
    if config.JOCKEYBOX_ENDPOINT_FILE not in paths:
        paths.append(config.JOCKEYBOX_ENDPOINT_FILE)
    return paths


def read_endpoint(force: bool = False) -> Optional[Dict[str, Any]]:
    """Return ``{"port", "token"}`` from the endpoint file, or ``None``.

    Cached for ``TIKBOX_JOCKEYBOX_ENDPOINT_TTL`` seconds; ``force=True``
    re-reads immediately (a 401 means the token we hold is stale).
    """
    global _endpoint_value, _endpoint_checked, _endpoint_checked_at

    now = time.monotonic()
    ttl = float(os.getenv("TIKBOX_JOCKEYBOX_ENDPOINT_TTL") or config.JOCKEYBOX_ENDPOINT_TTL)
    if (
        not force
        and _endpoint_checked
        and now - _endpoint_checked_at < ttl
    ):
        return _endpoint_value

    value: Optional[Dict[str, Any]] = None
    for path in endpoint_paths():
        try:
            with open(path, "r", encoding="utf-8") as fh:
                data = json.load(fh)
        except (OSError, ValueError):
            continue
        if isinstance(data, dict) and data.get("port") and data.get("token"):
            try:
                value = {"port": int(data["port"]), "token": str(data["token"])}
            except (TypeError, ValueError):
                continue
            break

    _endpoint_value, _endpoint_checked, _endpoint_checked_at = value, True, now
    return value


def invalidate_endpoint() -> None:
    """Forget the cached endpoint file so the next call re-reads it."""
    global _endpoint_checked
    _endpoint_checked = False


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
        #: Explicit override: constructor arg, else TIKBOX_JOCKEYBOX_TOKEN.
        #: When neither is set the endpoint file supplies the token.
        self._explicit_token = token
        self._token = ""
        self._token_source = "none"
        self.port_scan = config.JOCKEYBOX_PORT_SCAN if port_scan is None else port_scan
        self.timeout = timeout
        self._resolved: Optional[str] = None
        self._skip_endpoint = False
        self._session: Optional[aiohttp.ClientSession] = None
        self._ensure_token()

    # -- token --------------------------------------------------------------

    def _ensure_token(self) -> None:
        """Precedence: constructor arg/env, then endpoint file, then "" (old default)."""
        global _last_logged_source

        explicit = (
            self._explicit_token
            or os.getenv("TIKBOX_JOCKEYBOX_TOKEN")
            or config.JOCKEYBOX_TOKEN
        )
        if explicit:
            self._set_token(explicit, "env")
            return
        endpoint = read_endpoint()
        if endpoint:
            self._set_token(endpoint["token"], "endpoint file")
        else:
            self._set_token("", "none")

    def _set_token(self, token: str, source: str) -> None:
        global _last_logged_source

        self._token, self._token_source = token, source
        if source == _last_logged_source:
            return
        _last_logged_source = source
        if token:
            # Never the whole token; four chars identify which credential is
            # in play without logging a secret.
            logger.info("jockeybox token source: %s (%s...)", source, token[:4])
        else:
            logger.warning(
                "jockeybox token source: none; every request will get 401 "
                "(set TIKBOX_JOCKEYBOX_TOKEN or let JockeyBox publish %s)",
                endpoint_paths()[0],
            )

    @property
    def token(self) -> str:
        self._ensure_token()
        return self._token

    @token.setter
    def token(self, value: Optional[str]) -> None:
        self._explicit_token = value
        self._set_token(value or "", "env" if value else "none")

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
        """Base URL to talk to.

        Priority: the endpoint file's published port (no probe at all), then a
        base that already answered ``/cues`` earlier in this process, then one
        ``/cues`` sweep while the endpoint file is absent. A failure clears the
        memo, so the sweep only repeats while JockeyBox is unreachable.
        """
        if self._resolved:
            return self._resolved

        endpoint = None if self._skip_endpoint else read_endpoint()
        if endpoint:
            base = f"http://127.0.0.1:{endpoint['port']}"
            self._resolved = base
            logger.debug("jockeybox base %s from endpoint file", base)
            return base

        cached = _resolved_bases.get(self.base_url)
        if cached:
            self._resolved = cached
            return cached

        session = await self._get_session()
        tried = []
        for candidate in self._candidates():
            tried.append(candidate)
            try:
                async with session.get(candidate + "/cues", headers=self.headers) as resp:
                    if resp.status == 200:
                        self._resolved = candidate
                        _resolved_bases[self.base_url] = candidate
                        logger.info("jockeybox found at %s", candidate)
                        return candidate
            except (aiohttp.ClientError, OSError):
                continue
        raise JockeyBoxUnavailable(
            "no JockeyBox answered /cues on " + ", ".join(tried)
        )

    def _forget_base(self) -> None:
        self._resolved = None
        _resolved_bases.pop(self.base_url, None)

    async def _request(self, method: str, path: str, payload: Optional[Dict[str, Any]] = None) -> Any:
        for attempt in (0, 1):
            base = await self.base()
            session = await self._get_session()
            try:
                async with session.request(
                    method, base + path, json=payload, headers=self.headers
                ) as resp:
                    text = await resp.text()
                    if resp.status == 401 and attempt == 0:
                        # The app rotates its token and rewrites the endpoint
                        # file; re-read it and retry once with the new one.
                        held = self._token
                        self._forget_base()
                        invalidate_endpoint()
                        read_endpoint(force=True)
                        self._ensure_token()
                        if self._token and self._token != held:
                            logger.info(
                                "jockeybox 401; re-read endpoint file (token source: %s)",
                                self._token_source,
                            )
                            continue
                    if resp.status >= 400:
                        raise JockeyBoxRequestError(resp.status, text)
                    if not text.strip():
                        return {}
                    try:
                        return await resp.json(content_type=None)
                    except ValueError:
                        return {"raw": text}
            except (aiohttp.ClientError, OSError) as exc:
                self._forget_base()
                invalidate_endpoint()
                if attempt == 0 and not self._skip_endpoint and read_endpoint():
                    # A restarted app publishes a new port; if the file's port
                    # refuses, fall back to the 17890..17900 sweep once.
                    self._skip_endpoint = True
                    continue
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
