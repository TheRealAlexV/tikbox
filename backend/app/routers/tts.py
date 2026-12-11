import io
from fastapi import APIRouter, HTTPException, Response, Depends, Request
from pydantic import BaseModel, Field
from typing import Optional, List, Dict, Any

from ..auth import require_admin
from ..event_bus import event_bus
from .. import config, scoping
from ..tts_engine import (
    tts_engine_instance,
    audio_queue_instance,
    BlacklistRule,
    ViewerTTSSettings,
    VOICES,
    InvalidVoiceError,
)

router = APIRouter(prefix="/api/v1/tts", tags=["tts"])

# Legacy fallback router compatibility
legacy_router = APIRouter(prefix="/api/tts", tags=["tts_legacy"])


def _read_scope(request: Request):
    """Resolve the caller's read scope (purpose "app").

    ``TIKBOX_REQUIRE_SCOPE`` off (the default) refuses nothing new for a caller
    with no credential: an anonymous read keeps today's answer, while a scoped
    credential still narrows the audio read below. An overlay key is refused in
    both modes -- a key is not a credential for the audio cache.
    """
    scope = scoping.resolve_scope(request, purpose=scoping.PURPOSE_APP)
    if not scope.is_none():
        return scope
    if not scoping.resolve_scope(request, purpose=scoping.PURPOSE_OVERLAY).is_none():
        raise HTTPException(
            status_code=403, detail="An overlay key may not read TTS audio"
        )
    if config.TIKBOX_REQUIRE_SCOPE:
        raise HTTPException(status_code=401, detail="login required")
    return scope



class SynthesizeRequest(BaseModel):
    text: str = Field(max_length=300)
    voice: Optional[str] = None
    speed: Optional[float] = 1.0
    pitch: Optional[float] = 1.0
    unique_id: Optional[str] = None
    engine_preference: Optional[str] = "auto"
    # NOTE: user_roles / diamonds_gifted are deliberately absent. Privileges are
    # resolved server-side from the viewer record; a request body cannot grant them.


class EnqueueTTSRequest(BaseModel):
    text: str = Field(max_length=300)
    priority_level: int = 3  # 1: Gift, 2: VIP, 3: Regular
    username: str = ""
    unique_id: Optional[str] = None


class BlacklistRuleRequest(BaseModel):
    type: str = "exact"  # 'exact', 'wildcard', 'regex'
    pattern: str
    action: str = "skip"  # 'skip', 'bleep', 'mask'
    reason: Optional[str] = None
    exempt_roles: Optional[List[str]] = Field(default_factory=list)
    gift_threshold_exemption: Optional[int] = 0


class ViewerSettingsRequest(BaseModel):
    voice: Optional[str] = "piper_en"
    pitch: Optional[float] = 1.0
    speed: Optional[float] = 1.0
    volume: Optional[float] = 1.0
    enabled: Optional[bool] = True


class MuteRequest(BaseModel):
    muted: bool = True


# Stream Deck mute / skip controls (legacy /api/tts prefix)
_tts_state = {"muted": False}


@router.post("/mute", dependencies=[Depends(require_admin)])
@legacy_router.post("/mute", dependencies=[Depends(require_admin)])
async def set_tts_mute(req: MuteRequest):
    _tts_state["muted"] = req.muted
    return {"status": "success", "muted": req.muted}


@router.post("/skip", dependencies=[Depends(require_admin)])
@legacy_router.post("/skip", dependencies=[Depends(require_admin)])
async def skip_tts():
    cleared = 0
    q = getattr(audio_queue_instance, "queue", None)
    if q is not None and hasattr(q, "clear"):
        try:
            cleared = len(q) if hasattr(q, "__len__") else 0
        except Exception:
            cleared = 0
        q.clear()
    return {"status": "success", "skipped": True, "cleared": cleared, "muted": _tts_state["muted"]}


@router.post("/synthesize", dependencies=[Depends(require_admin)])
@legacy_router.post("/synthesize", dependencies=[Depends(require_admin)])
async def synthesize_text(req: SynthesizeRequest, response: Response = None):
    try:
        result = await tts_engine_instance.synthesize(
            text=req.text,
            voice=req.voice or tts_engine_instance.get_default_voice(),
            speed=req.speed or 1.0,
            pitch=req.pitch or 1.0,
            unique_id=req.unique_id,
            engine_preference=req.engine_preference or "auto"
        )
    except InvalidVoiceError as e:
        raise HTTPException(
            status_code=400,
            detail={"error": str(e), "allowed_voices": sorted(VOICES)}
        )
    # Which tier produced this audio is stated in the body (result["tier"]) and
    # in a header, so a caller that only looks at the audio stream still knows
    # whether it got real speech or the fallback tone.
    if result.get("tier") and response is not None:
        response.headers["X-TTS-Tier"] = str(result["tier"])
    return result


@router.post("/queue", dependencies=[Depends(require_admin)])
@legacy_router.post("/queue", dependencies=[Depends(require_admin)])
async def enqueue_tts(req: EnqueueTTSRequest):
    result = await audio_queue_instance.enqueue(
        text=req.text,
        priority_level=req.priority_level,
        username=req.username,
        unique_id=req.unique_id
    )
    return result


