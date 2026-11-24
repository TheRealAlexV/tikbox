# TikBox

Live streaming control suite for TikTok Live: it ingests TikTok events
(gifts, chat, likes, follows, shares, subs), runs an automation/actions engine,
scores a gamification layer (points, leaderboards, auctions, throne, wheel,
goals, timers), and renders OBS overlays in the browser. A Stream Deck plugin
drives it from hardware.

- **Backend**: FastAPI + SQLite, a single uvicorn process serving HTTP and every
  WebSocket route on `8980`. It binds **`127.0.0.1`** only; nginx is the way in.
- **Ingest**: Node daemon that holds the TikTok Live connection and streams events
  into the backend's `/ingest` socket.
- **Frontend**: static HTML/JS overlays served from `/overlays/`.
- **Plugin**: Elgato Stream Deck plugin.

## Production (as deployed)

The live instance is CT **146** on pve01: Ubuntu 24.04, Python 3.12.3 venv at
`/home/alex/TikBox/.venv`, Node 22.23.5, `10.100.0.46/22`. `tikbox.therealalexv.com` is an
**unproxied** Cloudflare CNAME to `hq.vaninollc.com`, and also an internal CNAME to
`ingress-ex.vaninollc.com` so the LAN — the streaming rig included — can resolve it. Public
TLS terminates on **web01**, which proxies `https://10.100.0.46:443` to the CT; the CT's
nginx proxies the loopback API. Without the internal record, every OBS browser source goes
blank while the public URL still looks healthy.

Two known state items, both intentional: `EULER_API_KEY` may be empty (the WebSocket
connect runs on Euler's free Community tier; the paid `/tiktok/sign_url` route is only
needed by `enableExtendedGiftInfo` and `sendChat`, which the daemon does not use), and the
ingest daemon imports the connection class from `tiktok-live-connector/legacy` because
2.5.0 is ESM.

**Operator manual: [`docs/USAGE.md`](docs/USAGE.md)** — URLs, the Stream Deck key
by key, OBS overlay setup, day-to-day operations, every `TIKBOX_*` variable and
a troubleshooting table. Read that before a stream; read the runbook before a
deploy.

Full runbook: **[`deploy/DEPLOYMENT.md`](deploy/DEPLOYMENT.md)**.

---

## Repository layout

| Path | What it is |
|---|---|
| `backend/` | FastAPI app. `app/main.py` (routes, WS, static mount), `app/config.py` (env), `app/auth.py` (the admin + ingest gate), routers under `app/routers/`, engines (`actions_engine.py`, `gamification.py`, `tts_engine.py`, `event_bus.py`, `db.py`, `obs_client.py`), integration clients in `app/livebox/`. `requirements.txt`. |
| `backend/tests/` | pytest suite. |
| `ingest/` | Node TikTok Live connector. `src/index.js` entry, `src/connector.js` (WS → backend `/ingest`). |
| `frontend/overlays/` | Static overlay pages mounted at `/overlays`. |
| `plugin/` | Stream Deck plugin (`com.alex.tikbox.sdPlugin`) + `deploy.js` installer. |
| `data/` | SQLite database (`tikbox.db`). Written only by the API. |
| `deploy/` | Production artifacts: systemd units, nginx vhost, provisioning script, runbook. |
| `docker-compose.yml` | Containerised API + ingest + redis. |
| `.env.example` | Every environment variable the code actually reads. |

---

## Local dev quickstart

