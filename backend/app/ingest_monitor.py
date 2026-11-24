"""Read-only observation of the external Node ingest daemon.

WHY THERE IS NO START/STOP HERE
-------------------------------
The ingest daemon is a separate Node process owned by systemd
(``deploy/tikbox-ingest.service``). This FastAPI backend does not spawn, signal
or kill it. Doing so would fight systemd's restart policy, split ownership of a
process the API cannot supervise, and let an HTTP call leave the daemon in a
state no supervisor knows about. So the API only *observes* the daemon's
``/ingest`` WebSocket connection and reports it; starting/stopping is an
operator action (``systemctl --user start|stop tikbox-ingest``).

The three reported states:
  connected    -- a live /ingest socket is open right now
  reconnecting -- was connected, dropped within the grace window (systemd will
                  restart it; this is the transient state during a restart)
  disconnected -- never connected, or down long enough that a restart is not
                  merely in-flight
"""

import time
from typing import Any, Dict, Optional

#: A drop younger than this is reported as "reconnecting" rather than "disconnected".
RECONNECT_GRACE_S = 120.0


class IngestMonitor:
    def __init__(self) -> None:
        self.connected: bool = False
        self.streamer: Optional[str] = None
        self.last_connected_at: Optional[float] = None
        self.last_disconnected_at: Optional[float] = None
        self.last_event_at: Optional[float] = None

    def on_connect(self, streamer: Optional[str] = None) -> None:
        self.connected = True
        self.last_connected_at = time.time()
        if streamer:
            self.streamer = streamer

    def on_disconnect(self) -> None:
        self.connected = False
        self.last_disconnected_at = time.time()

    def on_event(self) -> None:
        # A frame can only arrive on a live socket, so treat it as a heartbeat.
        self.last_event_at = time.time()
        if not self.connected:
            self.connected = True
            self.last_connected_at = self.last_event_at

    def state(self) -> str:
        if self.connected:
            return "connected"
        if self.last_connected_at is None:
            return "disconnected"
        down_for = time.time() - (self.last_disconnected_at or self.last_connected_at)
        return "reconnecting" if down_for < RECONNECT_GRACE_S else "disconnected"

    def status(self) -> Dict[str, Any]:
        return {
            "connected": self.connected,
            "state": self.state(),
            "streamer": self.streamer,
            "last_connected_at": self.last_connected_at,
            "last_disconnected_at": self.last_disconnected_at,
            "last_event_ts": self.last_event_at,
        }


ingest_monitor = IngestMonitor()
