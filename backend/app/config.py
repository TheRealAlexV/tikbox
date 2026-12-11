import logging
import os
from pydantic import BaseModel
from dotenv import load_dotenv

load_dotenv()

HTTP_PORT: int = int(os.getenv("TIKBOX_HTTP_PORT", "8980"))
WS_PORT: int = int(os.getenv("TIKBOX_WS_PORT", "8981"))
OVERLAY_PORT: int = int(os.getenv("TIKBOX_OVERLAY_PORT", "8982"))

DB_PATH: str = os.getenv("TIKBOX_DB_PATH", "/home/alex/TikBox/data/tikbox.db")
EULER_API_KEY: str = os.getenv("EULER_API_KEY", "")

# --- Streams ------------------------------------------------------------------
# The operator may run several TikTok rooms from one daemon. Each row in the
# `streams` table is one connector; `default` is the row every legacy caller
# maps to and is therefore undeletable.
TIKBOX_MAX_STREAMS: int = int(os.getenv("TIKBOX_MAX_STREAMS", "5"))

# Per-stream Euler keys are handed to the ingest daemon through one private file
# per stream, never through the API: /api/ingest/streams is deliberately
# secret-free. The daemon runs on the same host, so a 0600 file is enough. A
# missing file means "use EULER_API_KEY" (which may itself be empty).
STREAM_KEYS_DIR: str = os.getenv(
    "TIKBOX_STREAM_KEYS_DIR", os.path.join(os.path.dirname(DB_PATH), "stream-keys")
)

# --- Auth credentials ---------------------------------------------------------
# Two distinct tokens, on purpose:
#   * ADMIN  -- operator/Stream Deck credential for the mutating HTTP API
#               (Authorization: Bearer <token>).
#   * INGEST -- Node ingest daemon handshake token, delivered as
#               `Authorization: Bearer <token>` on the /ingest WebSocket upgrade.
#               Kept separate because it only grants ingest impersonation. It used
#               to travel as ?token=, which uvicorn's access log wrote to journald
#               on every reconnect; that carrier is now refused with WS_1008.
# Both are required in production. If unset, the backend fails CLOSED: every
# authenticated route is refused (see app/auth.py), never left open.
TIKBOX_ADMIN_TOKEN: str = os.getenv("TIKBOX_ADMIN_TOKEN", "")
TIKBOX_INGEST_TOKEN: str = os.getenv("TIKBOX_INGEST_TOKEN", "")
# Scoped credential for the /api/simulator routes only. A second team (gift/chat
# integration) needs to drive simulated events without holding the admin token,
# which would also unlock stream deletion and the clear routes. Unset or empty
# DISABLES the scoped branch entirely: the simulator routes then accept only the
# admin token. Never "empty means accepted" -- see require_simulator in auth.py.
TIKBOX_SIMULATOR_TOKEN: str = os.getenv("TIKBOX_SIMULATOR_TOKEN", "")

# --- Browser session (owner cookie) -------------------------------------------
# The edge proxy authenticates a browser against a single Google account and
# passes it as ``X-Auth-Request-Email``. The app trusts that header only when it
# matches OWNER_EMAIL and only mints a session cookie signed with SESSION_SECRET.
# If either value is empty the cookie feature is DISABLED: no cookie is minted
# and no cookie authenticates. The bearer-token paths above are unaffected.
TIKBOX_OWNER_EMAIL: str = os.getenv("TIKBOX_OWNER_EMAIL", "").strip()
TIKBOX_SESSION_SECRET: str = os.getenv("TIKBOX_SESSION_SECRET", "")

# --- Streamer surface (TikTok Login Kit) --------------------------------------
# The streamer cookie is a SEPARATE authority from the owner cookie above: a
# TikTok account that owns one stream must not be able to reach the operator
# API. Its secret is therefore its own variable and is never derived from
# TIKBOX_SESSION_SECRET; the MAC input is domain-separated as well, so even an
# operator who pastes the same value into both cannot mint a streamer session
# with an owner-secret signature (see streamer_auth.py).
#
# Unset means the /stream surface FAILS CLOSED with 503 -- there is no
# "fall back to the operator secret" path, because that fallback is exactly the
# coupling domain separation exists to survive.
TIKBOX_STREAMER_SESSION_SECRET: str = os.getenv("TIKBOX_STREAMER_SESSION_SECRET", "")

