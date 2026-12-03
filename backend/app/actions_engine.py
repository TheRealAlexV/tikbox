import ipaddress
import logging
import re
import socket
import uuid
import time
import aiohttp
import asyncio
from typing import Dict, Any, List, Optional, Tuple
from urllib.parse import urlparse
from pydantic import BaseModel, Field

from . import config
from .event_bus import event_bus
from .obs_client import ObsError, get_obs_client
from .livebox.jockeybox_client import JockeyBoxClient, JockeyBoxError
from .gamification import (
    points_manager,
    get_auction_engine,
    get_goal_manager,
    get_throne_engine,
    get_wheel_of_actions,
)
from .db import get_connection
from .models import SongRequest

logger = logging.getLogger("tikbox.actions_engine")


def _known_diamond_count(payload: Dict[str, Any]) -> int:
    """The gift's real diamond count, or 0 when the frame carries none.

    ``diamond_count`` is the v3 field; ``diamonds`` is the older alias. Null,
    malformed and negative values are 0 -- never a fabricated price.
    """
    raw = payload.get("diamond_count")
    if raw is None:
        raw = payload.get("diamonds")
    try:
        return max(0, int(raw or 0))
    except (TypeError, ValueError):
        return 0


def _known_repeat_count(payload: Dict[str, Any]) -> int:
    """How many units this gift frame represents.

    1 when the frame carries no count (one gift, as every non-streak frame is),
    the count itself when it is a positive integer, and 0 when it is explicitly
    zero or negative. The old ``int(... or 1)`` turned that explicit 0 into a
    credited unit; a zero-unit gift now credits nothing.
    """
    raw = payload.get("repeat_count")
    if raw is None:
        return 1
    try:
        return max(0, int(raw))
    except (TypeError, ValueError):
        return 1

# -------------------------------------------------------------
# Outbound request guards
# -------------------------------------------------------------

# Deliberately small: the services TikBox's triggers actually use. A trigger
# naming anything else is a caller bug or a probe, and both get a 4xx.
HA_ALLOWED_SERVICES: Dict[str, Optional[set]] = {
    "light": {"turn_on", "turn_off", "toggle"},
    "switch": {"turn_on", "turn_off", "toggle"},
    "scene": {"turn_on"},
    "script": {"turn_on", "turn_off", "toggle"},
    "media_player": {
        "media_play",
        "media_pause",
        "media_stop",
        "volume_set",
        "volume_mute",
        "play_media",
    },
    # Notifier services are per-device (notify.mobile_app_<name>), so the
    # service name is validated as an identifier rather than against a list.
    "notify": None,
}

_HA_SERVICE_RE = re.compile(r"^[a-z0-9_]{1,64}$")
_HA_ENTITY_RE = re.compile(r"^[a-z0-9_]+\.[a-z0-9_]+$")

# SSRF ranges: loopback, RFC1918, link-local (cloud metadata), IPv6 loopback,
# unique-local, IPv6 link-local, carrier-grade NAT, and "this network".
BLOCKED_NETWORKS = tuple(
    ipaddress.ip_network(item)
    for item in (
        "127.0.0.0/8",
        "10.0.0.0/8",
        "172.16.0.0/12",
        "192.168.0.0/16",
        "169.254.0.0/16",
        "0.0.0.0/8",
        "100.64.0.0/10",
        "::1/128",
        "fc00::/7",
        "fe80::/10",
    )
)


def validate_ha_target(domain: str, service: str) -> Tuple[str, str]:
    """Return the normalised (domain, service) or raise ValueError."""
    domain = (domain or "").strip().lower()
    service = (service or "").strip().lower()
    if domain not in HA_ALLOWED_SERVICES:
        raise ValueError(f"home assistant domain not allowed: {domain!r}")
    if not _HA_SERVICE_RE.match(service):
        raise ValueError(f"home assistant service is not an identifier: {service!r}")
    allowed = HA_ALLOWED_SERVICES[domain]
    if allowed is not None and service not in allowed:
        raise ValueError(f"home assistant service not allowed for {domain}: {service!r}")
    return domain, service


def validate_entity_ids(service_data: Dict[str, Any]) -> None:
    entity = service_data.get("entity_id")
    if entity is None:
        return
    values = entity if isinstance(entity, (list, tuple)) else [entity]
    for value in values:
        if not isinstance(value, str) or not _HA_ENTITY_RE.match(value):
            raise ValueError(f"invalid home assistant entity_id: {value!r}")


