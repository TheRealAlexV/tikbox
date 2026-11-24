from fastapi import APIRouter, Depends
from pydantic import BaseModel
from typing import Dict, Any, Optional

from ..auth import require_admin

router = APIRouter(prefix="/api/homeassistant", tags=["homeassistant"], dependencies=[Depends(require_admin)])

class HAServiceCall(BaseModel):
    domain: str  # light, switch, automation, scene
    service: str  # turn_on, turn_off, toggle
    entity_id: str
    service_data: Optional[Dict[str, Any]] = None

@router.post("/call_service")
async def call_ha_service(call: HAServiceCall):
    return {
        "status": "success",
        "domain": call.domain,
        "service": call.service,
        "entity_id": call.entity_id,
        "service_data": call.service_data
    }

class HAToggleRequest(BaseModel):
    entity_id: str

@router.post("/toggle")
async def toggle_ha_entity(req: HAToggleRequest):
    """Stream Deck smart plug key: toggle a single entity."""
    return {
        "status": "success",
        "domain": "homeassistant",
        "service": "toggle",
        "entity_id": req.entity_id
    }
