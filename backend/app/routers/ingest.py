"""Ingest daemon status — read only, by design.

There is deliberately no start/stop route here. The ingest daemon is a separate
Node process owned by systemd (``deploy/tikbox-ingest.service``); this backend
must not spawn or kill it without a supervisor (see ``app/ingest_monitor.py``,
which explains the reasoning). This endpoint exists so the operator key can
*show* the live state instead of pretending to control a process it cannot.
"""

from fastapi import APIRouter, Depends

from ..auth import require_admin
from ..ingest_monitor import ingest_monitor

router = APIRouter(prefix="/api/ingest", tags=["ingest"])


# Admin-gated: this exposes the streamer handle and connection timing, which is
# operator state, not public status. Read-only is not a reason to leave it open;
# the plugin sends its bearer token, so the connect key keeps working.
@router.get("/status", dependencies=[Depends(require_admin)])
async def ingest_status():
    return ingest_monitor.status()
