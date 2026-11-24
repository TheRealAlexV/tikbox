"""Clients for the TRAV_LiveBox apps (JockeyBox, ShockBox, ShutterBox).

Each client keeps the wire shape of the remote app (read from its source, not
guessed) and turns every failure into a typed exception so an absent app can
never take TikBox down with an unhandled traceback.
"""

from .jockeybox_client import (
    DECKS,
    JockeyBoxClient,
    JockeyBoxError,
    JockeyBoxRequestError,
    JockeyBoxUnavailable,
    cue_path,
    transport_path,
)
from .shockbox_client import ShockBoxClient, ShockBoxError, ShockBoxRequestError, ShockBoxUnavailable
from .shutterbox_client import (
    ShutterBoxClient,
    ShutterBoxError,
    ShutterBoxOffline,
    ShutterBoxProtocolError,
    ShutterBoxTimeout,
    ShutterBoxUnauthorized,
)

__all__ = [
    "DECKS",
    "JockeyBoxClient",
    "JockeyBoxError",
    "JockeyBoxRequestError",
    "JockeyBoxUnavailable",
    "cue_path",
    "transport_path",
    "ShockBoxClient",
    "ShockBoxError",
    "ShockBoxRequestError",
    "ShockBoxUnavailable",
    "ShutterBoxClient",
    "ShutterBoxError",
    "ShutterBoxOffline",
    "ShutterBoxProtocolError",
    "ShutterBoxTimeout",
    "ShutterBoxUnauthorized",
]