def validate_webhook_url(
    url: str, allow_hosts: Optional[List[str]] = None
) -> Tuple[str, List[str]]:
    """Validate a webhook URL and pin it to the addresses it resolved to.

    Returns ``(host, pinned_ips)``. An operator-allowlisted host is returned
    with no pin (it is trusted to be reachable on an otherwise-blocked
    address). Raises ValueError for anything else.
    """
    if not url:
        raise ValueError("missing webhook url")
    try:
        parsed = urlparse(url)
    except ValueError as exc:
        raise ValueError(f"malformed webhook url: {exc}") from exc
    if parsed.scheme != "https":
        raise ValueError("webhook url must use https")
    host = (parsed.hostname or "").lower()
    if not host:
        raise ValueError("webhook url has no host")
    if parsed.username or parsed.password:
        raise ValueError("webhook url must not carry credentials")

    if host in {h.lower() for h in (allow_hosts or [])}:
        return host, []

    try:
        infos = socket.getaddrinfo(host, parsed.port or 443, type=socket.SOCK_STREAM)
    except socket.gaierror as exc:
        raise ValueError(f"webhook host does not resolve: {host}") from exc
    ips = sorted({info[4][0].split("%")[0] for info in infos})
    if not ips:
        raise ValueError(f"webhook host does not resolve: {host}")
    for text in ips:
        ip = ipaddress.ip_address(text)
        # An IPv4-mapped IPv6 address (::ffff:127.0.0.1) is not inside ::1/128 or
        # fc00::/7, so unwrap it and range-check the IPv4 address it really is.
        # Only IPv6Address has ipv4_mapped.
        if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped is not None:
            ip = ip.ipv4_mapped
        if any(ip in network for network in BLOCKED_NETWORKS):
            raise ValueError(f"webhook host {host} resolves to blocked address {text}")
    return host, ips


class _PinnedResolver(aiohttp.abc.AbstractResolver):
    """Resolve one hostname to the already-validated addresses.

    Pinning closes the DNS-rebinding window: validation and connection cannot
    see different answers, because the connector never asks the resolver again.
    """

    def __init__(self, host: str, ips: List[str]):
        self._host = host
        self._ips = ips

    async def resolve(self, host: str, port: int = 0, family: int = socket.AF_INET):
        if host != self._host:
            raise OSError(f"resolver pinned to {self._host}, asked for {host}")
        out = []
        for ip in self._ips:
            is_v6 = ":" in ip
            out.append(
                {
                    "hostname": host,
                    "host": ip,
                    "port": port,
                    "family": socket.AF_INET6 if is_v6 else socket.AF_INET,
                    "proto": 0,
                    "flags": socket.AI_NUMERICHOST,
                }
            )
        return out

    async def close(self) -> None:
        return None

# -------------------------------------------------------------
# Action Triggers & Automation Dispatcher
# -------------------------------------------------------------

class ActionTrigger(BaseModel):
    id: str
    event_type: str  # gift, chat, like, follow, share, subscribe
    min_diamonds: int = 0
    condition: Optional[str] = None
    action_type: str  # obs_scene, homeassistant, webhook, sound_fx, wheel_spin, tts, goal_progress, extend_timer
    parameters: Dict[str, Any] = Field(default_factory=dict)
    enabled: bool = True