Requirements: Python 3.12, Node 22 (`tiktok-live-connector@2.5.0` declares `node >= 20`;
Ubuntu's packaged `nodejs` is 18, so install 22 from NodeSource on a server).

```bash
# 1. Backend
python3 -m venv .venv
. .venv/bin/activate
pip install -r backend/requirements.txt

cp .env.example .env
# Two tokens are required; without them every mutating route 401s and ingest
# exits 1. Generate each separately:
python3 -c "import secrets; print(secrets.token_urlsafe(32))"   # -> TIKBOX_ADMIN_TOKEN
python3 -c "import secrets; print(secrets.token_urlsafe(32))"   # -> TIKBOX_INGEST_TOKEN

# 2. Run the API (HTTP + all WS on 8980, loopback only)
PYTHONPATH=. .venv/bin/uvicorn backend.app.main:app --host 127.0.0.1 --port 8980 --reload

# 3. Ingest (separate terminal; it reads the same .env)
npm install                      # repo root: ingest/ is an npm workspace
set -a; . ./.env; set +a
node ingest/src/index.js
```

Health check: `curl -fsS http://127.0.0.1:8980/healthz`.

Overlays: open `http://127.0.0.1:8980/overlays/index.html`.

Or via Docker locally:

```bash
cp .env.example .env
docker compose up -d
```

Compose publishes `127.0.0.1:8980` and `127.0.0.1:8981` only, matching the
bare-metal bind.

---

## Authentication

Two distinct tokens, both required, both fail closed:

| Token | Used for | Presented as |
|---|---|---|
| `TIKBOX_ADMIN_TOKEN` | every mutating API route (`/api/actions/*`, `/api/points/*`, `/api/overlay/*` writes, TTS control, JockeyBox control) | `Authorization: Bearer <token>` |
| `TIKBOX_INGEST_TOKEN` | the `/ingest` WebSocket handshake | `Authorization: Bearer <token>` on the upgrade |

They must be different values: the ingest token only grants ingest impersonation.
It used to travel as a `?token=` query parameter, which uvicorn's access log wrote
to journald on every reconnect; the backend now refuses a query-string token with
WS_1008, so it must never double as the operator credential.

If a token is unset the backend does not fall open — `require_admin` returns
`401 Authentication required` for everything it guards, and `/ingest` closes the
handshake before accepting. See `backend/app/auth.py`.

The OBS-facing routes (`/overlays/*`, the overlay WebSocket, the TTS audio GET)
are deliberately unauthenticated: a CEF browser source cannot send headers. The
boundary is the `127.0.0.1` bind plus the proxy. See the comment at the top of
`backend/app/auth.py` before changing any of them.

---

## Overlays

Served at `/overlays/<name>` (the `.html` suffix is optional):

`hud`, `alerts`, `eventfeed`, `goals`, `giftbox`, `auction`, `throne`, `wheel`,
`timer`, `songticker`, `rotator`, `fireworks`, `fountains`, plus `index.html`
(launcher) and shared `common.css` / `overlay-client.js`.

Add as OBS Browser Sources at **1080x1920** (9:16) or **1920x1080** (16:9), fps
30. Each overlay derives its socket from the page it was served from
(`wss://<page-host>/ws` on an https origin, `ws://<page-host>/ws` on http), so the
page and the socket always share one origin — see the deployment runbook.

Do not reload an overlay source while on air; a reload drops the socket and
repaints from empty state.

---

## Stream Deck plugin install

The plugin lives in `plugin/com.alex.tikbox.sdPlugin`. It reads `baseUrl` from
`config.json` (default `http://127.0.0.1:8980`) and opens its event socket at
`<ws-base>/events/ws` (`plugin/com.alex.tikbox.sdPlugin/app.js:487`).

`deploy.js` is **dry-run by default**, refuses to run while Stream Deck is
running, and verifies by reading the written profile back from disk:

```bash
# Quit Stream Deck first.
node plugin/deploy.js            # show the plan, write nothing
node plugin/deploy.js --write    # back up the profile and write the keys
```

Then set `adminToken` in `plugin/com.alex.tikbox.sdPlugin/config.json` and
relaunch Stream Deck. The keys land in a child page reached from `Scenes 1`
cell `6,0`.

`deploy.js` honours `STREAMDECK_PLUGINS_PATH` and `STREAMDECK_PROFILES_PATH` to
redirect both sides into a sandbox; **both** must be set for the Stream Deck
running-check to be bypassed.

---

## Configuration

Every variable the code reads is documented in [`.env.example`](.env.example).

- Ports: `TIKBOX_HTTP_PORT` (8980). `TIKBOX_WS_PORT` and `TIKBOX_OVERLAY_PORT`
  are read into config but nothing binds them — one uvicorn serves every socket
  on `TIKBOX_HTTP_PORT`.
- Storage: `TIKBOX_DB_PATH` (default `/home/alex/TikBox/data/tikbox.db`).
- Auth: `TIKBOX_ADMIN_TOKEN`, `TIKBOX_INGEST_TOKEN`, `TIKBOX_ENV`.
- Ingest: `TIKBOX_STREAMER_HANDLE`, `TIKBOX_BACKEND_INGEST_WS`, `EULER_API_KEY`,
  `AUTH_BOT_LIVE_URL`.
- Integrations, all env-configurable (defaults shown): `TIKBOX_OBS_URL`
  (`ws://127.0.0.1:4455`) + `OBS_WEBSOCKET_PASSWORD`, `TIKBOX_JOCKEYBOX_URL`
  (`http://127.0.0.1:17890`) + `TIKBOX_JOCKEYBOX_TOKEN` +
  `TIKBOX_JOCKEYBOX_PORT_SCAN`, `TIKBOX_SHOCKBOX_URL`
  (`http://127.0.0.1:8972`), and the ShutterBox set `TIKBOX_SHUTTERBOX_PIPE`,
  `TIKBOX_SHUTTERBOX_WS_URL`, `TIKBOX_SHUTTERBOX_HTTP_URL`,
  `TIKBOX_SHUTTERBOX_TOKEN`.
- Home Assistant: `TIKBOX_HA_URL`, `TIKBOX_HA_TOKEN`.
- Webhook SSRF guard: `TIKBOX_WEBHOOK_ALLOW_HOSTS`.

OBS, JockeyBox, ShockBox and ShutterBox are optional. None of them can prevent
the API from starting; each integration fails soft per call.

---

## Tests

The venv is `/home/alex/TikBox/.venv` (repo root), not `backend/.venv`.

```bash
cd backend
PYTHONPATH=. ../.venv/bin/pytest -q
```

Integration tests that need the live apps are skipped unless
`TIKBOX_LIVE_TESTS=1`, and only pass on the rig with those apps running:

```bash
TIKBOX_LIVE_TESTS=1 PYTHONPATH=. ../.venv/bin/pytest -q
```

---

## Deployment

Full production runbook (Proxmox CT, DNS, certs, nginx, verification, OBS URLs):
**[`deploy/DEPLOYMENT.md`](deploy/DEPLOYMENT.md)**.
