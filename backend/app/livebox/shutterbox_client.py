"""ShutterBox client: named pipe first, then the ws/http surfaces with ?token=.

The app source is not in this repo; the working reference client is
``plugins/com.alex.webcamswitcher.sdPlugin/lib/pipe.js`` and the ecosystem
contract is ``TRAV_LiveBox/docs/CONTRACT.md`` §Transport/Auth:

  * control pipe ``\\\\.\\pipe\\ShutterBox.Control.v1`` — no auth, one JSON
    command per line, the Stream Deck pattern is connect -> ask -> disconnect,
    connect timeout 800 ms, reply timeout 2500 ms, retry delays ``[0, 25, 80]``;
  * ``ws://127.0.0.1:47821/?token=…`` — one JSON command, one JSON reply;
  * ``http://127.0.0.1:47822/?token=…`` — loopback POST, JSON body, the token
    compared against ``ControlToken`` in ``%APPDATA%\\ShutterBox\\config.json``.

The app is Windows-only and may not be running (or the pipe may not exist on
this host), so every call fails soft with a typed error. Nothing here can hang
the caller: the pipe work runs in a worker thread under an asyncio deadline.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
from typing import Any, Dict, List, Optional

import aiohttp

from .. import config

logger = logging.getLogger("tikbox.livebox.shutterbox")

CONNECT_TIMEOUT_S = 0.8
REPLY_TIMEOUT_S = 2.5
RETRY_DELAYS_S = (0.0, 0.025, 0.08)


class ShutterBoxError(Exception):
    """Base class for every ShutterBox client failure."""


class ShutterBoxOffline(ShutterBoxError):
    """The app (or its pipe/listener) is not available."""


class ShutterBoxTimeout(ShutterBoxError):
    """A transport was reachable but no reply arrived in time."""


class ShutterBoxProtocolError(ShutterBoxError):
    """The reply was not a JSON object per line."""


class ShutterBoxUnauthorized(ShutterBoxError):
    """The ?token= was missing or wrong (HTTP 403 / ws close)."""


def _token_from_appdata() -> str:
    """Read ``ControlToken`` from ``%APPDATA%\\ShutterBox\\config.json``."""
    base = os.getenv("APPDATA")
    if not base:
        return ""
    path = os.path.join(base, "ShutterBox", "config.json")
    try:
        with open(path, "r", encoding="utf-8") as handle:
            data = json.load(handle)
    except (OSError, ValueError):
        return ""
    token = data.get("ControlToken") if isinstance(data, dict) else None
    return str(token) if token else ""


class ShutterBoxClient:
    def __init__(
        self,
        pipe_path: Optional[str] = None,
        ws_url: Optional[str] = None,
        http_url: Optional[str] = None,
        token: Optional[str] = None,
        connect_timeout: float = CONNECT_TIMEOUT_S,
        reply_timeout: float = REPLY_TIMEOUT_S,
        retry_delays: tuple = RETRY_DELAYS_S,
    ):
        self.pipe_path = pipe_path or config.SHUTTERBOX_PIPE
        self.ws_url = (ws_url or config.SHUTTERBOX_WS_URL).rstrip("/")
        self.http_url = (http_url or config.SHUTTERBOX_HTTP_URL).rstrip("/")
        self.token = config.SHUTTERBOX_TOKEN if token is None else token
        if not self.token:
            # On the Windows rig the token lives in the app's own config file;
            # %APPDATA% is absent elsewhere, so this is a silent no-op there.
            self.token = _token_from_appdata()
        self.connect_timeout = connect_timeout
        self.reply_timeout = reply_timeout
        self.retry_delays = retry_delays
        self._pipe_lock: Optional[asyncio.Lock] = None

    # -- URLs (pure, so they can be asserted without a live app) ------------

    def ws_url_with_token(self) -> str:
        return f"{self.ws_url}/?token={self.token}"

    def http_url_with_token(self) -> str:
        return f"{self.http_url}/?token={self.token}"

    # -- named pipe ---------------------------------------------------------

    def _pipe_once(self, commands: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
        """Blocking connect -> ask -> disconnect. Runs in a worker thread."""
        import select
        import time

        deadline = time.monotonic() + self.connect_timeout + self.reply_timeout
        try:
            fd = os.open(self.pipe_path, os.O_RDWR | getattr(os, "O_BINARY", 0))
        except FileNotFoundError as exc:
            raise ShutterBoxOffline(f"shutterbox pipe not found: {self.pipe_path}") from exc
        except OSError as exc:
            raise ShutterBoxOffline(f"shutterbox pipe unavailable: {self.pipe_path}: {exc}") from exc
        try:
            payload = ("\n".join(json.dumps(c) for c in commands) + "\n").encode("utf-8")
            os.write(fd, payload)
            buf = b""
            replies: List[Dict[str, Any]] = []
            while len(replies) < len(commands):
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise ShutterBoxTimeout(
                        f"shutterbox pipe replied with {len(replies)}/{len(commands)} lines"
                    )
                try:
                    ready, _, _ = select.select([fd], [], [], remaining)
                except (OSError, ValueError):
                    # Windows pipes are not selectable; fall back to a direct read.
                    ready = [fd]
                if not ready:
                    raise ShutterBoxTimeout("shutterbox pipe reply timed out")
                chunk = os.read(fd, 65536)
                if not chunk:
                    break
                buf += chunk
                while b"\n" in buf:
                    line, buf = buf.split(b"\n", 1)
                    if not line.strip():
                        continue
                    try:
                        replies.append(json.loads(line.decode("utf-8")))
                    except ValueError as exc:
                        raise ShutterBoxProtocolError(
                            f"bad shutterbox reply: {line[:120]!r}"
                        ) from exc
            if len(replies) < len(commands):
                raise ShutterBoxOffline(
                    f"shutterbox closed the pipe after {len(replies)}/{len(commands)} replies"
                )
            return replies
        finally:
            try:
                os.close(fd)
            except OSError:  # pragma: no cover - best effort
                pass

    async def pipe(self, commands: Any) -> List[Dict[str, Any]]:
        """Send one or more commands over the pipe, serially, with the reference retries."""
        cmds = commands if isinstance(commands, list) else [commands]
        if not cmds:
            raise ShutterBoxError("no commands given")
        if self._pipe_lock is None:
            self._pipe_lock = asyncio.Lock()
        last: Optional[Exception] = None
        async with self._pipe_lock:
            for delay in self.retry_delays:
                if delay:
                    await asyncio.sleep(delay)
                try:
                    return await asyncio.wait_for(
                        asyncio.to_thread(self._pipe_once, cmds),
                        self.connect_timeout + self.reply_timeout + 0.2,
                    )
                except (ShutterBoxProtocolError, ShutterBoxTimeout, ShutterBoxOffline) as exc:
                    last = exc
                except asyncio.TimeoutError as exc:
                    last = ShutterBoxTimeout("shutterbox pipe deadline exceeded")
                    logger.debug("pipe thread overran deadline: %s", exc)
                except OSError as exc:
                    last = ShutterBoxOffline(f"shutterbox pipe failed: {exc}")
        raise last if last else ShutterBoxOffline("shutterbox pipe failed")

    # -- websocket ----------------------------------------------------------

    async def ws(self, command: Dict[str, Any], timeout: Optional[float] = None) -> Any:
        """One JSON command over ``ws://127.0.0.1:47821/?token=``, one JSON reply."""
        try:
            async with aiohttp.ClientSession() as session:
                async with session.ws_connect(
                    self.ws_url_with_token(),
                    timeout=aiohttp.ClientTimeout(total=timeout or self.reply_timeout),
                ) as ws:
                    await ws.send_json(command)
                    reply = await ws.receive()
                    if reply.type == aiohttp.WSMsgType.TEXT:
                        return json.loads(reply.data)
                    if reply.type in (aiohttp.WSMsgType.CLOSE, aiohttp.WSMsgType.CLOSED):
                        raise ShutterBoxUnauthorized(
                            f"shutterbox ws closed: {reply.extra or 'token rejected?'}"
                        )
                    raise ShutterBoxProtocolError(f"unexpected ws frame {reply.type}")
        except aiohttp.WSServerHandshakeError as exc:
            if exc.status in (401, 403):
                raise ShutterBoxUnauthorized("shutterbox ws token rejected") from exc
            raise ShutterBoxOffline(f"shutterbox ws handshake failed: {exc}") from exc
        except (aiohttp.ClientError, OSError) as exc:
            raise ShutterBoxOffline(f"shutterbox ws unavailable: {exc}") from exc
        except asyncio.TimeoutError as exc:
            raise ShutterBoxTimeout("shutterbox ws reply timed out") from exc
        except ValueError as exc:
            raise ShutterBoxProtocolError("shutterbox ws reply was not JSON") from exc

    # -- http ---------------------------------------------------------------

    async def http(self, command: Dict[str, Any], timeout: Optional[float] = None) -> Any:
        """Loopback POST to ``http://127.0.0.1:47822/?token=``."""
        try:
            async with aiohttp.ClientSession(
                timeout=aiohttp.ClientTimeout(total=timeout or self.reply_timeout)
            ) as session:
                async with session.post(self.http_url_with_token(), json=command) as resp:
                    text = await resp.text()
                    if resp.status in (401, 403):
                        raise ShutterBoxUnauthorized("shutterbox http token rejected")
                    if resp.status >= 400:
                        raise ShutterBoxError(f"shutterbox http {resp.status}: {text[:200]}")
                    if not text.strip():
                        return {}
                    try:
                        return json.loads(text)
                    except ValueError as exc:
                        raise ShutterBoxProtocolError("shutterbox http reply was not JSON") from exc
        except (aiohttp.ClientError, OSError) as exc:
            raise ShutterBoxOffline(f"shutterbox http unavailable: {exc}") from exc
        except asyncio.TimeoutError as exc:
            raise ShutterBoxTimeout("shutterbox http reply timed out") from exc