class ActionsEngine:
    """
    Orchestrates action triggers across:
      - OBS WebSocket scene switching
      - Home Assistant smart lights and plugs
      - Webhooks
      - Gamification events (auction, throne, wheel, goals, timers)
      - Song Requests (JockeyBox & Spotify)
    """
    def __init__(self, ha_url: Optional[str] = None, ha_token: Optional[str] = None, db_path: Optional[str] = None):
        self.ha_url = (ha_url or config.HA_URL).rstrip("/")
        self.ha_token = config.HA_TOKEN if ha_token is None else ha_token
        self.db_path = db_path
        self.song_queue = SongQueueManager(db_path=db_path)
        self.triggers: List[ActionTrigger] = []
        # Gifts that arrived without a usable diamond count, this session, and
        # one warning per gift id (see _note_unpriced_gift).
        self.unpriced_gifts = 0
        self._unpriced_warned: set = set()
        self._init_default_triggers()

    def _init_default_triggers(self):
        self.triggers = [
            ActionTrigger(
                id="default_obs_gift",
                event_type="gift",
                min_diamonds=100,
                action_type="obs_scene",
                parameters={"scene_name": "Gift_Highlight"}
            ),
            ActionTrigger(
                id="default_ha_light_gift",
                event_type="gift",
                min_diamonds=10,
                action_type="homeassistant",
                parameters={"domain": "light", "service": "turn_on", "entity_id": "light.stream_room", "service_data": {"flash": "short", "rgb_color": [255, 0, 128]}}
            )
        ]

    async def _run_landed_slice(
        self, spin_res: Dict[str, Any], parameters: Dict[str, Any]
    ) -> Optional[Dict[str, Any]]:
        """Dispatch the slice the wheel stopped on, exactly once.

        The slice payload supplies its own keys (``points``, ``scene``); the
        spin parameters supply the viewer and stream that must survive the
        merge. A slice with no action type is an animation only.
        """
        selected = spin_res.get("selected_slice") or {}
        action_type = selected.get("action_type")
        if not action_type:
            return None
        payload = dict(selected.get("action_payload") or {})
        return await self.execute_action(action_type, {**parameters, **payload})

    async def execute_action(self, action_type: str, parameters: Dict[str, Any]) -> Dict[str, Any]:
        """
        Executes a single action dispatch.
        """
        logger.info(f"Executing action {action_type} with params {parameters}")

        if action_type == "obs_scene":
            scene_name = parameters.get("scene_name") or parameters.get("scene")
            if not scene_name:
                return {"status": "error", "action": "obs_scene", "message": "missing scene_name"}
            try:
                client = get_obs_client()
                result = await client.set_current_program_scene(scene_name)
            except ObsError as exc:
                logger.warning("OBS scene switch to %r failed: %s", scene_name, exc)
                return {
                    "status": "failed",
                    "action": "obs_scene",
                    "scene": scene_name,
                    "error": str(exc),
                }
            await event_bus.broadcast({
                "type": "obs_scene_switch",
                "scene": scene_name,
                "status": "switched",
            })
            return {
                "status": "success",
                "action": "obs_scene",
                "scene": scene_name,
                "result": result,
            }

        elif action_type == "homeassistant":
            domain = parameters.get("domain", "light")
            service = parameters.get("service", "turn_on")
            entity_id = parameters.get("entity_id")
            service_data = parameters.get("service_data", {})
            if entity_id:
                service_data["entity_id"] = entity_id

            return await self._call_homeassistant(domain, service, service_data)

        elif action_type == "webhook":
            url = parameters.get("url")
            payload = parameters.get("payload", {})
            method = parameters.get("method", "POST").upper()
            return await self._call_webhook(url, method, payload)

        elif action_type == "wheel_spin":
            stream_id = str(parameters.get("stream_id") or parameters.get("stream") or "default")
            spin_res = get_wheel_of_actions(stream_id).spin()
            await event_bus.broadcast({
                "type": "wheel_spin",
                "stream_id": stream_id,
                "result": spin_res
            })
            # The landed slice is the prize, not just an animation: run it once
            # per spin so a points slice actually pays. The spin's parameters
            # (stream, viewer, source) are carried in; the slice's payload wins
            # for its own keys such as ``points``.
            slice_result = await self._run_landed_slice(spin_res, parameters)
            return {
                "status": "success",
                "action": "wheel_spin",
                "result": spin_res,
                "slice_action": slice_result,
            }

        elif action_type == "extend_timer":
            stream_id = str(parameters.get("stream_id") or parameters.get("stream") or "default")
            seconds = float(parameters.get("seconds", 60.0))
            time_left = get_goal_manager(stream_id).extend_timer(seconds)
            await event_bus.broadcast({
                "type": "timer_extended",
                "stream_id": stream_id,
                "added_seconds": seconds,
                "time_remaining_s": time_left
            })
            return {"status": "success", "action": "extend_timer", "time_remaining_s": time_left}

        elif action_type == "goal_progress":
            stream_id = str(parameters.get("stream_id") or parameters.get("stream") or "default")
            goal_key = parameters.get("goal_key", "gift_goal")
            increment = int(parameters.get("increment", 1))
            res = get_goal_manager(stream_id).update_goal(goal_key, increment)
            await event_bus.broadcast({
                "type": "goal_updated",
                "stream_id": stream_id,
                "goal": res
            })
            return {"status": "success", "action": "goal_progress", "result": res}

        elif action_type == "points_bonus":
            # The wheel's "Bonus 500 Points" slice. It must pay through the
            # normal points path so the per-stream balance, the source
            # ('real'/'sim') and the ledger all agree; nothing here writes
            # user_points directly.
            stream_id = str(parameters.get("stream_id") or parameters.get("stream") or "default")
            user_id = parameters.get("user_id")
            points = int(parameters.get("points") or 0)
            if not user_id or points <= 0:
                return {
                    "status": "ignored",
                    "action": "points_bonus",
                    "reason": "needs user_id and a positive points value",
                }
            source = str(
                parameters.get("source")
                or ("sim" if parameters.get("is_simulated") else "real")
            )
            username = str(parameters.get("username") or user_id)
            updated = points_manager.record_activity(
                user_id,
                username,
                parameters.get("display_name") or username,
                activity_type="bonus",
                points=points,
                stream_id=stream_id,
                source=source,
            )
            return {
                "status": "success",
                "action": "points_bonus",
                "points": points,
                "balance": updated.points,
            }

        elif action_type == "sound_fx":
            # No overlay registers a sound frame and the client's cue map has no
            # entry for these names, so broadcasting one played nothing. The
            # wheel's sound_fx slices are recorded, not played, until a real
            # audio client exists.
            sound = parameters.get("sound", "horn")
            return {"status": "dispatched", "action": "sound_fx", "sound": sound}

        return {"status": "ignored", "reason": f"Unknown action type: {action_type}"}

    async def _call_homeassistant(self, domain: str, service: str, service_data: Dict[str, Any]) -> Dict[str, Any]:
        # Both path segments come from trigger parameters, so both are checked
        # against the fixed enum before they can reach the URL or the token.
        try:
            domain, service = validate_ha_target(domain, service)
            validate_entity_ids(service_data)
        except ValueError as exc:
            logger.warning("Home Assistant trigger rejected: %s", exc)
            return {"status": "rejected", "error": str(exc)}
        url = f"{self.ha_url.rstrip('/')}/api/services/{domain}/{service}"
        headers = {
            "Authorization": f"Bearer {self.ha_token}",
            "Content-Type": "application/json"
        }
        try:
            async with aiohttp.ClientSession() as session:
                async with session.post(url, json=service_data, headers=headers, timeout=aiohttp.ClientTimeout(total=3.0)) as resp:
                    resp_data = await resp.json() if resp.status == 200 else {}
                    return {"status": "success" if resp.status in (200, 201) else "failed", "http_status": resp.status, "response": resp_data}
        except Exception as e:
            logger.warning(f"Home Assistant trigger connection skipped/failed: {e}")
            return {"status": "failed", "error": str(e)}

    async def _call_webhook(self, url: Optional[str], method: str, payload: Dict[str, Any]) -> Dict[str, Any]:
        if not url:
            return {"status": "error", "message": "Missing webhook URL"}
        method = (method or "POST").upper()
        if method not in ("POST", "PUT", "PATCH"):
            return {"status": "rejected", "error": f"webhook method not allowed: {method}"}
        # Resolve once, reject private/link-local targets, then connect to the
        # address that was validated (no second DNS answer to rebind).
        try:
            host, pinned = await asyncio.to_thread(
                validate_webhook_url, url, config.WEBHOOK_ALLOW_HOSTS
            )
        except ValueError as exc:
            logger.warning("Webhook rejected: %s", exc)
            return {"status": "rejected", "error": str(exc)}
        connector = aiohttp.TCPConnector(resolver=_PinnedResolver(host, pinned)) if pinned else None
        try:
            async with aiohttp.ClientSession(connector=connector) as session:
                async with session.request(
                    method,
                    url,
                    json=payload,
                    timeout=aiohttp.ClientTimeout(total=5.0),
                    allow_redirects=False,
                ) as resp:
                    return {
                        "status": "success" if resp.status < 400 else "failed",
                        "http_status": resp.status,
                    }
        except Exception as e:
            logger.warning(f"Webhook dispatch error: {e}")
            return {"status": "failed", "error": str(e)}

    def _note_unpriced_gift(self, gift_id: Any, stream_id: str, gift_name: Any = None) -> None:
        """Count one unpriced gift; warn about each gift id once per session.

        One line per frame would flood a busy stream's log with the same gift,
        so the warning is deduped by gift id and carries a running count of
        every unpriced frame -- which is also readable as ``unpriced_gifts``.
        """
        self.unpriced_gifts += 1
        key = str(gift_id) if gift_id is not None else "unknown"
        if key in self._unpriced_warned:
            return
        self._unpriced_warned.add(key)
        logger.warning(
            "gift could not be priced: gift_id=%s name=%r stream=%s has no "
            "diamond count; no points credited (unpriced gifts this session: %d)",
            key, gift_name, stream_id, self.unpriced_gifts,
        )

    async def process_tiktok_event(self, event_type: str, payload: Dict[str, Any]) -> List[Dict[str, Any]]:
        """
        Processes TikTok events (chat, gift, like, follow, share) through:
          1. Points & Gamification XP accrual
          2. Chat commands (song request, auction, throne)
          3. Configured triggers (OBS, HA, Webhooks)
        """
        results = []
        user_id = str(payload.get("user_id") or payload.get("uniqueId") or "unknown")
        username = str(payload.get("username") or payload.get("uniqueId") or "viewer")
        display_name = payload.get("display_name") or payload.get("nickname") or username
        # Every credit and every control command below lands on the stream the
        # event came from; an event with no stream is the 'default' stream.
        stream_id = str(payload.get("stream_id") or "default")

        # 1. Points Accrual & Chat Commands
        source = "sim" if payload.get("is_simulated") else "real"
        if event_type == "chat":
            comment = payload.get("comment", "").strip()
            # Accrue chat points
            points_manager.record_activity(user_id, username, display_name, activity_type="chat", stream_id=stream_id, source=source)

            # Check Chat Commands
            if comment.startswith("!"):
                cmd_res = await self._handle_chat_command(
                    user_id, username, comment, stream_id=stream_id, source=source
                )
                if cmd_res:
                    results.append(cmd_res)

        elif event_type == "gift":
            # The gift is priced on the diamond count the daemon actually sent.
            # The old ``... or 1`` invented a one-diamond price for a gift the
            # daemon could not price (no gift struct -> null, no count -> 0),
            # which paid the viewer points for a gift worth nothing on paper and
            # made the payment impossible to audit. An unpriced gift now credits
            # nothing, while the event itself still flows unchanged to overlays,
            # alerts and TTS -- only the credit is skipped, never the gift.
            diamonds = _known_diamond_count(payload)
            repeat_count = _known_repeat_count(payload)
            total_diamonds = diamonds * repeat_count

            if repeat_count == 0:
                # The frame said zero units. Crediting anything here would be
                # a gift nobody sent; the event still flows to overlays, alerts
                # and TTS below, only the credit is skipped.
                logger.warning(
                    "gift %s on stream %s carries repeat_count=0; nothing credited",
                    payload.get("gift_id"), stream_id,
                )
            elif total_diamonds > 0:
                points_manager.record_activity(user_id, username, display_name, activity_type="gift", diamonds=total_diamonds, stream_id=stream_id, source=source)
            else:
                self._note_unpriced_gift(payload.get("gift_id"), stream_id, gift_name=payload.get("gift_name"))

            # Update goals
            stream_goals = get_goal_manager(stream_id)
            stream_goals.update_goal("gift_goal", total_diamonds)
            stream_goals.update_goal("gift_box", total_diamonds)

            # Extend timer if configured
            if total_diamonds >= 10:
                stream_goals.extend_timer(float(total_diamonds * 2.0))

        elif event_type == "like":
            like_count = int(payload.get("like_count", 1) or 1)
            get_goal_manager(stream_id).update_goal("like_goal", like_count)

        # 2. Check Triggers
        for trigger in self.triggers:
            if not trigger.enabled or trigger.event_type != event_type:
                continue

            if event_type == "gift":
                # Price the trigger on the same total the credit above used:
                # repeat_count is the streak's running total, so 5 x 10 is 50
                # paid diamonds. _known_diamond_count also makes an unparseable
                # count impossible to raise, rather than raising and silently
                # skipping every trigger for the event.
                if total_diamonds < trigger.min_diamonds:
                    continue

            # The action runs on the stream the event came from. The stored
            # trigger never carries a live stream, and goal/timer/wheel actions
            # read it out of parameters, so merge it here instead of letting
            # every one of them fall back to the 'default' stream.
            res = await self.execute_action(
                trigger.action_type, {**trigger.parameters, "stream_id": stream_id}
            )
            results.append(res)

        return results

    async def _handle_chat_command(self, user_id: str, username: str, comment: str,
                                   stream_id: str = "default",
                                   source: str = "real") -> Optional[Dict[str, Any]]:
        parts = comment.split(maxsplit=1)
        cmd = parts[0].lower()
        args = parts[1] if len(parts) > 1 else ""

        # !sr or !songrequest
        if cmd in ("!sr", "!songrequest", "!song"):
            if not args:
                return {"command": cmd, "status": "error", "message": "Usage: !sr <song name or url>"}
            return await self.song_queue.add_request(user_id=user_id, username=username, query=args)

        # !bid <amount>
        elif cmd == "!bid":
            try:
                amt = int(args.strip())
                res = get_auction_engine(stream_id).place_bid(user_id, username, amt)
                return {"command": cmd, "result": res}
            except ValueError:
                return {"command": cmd, "status": "error", "message": "Usage: !bid <amount>"}

        # !spin (Wheel spin redemption)
        elif cmd == "!spin":
            ok, bal, msg = points_manager.redeem_reward(user_id, cost=100, reward_id="wheel_spin", stream_id=stream_id)
            if not ok:
                return {"command": cmd, "status": "failed", "message": msg}
            spin_res = get_wheel_of_actions(stream_id).spin()
            # Pay the landed slice on the viewer's stream. A simulated chat
            # keeps the sim source, so a test spin cannot be recorded as a
            # real viewer's win.
            slice_res = await self._run_landed_slice(
                spin_res,
                {
                    "stream_id": stream_id,
                    "user_id": user_id,
                    "username": username,
                    "source": source,
                },
            )
            return {
                "command": cmd,
                "status": "success",
                "spin": spin_res,
                "slice_action": slice_res,
                "remaining_points": bal,
            }

        # !throne
        elif cmd == "!throne":
            status = get_throne_engine(stream_id).get_status()
            return {"command": cmd, "status": "info", "throne": status}

        return None