# TikTok Login Kit is NOT spoken from here. AuthBotLive is the only app with
# TikTok authorization (TikTok requests may not come from any other domain), so
# TikBox talks to the AuthBotLive broker instead: it builds the broker's
# authorize URL, and exchanges the returned one-time code server-side. No TikTok
# host or credential appears in this repo.
TIKBOX_AUTHBOTLIVE_URL: str = os.getenv(
    "TIKBOX_AUTHBOTLIVE_URL", "https://authbotlive.therealalexv.com"
).rstrip("/")
# Service key for POST /api/oauth/exchange. Unset means GET /stream/login answers
# 503 and mints nothing -- same fail-closed discipline as the session secret.
TIKBOX_AUTHBOTLIVE_SERVICE_KEY: str = os.getenv("TIKBOX_AUTHBOTLIVE_SERVICE_KEY", "")
TIKBOX_STREAMER_REDIRECT_URI: str = os.getenv(
    "TIKBOX_STREAMER_REDIRECT_URI", "https://tikbox.therealexv.com/stream/callback"
)

# Treat any non-development environment as production so a missing token is
# surfaced loudly at startup instead of quietly failing closed.
TIKBOX_ENV: str = os.getenv("TIKBOX_ENV", "development")
IS_PRODUCTION: bool = TIKBOX_ENV.lower() not in ("development", "dev", "test")

# The dev-token fallback in /api/auth/verify (tok_dev_* / dev-secret-token) is
# opt-in, not opt-out: with this unset the branch is dead and those strings are
# ordinary invalid tokens. "Absent means refused" is the point. It is a second
# gate, not a replacement for IS_PRODUCTION: even an explicit opt-in cannot
# revive the branch on a non-development box (see app/routers/auth.py).
DEV_TOKENS_ENABLED: bool = os.getenv("TIKBOX_DEV_TOKENS", "") == "1"

# The interactive docs (/docs, /redoc, /openapi.json) fail CLOSED, mirroring the
# auth gate above: the schema hands out the whole route map -- every mutating
# route and the shape of the auth gate with it. They are served only when
# TIKBOX_ENV says *explicitly* that this is a development box. An absent variable
# is not development: TIKBOX_ENV defaults to "development" for IS_PRODUCTION's
# sake, so the raw value is inspected here rather than the defaulted one, and a
# typo hides the docs instead of publishing them.
def _docs_enabled(raw_env: str | None) -> bool:
    """True only when TIKBOX_ENV *explicitly* names a development environment.

    A separate function so the derivation can be tested as a table: "absent" and
    "some typo" are exactly the cases that used to fail open.
    """
    return (raw_env or "").strip().lower() in ("development", "dev", "test")


DOCS_ENABLED: bool = _docs_enabled(os.getenv("TIKBOX_ENV"))


def warn_if_auth_tokens_missing(logger) -> None:
    """Log a prominent warning when an auth token is unset.

    Never logs the token value. Called once at backend startup.
    """
    missing = [
        name
        for name, value in (
            ("TIKBOX_ADMIN_TOKEN", TIKBOX_ADMIN_TOKEN),
            ("TIKBOX_INGEST_TOKEN", TIKBOX_INGEST_TOKEN),
        )
        if not value
    ]
    if not missing:
        return
    level = logging.ERROR if IS_PRODUCTION else logging.WARNING
    logger.log(
        level,
        "AUTH NOT CONFIGURED: %s unset. Authenticated routes will FAIL CLOSED "
        "(refuse all requests) until the token(s) are provided. Generate one with: "
        'python -c "import secrets;print(secrets.token_urlsafe(32))"',
        ", ".join(missing),
    )

# --- Downstream service endpoints -------------------------------------------
# Every integration in actions_engine / livebox reads these; nothing hardcodes
# a host or port any more. Defaults match the local rig.
HA_URL: str = os.getenv("TIKBOX_HA_URL", "http://127.0.0.1:8123").rstrip("/")
HA_TOKEN: str = os.getenv("TIKBOX_HA_TOKEN", "")

