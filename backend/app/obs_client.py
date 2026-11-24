"""OBS WebSocket v5 client (obs-websocket 5.x JSON protocol).

The protocol shape is taken from the working Node implementation in
``/home/alex/OBS/shockbox/core/obs.mjs``: op 0 Hello, op 1 Identify, op 2
Identified, op 5 Event, op 6 Request, op 7 RequestResponse.

Design rules:
  * one shared connection per process, lazily opened and kept alive;
  * every request is correlated on ``requestId`` with a timeout;
  * a failed/closed socket fails the pending futures and reconnects with
    exponential backoff instead of parking in "connecting" forever;
  * nothing here blocks the event loop.
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import json
import logging
from typing import Any, Awaitable, Callable, Dict, List, Optional

import aiohttp

from . import config

logger = logging.getLogger("tikbox.obs")

OP_HELLO = 0
OP_IDENTIFY = 1
OP_IDENTIFIED = 2
OP_EVENT = 5
OP_REQUEST = 6
OP_REQUEST_RESPONSE = 7


class ObsError(Exception):
    """Base class for every OBS client failure."""


class ObsUnavailable(ObsError):
    """OBS is not reachable (or is inside its reconnect backoff window)."""


class ObsAuthError(ObsError):
    """The server demanded authentication and the password is missing/wrong."""


class ObsProtocolError(ObsError):
    """The peer did not speak obs-websocket v5."""


class ObsTimeout(ObsError):
    """A request received no response in time."""


class ObsRequestError(ObsError):
    """OBS answered with ``requestStatus.result == false``."""

    def __init__(self, code: int, comment: str):
        self.code = code
        self.comment = comment
        super().__init__(f"obs request failed ({code}): {comment}")


def build_auth_string(password: str, salt: str, challenge: str) -> str:
    """The v5 auth value: base64(sha256(base64(sha256(password+salt)) + challenge))."""
    secret = base64.b64encode(
        hashlib.sha256((password + salt).encode("utf-8")).digest()
    ).decode("ascii")
    return base64.b64encode(
        hashlib.sha256((secret + challenge).encode("utf-8")).digest()
    ).decode("ascii")


class ObsClient:
    """Minimal, production-shaped obs-websocket v5 client."""

    def __init__(
        self,
        url: Optional[str] = None,
        password: Optional[str] = None,
        request_timeout: float = 10.0,
        connect_timeout: float = 10.0,
        min_backoff: float = 0.5,
        max_backoff: float = 30.0,
        event_subscriptions: int = 0,
    ):
        self.url = url or config.OBS_URL
        self.password = config.OBS_PASSWORD if password is None else password
        self.request_timeout = request_timeout
        self.connect_timeout = connect_timeout
        self.min_backoff = min_backoff
        self.max_backoff = max_backoff
        self.event_subscriptions = event_subscriptions

        self._session: Optional[aiohttp.ClientSession] = None
        self._ws: Optional[aiohttp.ClientWebSocketResponse] = None
        self._identified = False
        self._pending: Dict[str, asyncio.Future] = {}
        self._counter = 0
        self._recv_task: Optional[asyncio.Task] = None
        self._reconnect_task: Optional[asyncio.Task] = None
        self._connect_lock: Optional[asyncio.Lock] = None
        self._backoff = min_backoff
        self._next_attempt = 0.0
        self._closed = False
        self._event_handlers: List[Callable[[Dict[str, Any]], Awaitable[None]]] = []

    # -- lifecycle ----------------------------------------------------------

    def on_event(self, handler: Callable[[Dict[str, Any]], Awaitable[None]]) -> None:
        self._event_handlers.append(handler)

    @property
    def identified(self) -> bool:
        return self._identified

    async def close(self) -> None:
        """Shut down cleanly: no reconnect, no pending futures left behind."""
        self._closed = True
        for task in (self._reconnect_task, self._recv_task):
            if task and not task.done():
                task.cancel()
        self._reconnect_task = None
        self._recv_task = None
        await self._drop_socket("client closed")
        if self._session and not self._session.closed:
            await self._session.close()
        self._session = None
        if self._connect_lock and self._connect_lock.locked():  # pragma: no cover
            self._connect_lock.release()
        self._connect_lock = None

    async def __aenter__(self) -> "ObsClient":
        await self._ensure_connected()
        return self

    async def __aexit__(self, *exc_info) -> None:
        await self.close()

    async def _get_session(self) -> aiohttp.ClientSession:
        if self._session is None or self._session.closed:
            self._session = aiohttp.ClientSession()
        return self._session

    async def _ensure_connected(self) -> None:
        if self._closed:
            raise ObsUnavailable("obs client is closed")
        if self._identified and self._ws is not None:
            return
        if self._connect_lock is None:
            self._connect_lock = asyncio.Lock()
        async with self._connect_lock:
            if self._identified and self._ws is not None:
                return
            loop = asyncio.get_running_loop()
            if loop.time() < self._next_attempt:
                raise ObsUnavailable(
                    f"obs reconnect backoff active ({self._next_attempt - loop.time():.1f}s left)"
                )
            await self._connect()

    async def _connect(self) -> None:
        session = await self._get_session()
        ws = None
        try:
            ws = await asyncio.wait_for(
                session.ws_connect(self.url, max_msg_size=0), self.connect_timeout
            )
            hello = await asyncio.wait_for(ws.receive_json(), self.connect_timeout)
            if hello.get("op") != OP_HELLO:
                raise ObsProtocolError(f"expected Hello, got op {hello.get('op')}")
            auth = (hello.get("d") or {}).get("authentication") or None
            payload: Dict[str, Any] = {
                "rpcVersion": 1,
                "eventSubscriptions": self.event_subscriptions,
            }
            if auth:
                if not self.password:
                    raise ObsAuthError("obs requires a password but OBS_WEBSOCKET_PASSWORD is empty")
                payload["authentication"] = build_auth_string(
                    self.password, auth.get("salt", ""), auth.get("challenge", "")
                )
            await ws.send_json({"op": OP_IDENTIFY, "d": payload})
            await asyncio.wait_for(self._await_identified(ws), self.connect_timeout)
        except (asyncio.TimeoutError, ObsAuthError, ObsProtocolError, OSError, aiohttp.ClientError) as exc:
            if ws is not None:
                try:
                    await ws.close()
                except Exception:  # pragma: no cover - best effort
                    pass
            await self._note_failure(exc)
            raise self._as_typed(exc) from exc

        self._ws = ws
        self._identified = True
        self._closed = False
        self._backoff = self.min_backoff
        self._next_attempt = 0.0
        self._recv_task = asyncio.create_task(self._recv_loop(ws), name="obs-recv")
        logger.info("obs connected: %s", self.url)

    async def _await_identified(self, ws: aiohttp.ClientWebSocketResponse) -> None:
        while True:
            frame = await ws.receive_json()
            op = frame.get("op")
            if op == OP_IDENTIFIED:
                return
            if op == OP_EVENT:
                continue
            if op == OP_HELLO:
                continue
            raise ObsProtocolError(f"unexpected op {op} during handshake")

    async def _note_failure(self, exc: BaseException) -> None:
        if isinstance(exc, ObsAuthError):
            # A wrong password will not fix itself; do not hammer the server.
            self._next_attempt = asyncio.get_running_loop().time() + self.max_backoff
            logger.error("obs auth failed: %s", exc)
            return
        delay = self._backoff
        self._backoff = min(self.max_backoff, self._backoff * 2)
        self._next_attempt = asyncio.get_running_loop().time() + delay
        logger.warning("obs connection failed (%s); retry in %.1fs", exc, delay)

    @staticmethod
    def _as_typed(exc: BaseException) -> ObsError:
        if isinstance(exc, ObsError):
            return exc
        if isinstance(exc, asyncio.TimeoutError):
            return ObsUnavailable("obs handshake timed out")
        return ObsUnavailable(f"obs unreachable: {exc}")

    async def _drop_socket(self, reason: str) -> None:
        ws, self._ws = self._ws, None
        self._identified = False
        if ws is not None:
            try:
                await ws.close()
            except Exception:  # pragma: no cover - best effort
                pass
        self._fail_pending(reason)

    def _fail_pending(self, reason: str) -> None:
        for fut in self._pending.values():
            if not fut.done():
                fut.set_exception(ObsUnavailable(reason))
        self._pending.clear()

    async def _recv_loop(self, ws: aiohttp.ClientWebSocketResponse) -> None:
        reason = "obs connection closed"
        try:
            while True:
                msg = await ws.receive()
                if msg.type == aiohttp.WSMsgType.TEXT:
                    self._handle_frame(msg.data)
                elif msg.type in (
                    aiohttp.WSMsgType.CLOSE,
                    aiohttp.WSMsgType.CLOSING,
                    aiohttp.WSMsgType.CLOSED,
                ):
                    reason = "obs sent close"
                    break
                elif msg.type == aiohttp.WSMsgType.ERROR:
                    reason = f"obs socket error: {ws.exception()}"
                    break
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # pragma: no cover - transport noise
            reason = f"obs socket died: {exc}"
        finally:
            if self._ws is ws:
                self._identified = False
                self._ws = None
                self._fail_pending(reason)
            if not self._closed:
                self._schedule_reconnect()

    def _schedule_reconnect(self) -> None:
        if self._reconnect_task and not self._reconnect_task.done():
            return
        if self._closed:
            return
        self._reconnect_task = asyncio.create_task(self._reconnect(), name="obs-reconnect")

    async def _reconnect(self) -> None:
        loop = asyncio.get_running_loop()
        delay = max(0.0, self._next_attempt - loop.time())
        try:
            await asyncio.sleep(delay)
            if self._closed:
                return
            await self._ensure_connected()
        except asyncio.CancelledError:
            raise
        except ObsError as exc:
            logger.debug("obs reconnect attempt failed: %s", exc)
            self._schedule_reconnect()
        except Exception as exc:  # pragma: no cover - defensive
            logger.warning("obs reconnect error: %s", exc)

    # -- protocol -----------------------------------------------------------

    def _handle_frame(self, raw: str) -> None:
        try:
            frame = json.loads(raw)
        except (TypeError, ValueError):
            logger.warning("obs sent non-JSON frame")
            return
        op = frame.get("op")
        data = frame.get("d") or {}
        if op == OP_REQUEST_RESPONSE:
            fut = self._pending.pop(data.get("requestId", ""), None)
            if fut is None or fut.done():
                return
            status = data.get("requestStatus") or {}
            if status.get("result"):
                fut.set_result(data.get("responseData") or {})
            else:
                fut.set_exception(
                    ObsRequestError(int(status.get("code", 0) or 0), str(status.get("comment", "")))
                )
        elif op == OP_EVENT:
            for handler in list(self._event_handlers):
                asyncio.create_task(self._safe_event(handler, data))
        elif op == OP_IDENTIFIED:
            self._identified = True

    @staticmethod
    async def _safe_event(handler, event: Dict[str, Any]) -> None:
        try:
            await handler(event)
        except Exception as exc:  # pragma: no cover - handler bugs stay local
            logger.warning("obs event handler failed: %s", exc)

    async def request(self, request_type: str, request_data: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
        """Send one request and return ``responseData`` (raises on a failed status)."""
        await self._ensure_connected()
        ws = self._ws
        if ws is None:
            raise ObsUnavailable("obs socket is not open")
        self._counter += 1
        request_id = f"tikbox-{self._counter}"
        fut = asyncio.get_running_loop().create_future()
        self._pending[request_id] = fut
        try:
            await ws.send_json(
                {
                    "op": OP_REQUEST,
                    "d": {
                        "requestType": request_type,
                        "requestId": request_id,
                        "requestData": request_data or {},
                    },
                }
            )
            return await asyncio.wait_for(fut, self.request_timeout)
        except asyncio.TimeoutError as exc:
            raise ObsTimeout(f"{request_type} timed out after {self.request_timeout}s") from exc
        finally:
            self._pending.pop(request_id, None)

    # -- operations ---------------------------------------------------------

    async def get_version(self) -> Dict[str, Any]:
        return await self.request("GetVersion")

    async def get_current_program_scene(self) -> Optional[str]:
        data = await self.request("GetCurrentProgramScene")
        return data.get("currentProgramSceneName") or data.get("sceneName")

    async def get_scene_list(self) -> List[str]:
        data = await self.request("GetSceneList")
        scenes = data.get("scenes") or []
        return [s.get("sceneName") for s in scenes if isinstance(s, dict) and s.get("sceneName")]

    async def set_current_program_scene(self, scene_name: str) -> Dict[str, Any]:
        return await self.request("SetCurrentProgramScene", {"sceneName": scene_name})

    async def set_scene_item_enabled(self, scene_name: str, scene_item_id: int, enabled: bool) -> Dict[str, Any]:
        return await self.request(
            "SetSceneItemEnabled",
            {"sceneName": scene_name, "sceneItemId": scene_item_id, "sceneItemEnabled": bool(enabled)},
        )

    async def trigger_hotkey_by_name(self, hotkey_name: str) -> Dict[str, Any]:
        return await self.request("TriggerHotkeyByName", {"hotkeyName": hotkey_name})

    async def start_stream(self) -> Dict[str, Any]:
        return await self.request("StartStream")

    async def stop_stream(self) -> Dict[str, Any]:
        return await self.request("StopStream")

    async def start_record(self) -> Dict[str, Any]:
        return await self.request("StartRecord")

    async def stop_record(self) -> Dict[str, Any]:
        return await self.request("StopRecord")

    async def set_input_mute(self, input_name: str, muted: bool) -> Dict[str, Any]:
        return await self.request("SetInputMute", {"inputName": input_name, "inputMuted": bool(muted)})


_obs_client: Optional[ObsClient] = None


def get_obs_client() -> ObsClient:
    """Process-wide singleton; the connection is opened on first use."""
    global _obs_client
    if _obs_client is None:
        _obs_client = ObsClient()
    return _obs_client


async def close_obs_client() -> None:
    global _obs_client
    if _obs_client is not None:
        await _obs_client.close()
        _obs_client = None