# -------------------------------------------------------------
# Song Request & JockeyBox Manager
# -------------------------------------------------------------

class SongQueueManager:
    """
    Manages song requests with JockeyBox (http://127.0.0.1:17890) & Spotify.
    """
    def __init__(self, jockeybox_url: Optional[str] = None, db_path: Optional[str] = None):
        self.jockeybox_url = (jockeybox_url or config.JOCKEYBOX_URL).rstrip('/')
        self.db_path = db_path

    async def add_request(self, user_id: str, username: str, query: str) -> Dict[str, Any]:
        song_id = str(uuid.uuid4())
        title = f"Song: {query}"
        url = f"https://open.spotify.com/search/{query}"

        # Dispatch to the real JockeyBox API: POST /sounds/add takes {path} or
        # {url} (LocalApiServer.cs:264). There is no /api/queue route.
        jockey_dispatched = False
        client = JockeyBoxClient(base_url=self.jockeybox_url)
        try:
            result = await client.add_sound(url=url)
            jockey_dispatched = bool(isinstance(result, dict) and result.get("ok"))
        except JockeyBoxError as exc:
            logger.info("JockeyBox could not accept song request: %s", exc)
        finally:
            await client.close()

        with get_connection(self.db_path) if self.db_path else get_connection() as conn:
            cursor = conn.cursor()
            cursor.execute("""
                INSERT INTO song_requests (id, user_id, username, query, title, url, status, created_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            """, (song_id, user_id, username, query, title, url, "pending", time.time()))
            conn.commit()

        # Broadcast via event bus
        await event_bus.broadcast({
            "type": "song_request_added",
            "song": {
                "id": song_id,
                "user_id": user_id,
                "username": username,
                "query": query,
                "title": title
            }
        })

        return {
            "status": "queued",
            "id": song_id,
            "title": title,
            "jockeybox_synced": jockey_dispatched
        }

    def get_queue(self, status: str = "pending", limit: int = 20) -> List[SongRequest]:
        with get_connection(self.db_path) if self.db_path else get_connection() as conn:
            cursor = conn.cursor()
            cursor.execute("""
                SELECT id, user_id, username, query, title, url, status, created_at, played_at
                FROM song_requests
                WHERE status = ?
                ORDER BY created_at ASC
                LIMIT ?
            """, (status, limit))
            rows = cursor.fetchall()
            return [
                SongRequest(
                    id=r["id"],
                    user_id=r["user_id"],
                    username=r["username"],
                    query=r["query"],
                    title=r["title"],
                    url=r["url"],
                    status=r["status"],
                    created_at=r["created_at"],
                    played_at=r["played_at"]
                ) for r in rows
            ]


# Singleton instances
actions_engine = ActionsEngine()
song_queue_manager = SongQueueManager()