# JockeyBox binds 127.0.0.1:17890 and walks upward when the port is busy, so
# this is a base URL the client probes, not a single address.
# Song ticker: polls JockeyBox so overlay/songticker.html receives song_update.
# Set TIKBOX_SONG_TICKER=0 to disable the poller (tests do this).
SONG_TICKER_ENABLED: bool = os.getenv("TIKBOX_SONG_TICKER", "1") != "0"
JOCKEYBOX_URL: str = os.getenv("TIKBOX_JOCKEYBOX_URL", "http://127.0.0.1:17890").rstrip("/")
JOCKEYBOX_TOKEN: str = os.getenv("TIKBOX_JOCKEYBOX_TOKEN", "")
JOCKEYBOX_PORT_SCAN: int = int(os.getenv("TIKBOX_JOCKEYBOX_PORT_SCAN", "10"))

# ShockBox: loopback HTTP + SSE, routes auto-prefixed with /api/<module>.
SHOCKBOX_URL: str = os.getenv("TIKBOX_SHOCKBOX_URL", "http://127.0.0.1:8972").rstrip("/")

# ShutterBox: one named pipe (Windows) plus ws/http with ?token=. Token is
# ControlToken in %APPDATA%\ShutterBox\config.json on the Windows rig.
SHUTTERBOX_PIPE: str = os.getenv("TIKBOX_SHUTTERBOX_PIPE", r"\\.\pipe\ShutterBox.Control.v1")
SHUTTERBOX_WS_URL: str = os.getenv("TIKBOX_SHUTTERBOX_WS_URL", "ws://127.0.0.1:47821")
SHUTTERBOX_HTTP_URL: str = os.getenv("TIKBOX_SHUTTERBOX_HTTP_URL", "http://127.0.0.1:47822")
SHUTTERBOX_TOKEN: str = os.getenv("TIKBOX_SHUTTERBOX_TOKEN", "")

# OBS WebSocket v5.
OBS_URL: str = os.getenv("TIKBOX_OBS_URL", "ws://127.0.0.1:4455")
OBS_PASSWORD: str = os.getenv("OBS_WEBSOCKET_PASSWORD", "")

# Webhook SSRF guard: operators may name hosts that must resolve to an
# otherwise-blocked address (comma separated).
WEBHOOK_ALLOW_HOSTS: list[str] = [
    h.strip().lower()
    for h in os.getenv("TIKBOX_WEBHOOK_ALLOW_HOSTS", "").split(",")
    if h.strip()
]

CORS_ORIGINS: list[str] = [
    "https://tikbox.therealalexv.com",
    "http://tikbox.therealalexv.com",
    "http://localhost:3000",
    "http://localhost:8980",
    "http://localhost:8981",
    "http://localhost:8982",
    "http://127.0.0.1:8980",
    "http://127.0.0.1:8981",
    "http://127.0.0.1:8982",
]

DEFAULT_STREAMER_HANDLE: str = os.getenv("TIKBOX_STREAMER_HANDLE", "therealalexv")
COMBO_DEBOUNCE_MS: int = int(os.getenv("TIKBOX_COMBO_DEBOUNCE_MS", "2000"))

# --- Gift accounting ----------------------------------------------------------
# `GET /api/events/gifts` prices diamonds here, not in the UI. TikTok publishes
# no diamond-to-dollar rate at all (its virtual-items policy says diamonds are not
# money), so every number below is a third-party estimate and every response
# echoes the values it used. Half a cent per diamond is the 2026 consensus
# midpoint (50% of a ~$0.01 coin); the low/high bounds bracket the spread the
# sources actually disagree over, and they are configuration, not truth.
USD_PER_DIAMOND: float = float(os.getenv("TIKBOX_USD_PER_DIAMOND", "0.005"))
USD_PER_DIAMOND_LOW: float = float(os.getenv("TIKBOX_USD_PER_DIAMOND_LOW", "0.0025"))
USD_PER_DIAMOND_HIGH: float = float(os.getenv("TIKBOX_USD_PER_DIAMOND_HIGH", "0.0053"))

# The gifter table is paginated because a busy room has hundreds of gifters. This
# is the page size when a request does not name one; the route caps whatever the
# caller asks for at 100 regardless (see _GIFTER_LIMIT_MAX in routers/events.py).
GIFTER_LIMIT_DEFAULT: int = int(os.getenv("TIKBOX_GIFTER_LIMIT_DEFAULT", "25"))
