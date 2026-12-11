"""Viewer-token endpoint.

There is no external token service behind this route. It used to call
``authbot_client`` (``POST /api/auth/verify`` on authbotlive.therealalexv.com),
which returns 404 on the live host -- the service does not provide that API.
The client and its profile proxy are deleted rather than left to be "fixed" by
the next person, so what remains is only the opt-in development fallback below.

The route is deliberately unauthenticated (it IS the check) and fails closed: it
accepts nothing unless TIKBOX_DEV_TOKENS=1 is set on a non-production box.
"""

from fastapi import APIRouter
from pydantic import BaseModel
from typing import Optional
from .. import config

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
    # Development fallback, opt-in and development only. Two gates, because
    # either alone has failed before:
    #   * TIKBOX_DEV_TOKENS=1 -- explicit operator opt-in. Unset means the branch
    #     is dead, so absence refuses rather than grants. The token strings are in
    #     git history and are therefore public; they must never be a default.
    #   * not IS_PRODUCTION    -- a hard block that an opt-in cannot override.
    # Anything else falls through to the Invalid token response below.
    if config.DEV_TOKENS_ENABLED and not config.IS_PRODUCTION and (
        req.token.startswith("tok_dev_") or req.token == "dev-secret-token"
    ):
        return VerifyTokenResponse(
            valid=True,
            user_id="dev_user_1",
            username="alexvanino",
            role="admin",
        )
    return VerifyTokenResponse(valid=False, error="Invalid token")
