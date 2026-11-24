import aiohttp
import logging
from typing import Optional, Dict, Any
from .config import AUTH_BOT_LIVE_URL

logger = logging.getLogger("tikbox.authbot")

class AuthBotClient:
    def __init__(self, base_url: str = AUTH_BOT_LIVE_URL):
        self.base_url = base_url.rstrip("/")

    async def verify_token(self, token: str) -> Optional[Dict[str, Any]]:
        """Verify an authentication token with authbotlive.therealalexv.com"""
        url = f"{self.base_url}/api/auth/verify"
        try:
            async with aiohttp.ClientSession() as session:
                async with session.post(url, json={"token": token}, timeout=5) as resp:
                    if resp.status == 200:
                        return await resp.json()
                    else:
                        logger.warning(f"Auth verify returned status {resp.status}")
                        return None
        except Exception as e:
            logger.error(f"Failed to verify token against AuthBot: {e}")
            return None

    async def get_streamer_profile(self, handle: str) -> Optional[Dict[str, Any]]:
        """Fetch streamer profile info via authbot proxy"""
        url = f"{self.base_url}/api/streamer/{handle}"
        try:
            async with aiohttp.ClientSession() as session:
                async with session.get(url, timeout=5) as resp:
                    if resp.status == 200:
                        return await resp.json()
                    return None
        except Exception as e:
            logger.error(f"Failed to fetch streamer profile for {handle}: {e}")
            return None

authbot_client = AuthBotClient()
