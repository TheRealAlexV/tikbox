from fastapi import APIRouter, HTTPException, Depends
from pydantic import BaseModel
from typing import Optional
from .. import config
from ..authbot_client import authbot_client

router = APIRouter(prefix="/api/auth", tags=["auth"])

class VerifyTokenRequest(BaseModel):
    token: str

class VerifyTokenResponse(BaseModel):
    valid: bool
    user_id: Optional[str] = None
    username: Optional[str] = None
    role: Optional[str] = "viewer"
    error: Optional[str] = None

@router.post("/verify", response_model=VerifyTokenResponse)
async def verify_token(req: VerifyTokenRequest):
    # If Euler or AuthBot is available, verify token
    res = await authbot_client.verify_token(req.token)
    if res and res.get("valid"):
        return VerifyTokenResponse(
            valid=True,
            user_id=res.get("user_id"),
            username=res.get("username"),
            role=res.get("role", "viewer")
        )
    # Fallback simulation validation for DEVELOPMENT ONLY. In production a dev
    # token must never be a credential: this branch used to be live everywhere,
    # so "tok_dev_*" was an admin login on the deployed box. Anything not
    # development fails closed to the Invalid token response below.
    if not config.IS_PRODUCTION and (
        req.token.startswith("tok_dev_") or req.token == "dev-secret-token"
    ):
        return VerifyTokenResponse(
            valid=True,
            user_id="dev_user_1",
            username="alexvanino",
            role="admin"
        )
    return VerifyTokenResponse(valid=False, error="Invalid token")

@router.get("/profile/{handle}")
async def get_profile(handle: str):
    res = await authbot_client.get_streamer_profile(handle)
    if res:
        return res
    return {
        "handle": handle,
        "status": "offline",
        "avatar_url": f"https://tikbox.therealalexv.com/avatars/{handle}.png",
        "mock": True
    }