@router.get("/audio/{audio_id}")
@legacy_router.get("/audio/{audio_id}")
async def get_audio_buffer(request: Request, audio_id: str):
    scope = _read_scope(request)
    if audio_id not in tts_engine_instance.audio_cache:
        raise HTTPException(status_code=404, detail="Audio buffer not found or expired")
    if scope.is_stream():
        owner = tts_engine_instance.audio_stream(audio_id) or "default"
        if owner != scope.stream_id:
            # The same 404 an unknown id gets: a scoped caller must not learn
            # that this id exists, let alone hear another stream's audio.
            raise HTTPException(status_code=404, detail="Audio buffer not found or expired")

    audio_bytes = tts_engine_instance.audio_cache[audio_id]
    headers = {"Content-Disposition": f'inline; filename="{audio_id}.wav"'}
    tier = tts_engine_instance.audio_tier(audio_id)
    if tier:
        headers["X-TTS-Tier"] = tier
    return Response(
        content=audio_bytes,
        media_type="audio/wav",
        headers=headers
    )


# -------------------------------------------------------------
# Blacklist & Moderation CRUD endpoints
# -------------------------------------------------------------

@router.get("/blacklist", response_model=List[BlacklistRule])
@legacy_router.get("/blacklist", response_model=List[BlacklistRule])
async def list_blacklist_rules():
    return tts_engine_instance.moderator.rules


@router.post("/blacklist", response_model=BlacklistRule, dependencies=[Depends(require_admin)])
@legacy_router.post("/blacklist", response_model=BlacklistRule, dependencies=[Depends(require_admin)])
async def create_blacklist_rule(req: BlacklistRuleRequest):
    rule = BlacklistRule(
        type=req.type,
        pattern=req.pattern,
        action=req.action,
        reason=req.reason,
        exempt_roles=req.exempt_roles or [],
        gift_threshold_exemption=req.gift_threshold_exemption or 0
    )
    saved = tts_engine_instance.moderator.add_rule(rule)
    return saved


@router.delete("/blacklist/{rule_id}", dependencies=[Depends(require_admin)])
@legacy_router.delete("/blacklist/{rule_id}", dependencies=[Depends(require_admin)])
async def delete_blacklist_rule(rule_id: str):
    deleted = tts_engine_instance.moderator.remove_rule(rule_id)
    if not deleted:
        raise HTTPException(status_code=404, detail="Rule not found")
    return {"status": "success", "deleted_rule_id": rule_id}


# -------------------------------------------------------------
# Viewer Preferences endpoints
# -------------------------------------------------------------

@router.get("/settings/{unique_id}", response_model=ViewerTTSSettings)
@legacy_router.get("/settings/{unique_id}", response_model=ViewerTTSSettings)
async def get_viewer_settings(unique_id: str):
    return tts_engine_instance.viewer_settings.get_settings(unique_id)


@router.post("/settings/{unique_id}", response_model=ViewerTTSSettings, dependencies=[Depends(require_admin)])
@legacy_router.post("/settings/{unique_id}", response_model=ViewerTTSSettings, dependencies=[Depends(require_admin)])
async def update_viewer_settings(unique_id: str, req: ViewerSettingsRequest):
    settings = ViewerTTSSettings(
        unique_id=unique_id,
        voice=req.voice or "piper_en",
        pitch=req.pitch or 1.0,
        speed=req.speed or 1.0,
        volume=req.volume or 1.0,
        enabled=req.enabled if req.enabled is not None else True
    )
    saved = tts_engine_instance.viewer_settings.save_settings(settings)
    return saved


# -------------------------------------------------------------
# Stream Deck voice / blacklist / queue controls
# -------------------------------------------------------------

class VoiceSelectRequest(BaseModel):
    voice: str
    # When set, only that viewer is changed; otherwise the global default moves.
    unique_id: Optional[str] = None


class BlacklistToggleRequest(BaseModel):
    enabled: bool = True


@router.post("/voice", dependencies=[Depends(require_admin)])
@legacy_router.post("/voice", dependencies=[Depends(require_admin)])
async def select_voice(req: VoiceSelectRequest):
    """Point a viewer (or the global default) at a valid voice."""
    if req.voice not in VOICES:
        raise HTTPException(
            status_code=400,
            detail={"error": f"unknown voice {req.voice!r}", "allowed_voices": sorted(VOICES)},
        )

    if req.unique_id:
        current = tts_engine_instance.viewer_settings.get_settings(req.unique_id)
        current.voice = req.voice
        saved = tts_engine_instance.viewer_settings.save_settings(current)
        scope = "viewer"
        result = saved.model_dump()
    else:
        tts_engine_instance.set_default_voice(req.voice)
        scope = "global"
        result = {"voice": req.voice}

    # Voice is server-side TTS state; no overlay widget consumes it, so no frame.
    return {"status": "success", "scope": scope, "result": result}


@router.post("/blacklist/enabled", dependencies=[Depends(require_admin)])
@legacy_router.post("/blacklist/enabled", dependencies=[Depends(require_admin)])
async def toggle_blacklist(req: BlacklistToggleRequest):
    enabled = tts_engine_instance.moderator.set_enabled(req.enabled)
    # Persisted global kill switch; no overlay frame applies.
    return {"status": "success", "enabled": enabled}


@router.get("/blacklist/enabled")
async def blacklist_enabled():
    return {"enabled": bool(getattr(tts_engine_instance.moderator, "enabled", True))}


@router.post("/queue/clear", dependencies=[Depends(require_admin)])
@legacy_router.post("/queue/clear", dependencies=[Depends(require_admin)])
async def clear_tts_queue():
    """Empty the pending audio queue, leaving the in-flight utterance alone."""
    cleared = 0
    q = getattr(audio_queue_instance, "queue", None)
    if q is not None:
        while True:
            try:
                q.get_nowait()
                cleared += 1
            except Exception:
                break
    # Server-side audio queue; no overlay frame applies.
    return {"status": "success", "cleared": cleared}


@router.get("/mute")
@legacy_router.get("/mute")
async def get_tts_mute():
    """Current mute state, so a key press flips reality instead of a guess."""
    return {"muted": bool(_tts_state["muted"])}
