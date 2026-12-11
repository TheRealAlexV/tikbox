from typing import Optional, Any, List, Dict
from pydantic import BaseModel, Field, field_validator
import time
import uuid

# Base Event Payload Model
class TikTokEvent(BaseModel):
    id: str = Field(default_factory=lambda: str(uuid.uuid4()))
    event_type: str  # gift, chat, like, follow, share, subscribe, join
    timestamp: float = Field(default_factory=time.time)
    # A TikTok id can arrive from the wire as a JSON number. The library types
    # it as a string today, but a numeric frame used to be rejected wholesale,
    # taking the event, its points write and its overlay counters with it.
    # Accept both and normalise once, below, so every reader sees one string.
    user_id: Optional[str | int] = None
    username: str
    display_name: Optional[str] = None
    profile_picture_url: Optional[str] = None
    # Who a gift was addressed to, from the v3 `toUser` struct. Null when the
    # frame carried no recipient (or for every non-gift event). Deliberately
    # never backfilled from `user_id`: a gift to a boxed guest and a gift to the
    # anchor look identical otherwise, which is the whole point of the column.
    to_user_id: Optional[str | int] = None
    to_username: Optional[str] = None
    to_display_name: Optional[str] = None
    data: Dict[str, Any] = Field(default_factory=dict)
    is_simulated: bool = False
    # Defaults to 'default' so an event from an old daemon with no stream
    # concept still lands on the one stream every existing client expects.
    stream_id: str | int = "default"

    @field_validator("user_id", "stream_id", "to_user_id", mode="after")
    @classmethod
    def _normalise_ids(cls, value):
        # bool is an int subclass; never turn True into "True".
        if isinstance(value, int) and not isinstance(value, bool):
            return str(value)
        return value

# Gift Event Data Details
class GiftEventData(BaseModel):
    gift_id: int
    gift_name: str
    # The v3 daemon sends the real count, and null when the frame carried no
    # gift struct. Required-and-int used to reject that honest frame.
    diamond_count: Optional[int] = None
    repeat_count: int = 1
    combo_count: int = 1
    repeat_end: bool = True
    gift_type: int = 1  # 1: normal, 2: streak
    icon_url: Optional[str] = None

# Chat Event Data Details
class ChatEventData(BaseModel):
    comment: str
    is_command: bool = False
    command: Optional[str] = None
    command_args: Optional[str] = None

# Like Event Data Details
class LikeEventData(BaseModel):
    like_count: int = 1
    total_likes: int = 0

# Points Model
class UserPoints(BaseModel):
    user_id: str
    username: str
    display_name: Optional[str] = None
    points: int = 0
    total_diamonds_gifted: int = 0
    last_seen: float = Field(default_factory=time.time)

# Gamification Model
class GamificationProfile(BaseModel):
    user_id: str
    streak_count: int = 0
    highest_combo: int = 0
    badges: List[str] = Field(default_factory=list)
    level: int = 1
    xp: int = 0

# Song Request Model
class SongRequest(BaseModel):
    id: str = Field(default_factory=lambda: str(uuid.uuid4()))
    user_id: str
    username: str
    query: str
    title: Optional[str] = None
    url: Optional[str] = None
    status: str = "pending"  # pending, playing, played, rejected
    created_at: float = Field(default_factory=time.time)
    played_at: Optional[float] = None

# Blacklist Item Model
class BlacklistItem(BaseModel):
    id: str = Field(default_factory=lambda: str(uuid.uuid4()))
    type: str  # user, word, command
    value: str
    reason: Optional[str] = None
    created_at: float = Field(default_factory=time.time)

# Overlay Settings
class OverlaySettings(BaseModel):
    theme: str = "neon_cyber"
    show_chat: bool = True
    show_gifts: bool = True
    show_likes: bool = True
    show_alerts: bool = True
    gift_min_diamonds: int = 1
    tts_enabled: bool = True
    tts_min_diamonds: int = 10
    custom_css: Optional[str] = None

# Simulation Request Models
class SimulateGiftRequest(BaseModel):
    username: str = "SimulatedUser"
    user_id: Optional[str] = "sim_user_123"
    # None means "use the username", like every other simulated event. The old
    # hardcoded "Simulated Legend" made side-by-side comparison confusing.
    display_name: Optional[str] = None
    gift_name: str = "Rose"  # Rose, Galaxy, Lion, Universe, etc.
    diamond_count: Optional[int] = Field(default=None, ge=0, le=50000)
    # A gift is at least one unit. ge=0 let a caller say 0, which then fell
    # through the "or 1" in the engine and credited a unit nobody sent.
    combo_count: int = Field(default=1, ge=1, le=1000)
    is_streak: bool = False
    # Optional overrides so a test can pin a gift id, or replay a live streak
    # shape: repeat_count is the streak's running total on every frame and
    # repeat_end is False until the last one. Omitted means the old derivation.
    gift_id: Optional[int] = None
    # Same rule as combo_count, decided the same way: a streak's running total
    # counts units, so an explicit 0 is rejected here (422) instead of being
    # read as one unit downstream. Omitted (None) still means "derive it".
    repeat_count: Optional[int] = Field(default=None, ge=1, le=1000)
    repeat_end: Optional[bool] = None
    group_id: Optional[str] = None
    msg_id: Optional[str] = None
    follow_role: int = 0
    follow_status: int = 0
    stream_id: str = "default"

class SimulateChatRequest(BaseModel):
    username: str = "ChatSimUser"
    user_id: Optional[str] = "sim_chat_123"
    comment: str = "!help"
    follow_role: int = 0
    follow_status: int = 0
    stream_id: str = "default"

class SimulateLikeRequest(BaseModel):
    username: str = "LikeSimUser"
    like_count: int = 15
    follow_role: int = 0
    follow_status: int = 0
    stream_id: str = "default"

class SimulateFollowRequest(BaseModel):
    username: str = "FollowSimUser"
    user_id: Optional[str] = "sim_follow_123"
    stream_id: str = "default"

class SimulateSubscribeRequest(BaseModel):
    username: str = "SubSimUser"
    user_id: Optional[str] = "sim_sub_123"
    tier: int = 1
    stream_id: str = "default"

# LiveBox Health Response
class LiveBoxHealthResponse(BaseModel):
    app: str = "TikBox"
    version: str = "1.0.0"
    protocol: int = 1
    state: str = "running"
    uptime_s: float
    # Gift events this daemon session that carried no usable diamond count and
    # therefore credited no points. Named "events", not "gifts", because the
    # engine counts dispatched gift frames; a streak contributes one, not three.
    # Same process scope as uptime_s. 0 means none, or the counter was
    # unavailable -- health never fails because a counter is missing.
    unpriced_gift_events: int = Field(
        default=0,
        description=(
            "Gift events this session that could not be priced; they credited "
            "no points. 0 when none, or when the counter is unavailable."
        ),
    )
    # Ingest frames this process rejected before any write: a shape drift that
    # would otherwise present as an idle stream. Per-process, resets on restart.
    dropped_ingest_frames: int = Field(
        default=0,
        description=(
            "Ingest frames rejected by parsing this session; each was dropped "
            "before any event was written. 0 when none, or when the counter is "
            "unavailable. Non-zero means overlay boards and points may be "
            "missing data."
        ),
    )
