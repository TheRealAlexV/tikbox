"""Alert overlay controls: mute, volume and a test-fire.

The alerts overlay (frontend/overlays/alerts.html) owns no server state of its
own, so the authoritative mute/volume live here and are pushed to the widget on
every change. A "test fire" broadcasts the same frame a real TikTok event would,
so the operator tests the real alert path, not a separate fake one.
"""

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field
from typing import Any, Dict
import logging
import os

from ..auth import require_admin
from ..config import DB_PATH
from ..db import get_connection
from ..event_bus import event_bus

router = APIRouter(prefix="/api/alerts", tags=["alerts"])
logger = logging.getLogger("tikbox.alerts")

#: The alert kinds the overlay knows how to render.
ALERT_TYPES = ("gift", "follow", "subscribe", "share")

_DEFAULTS: Dict[str, Any] = {"muted": False, "volume": 100}

#: overlay_settings keys, matching the tts_default_voice / tts_blacklist_enabled
#: pattern: one row per value, reloaded on startup.
_MUTED_KEY = "alerts_muted"
_VOLUME_KEY = "alerts_volume"


def load_alerts_state() -> Dict[str, Any]:
    """Read the persisted mute/volume so a restart cannot silently unmute.

    Defaults are used when the table or row is missing (first run), which is the
    same fail-open-on-nothing behaviour the in-memory version had.
    """
    state = dict(_DEFAULTS)
    for key in (_MUTED_KEY, _VOLUME_KEY):
        try:
            if not os.path.exists(DB_PATH):
                break
            with get_connection() as conn:
                row = conn.execute(
                    "SELECT value FROM overlay_settings WHERE key = ?", (key,)
                ).fetchone()
            if row is None:
                continue
            if key == _MUTED_KEY:
                state["muted"] = str(row["value"]).strip().lower() not in (
                    "0", "false", "off", "no", ""
                )
            else:
                try:
                    state["volume"] = max(0, min(100, int(str(row["value"]))))
                except (TypeError, ValueError):
                    pass
        except Exception as e:
            logger.warning(f"Could not load {key}: {e}")
    return state


def _persist(key: str, value: Any) -> None:
    """Write one value; a DB failure must not reject the live control."""
    try:
        with get_connection() as conn:
            conn.execute(
                "INSERT OR REPLACE INTO overlay_settings (key, value) VALUES (?, ?)",
                (key, str(value)),
            )
            conn.commit()
    except Exception as e:
        logger.warning(f"Could not persist {key}: {e}")


_alerts_state: Dict[str, Any] = load_alerts_state()


class MuteRequest(BaseModel):
    muted: bool = True


class VolumeRequest(BaseModel):
    volume: int = Field(ge=0, le=100)


class TestAlertRequest(BaseModel):
    alert_type: str = "gift"


@router.get("/state")
async def get_alert_state():
    return {"muted": _alerts_state["muted"], "volume": _alerts_state["volume"]}


@router.post("/mute", dependencies=[Depends(require_admin)])
async def set_alerts_mute(req: MuteRequest):
    _alerts_state["muted"] = req.muted
    _persist(_MUTED_KEY, "true" if req.muted else "false")
    await event_bus.broadcast(
        {"type": "alerts_mute", "event_type": "alerts_mute", "muted": req.muted}
    )
    return {"status": "success", "muted": req.muted, "broadcast": "alerts_mute"}


@router.post("/volume", dependencies=[Depends(require_admin)])
async def set_alerts_volume(req: VolumeRequest):
    _alerts_state["volume"] = req.volume
    _persist(_VOLUME_KEY, req.volume)
    await event_bus.broadcast(
        {"type": "alerts_volume", "event_type": "alerts_volume", "volume": req.volume}
    )
    return {"status": "success", "volume": req.volume, "broadcast": "alerts_volume"}


@router.post("/test", dependencies=[Depends(require_admin)])
async def test_fire_alert(req: TestAlertRequest):
    alert_type = (req.alert_type or "").lower()
    if alert_type not in ALERT_TYPES:
        raise HTTPException(
            status_code=400,
            detail={"error": f"unknown alert type {req.alert_type!r}", "valid_types": list(ALERT_TYPES)},
        )

    data = {"gift_name": "Test Gift", "repeat_count": 1, "diamond_count": 50} if alert_type == "gift" else {}
    await event_bus.broadcast({
        "type": alert_type,
        "event_type": alert_type,
        "username": "TikBox Test",
        "display_name": "TikBox Test",
        "data": data,
        "test": True,
    })
    return {"status": "success", "fired": alert_type, "broadcast": alert_type}
