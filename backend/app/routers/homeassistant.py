import aiohttp
from fastapi import APIRouter, Depends, HTTPException
from fastapi.responses import JSONResponse
from pydantic import BaseModel
from typing import Dict, Any, Optional

from .. import config
from ..auth import require_admin
from ..actions_engine import validate_ha_target, validate_entity_ids

router = APIRouter(prefix="/api/homeassistant", tags=["homeassistant"], dependencies=[Depends(require_admin)])

# A hung Home Assistant must not hang the Stream Deck key forever.
HA_TIMEOUT_S = 5.0


class HAServiceCall(BaseModel):
    domain: str  # light, switch, automation, scene
    service: str  # turn_on, turn_off, toggle
    entity_id: Optional[str] = None
    service_data: Optional[Dict[str, Any]] = None


class HAToggleRequest(BaseModel):
    entity_id: str


async def _post_service(domain: str, service: str, service_data: Dict[str, Any]) -> JSONResponse:
    """Forward one service call to Home Assistant and report what it said.

    Refuses with 503 when no token is configured: an unconfigured install must be
    distinguishable from a call that worked, so it never fakes a 200.
    """
    if not config.HA_TOKEN:
        raise HTTPException(status_code=503, detail="Home Assistant is not configured")

    try:
        domain, service = validate_ha_target(domain, service)
        validate_entity_ids(service_data)
    except ValueError as exc:
        # Caller bug or a probe: 400, never forwarded.
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    url = f"{config.HA_URL.rstrip('/')}/api/services/{domain}/{service}"
    headers = {
        "Authorization": f"Bearer {config.HA_TOKEN}",
        "Content-Type": "application/json",
    }
    try:
        async with aiohttp.ClientSession() as session:
            async with session.post(
                url,
                json=service_data,
                headers=headers,
                timeout=aiohttp.ClientTimeout(total=HA_TIMEOUT_S),
            ) as resp:
                status = resp.status
                try:
                    payload = await resp.json()
                except Exception:
                    payload = {"text": (await resp.text())[:500]}
    except aiohttp.ClientError as exc:
        raise HTTPException(status_code=502, detail=f"Home Assistant request failed: {exc}") from exc
    except Exception as exc:  # includes asyncio.TimeoutError
        raise HTTPException(status_code=504, detail=f"Home Assistant did not answer: {exc}") from exc

    # HA's own status is the answer. A 200 with a fake success would hide a
    # rejected service call behind a green key.
    return JSONResponse(
        status_code=status,
        content={
            "status": "success" if 200 <= status < 300 else "error",
            "http_status": status,
            "response": payload,
        },
    )


@router.post("/call_service")
async def call_ha_service(call: HAServiceCall):
    service_data: Dict[str, Any] = dict(call.service_data or {})
    if call.entity_id:
        service_data["entity_id"] = call.entity_id
    return await _post_service(call.domain, call.service, service_data)


@router.post("/toggle")
async def toggle_ha_entity(req: HAToggleRequest):
    """Stream Deck smart plug key: toggle a single entity."""
    domain = req.entity_id.split(".", 1)[0] if "." in req.entity_id else ""
    return await _post_service(domain, "toggle", {"entity_id": req.entity_id})
