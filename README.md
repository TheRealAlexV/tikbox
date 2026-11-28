# TikBox

A control suite for a TikTok Live broadcast. It ingests the stream's gifts, chat, likes, follows, shares and subscriptions, runs them through an automation and points engine, and renders the result as browser-source overlays for OBS while a Stream Deck drives the show.

It is built for one operator running one live show, not for a hosted product. It assumes a single stream, a single OBS instance, and a trusted local network.

## What it does

- **Ingest.** A Node daemon holds the TikTok Live connection with `tiktok-live-connector` and pushes normalised events to the backend over a token-authenticated WebSocket.
- **Automation.** Rules fire on those events. Triggers cover gifts, chat commands, follows, shares, subscriptions, like milestones and manual key presses. Actions cover TTS, overlay effects, Home Assistant service calls, OBS scene and source control, JockeyBox transport, and buzz hardware.
- **Gamification.** Points accrual, leaderboards, auctions, a throne for the top supporter, wheel spins, gift-box openings, goals and timers, all persisted in SQLite.
- **Presentation.** Thirteen transparent overlays for OBS browser sources, plus a rotator widget that cycles them.
- **Control.** A Stream Deck plugin with 43 actions and keys across two pages.

## How it fits together

```
TikTok Live
     |
     v
ingest/      Node 22 daemon, tiktok-live-connector
     |       ws /ingest, bearer token
     v
backend/     FastAPI on uvicorn, one process, 127.0.0.1:8980
     |       actions engine, points engine, SQLite at data/tikbox.db
     +----> frontend/overlays/   thirteen overlays for OBS browser sources
     +----> plugin/              Elgato Stream Deck plugin, 43 actions
```

Everything is served from one port, 8980: the HTTP API, three outbound WebSockets (`/ws`, `/events/ws`, `/overlay/ws`), and the overlays themselves.

## Requirements

- Python 3.12
- Node 22
- SQLite, which ships with Python
- Optional: Redis, only for the Docker Compose variant

## Quick start

```bash
git clone https://github.com/TheRealAlexV/tikbox.git
cd tikbox

python3.12 -m venv .venv
.venv/bin/pip install -r backend/requirements.txt

cp .env.example .env
# set TIKBOX_ADMIN_TOKEN, TIKBOX_INGEST_TOKEN and your TikTok target

cd backend
../.venv/bin/uvicorn app.main:app --host 127.0.0.1 --port 8980
```

Start the ingest daemon in a second shell:

```bash
cd ingest
npm ci
npm start
```

Then open `http://127.0.0.1:8980/` for the operator index, which lists every overlay as a clickable preview and shows the app's live health.

## Overlays

Thirteen widgets, each a standalone page you add to OBS as a browser source. Load `/overlays/<name>`, or open `/overlays` for a clickable list.

`alerts`, `fountains`, `goals`, `timer`, `throne`, `auction`, `wheel`, `giftbox`, `fireworks`, `eventfeed`, `rotator`, `songticker`, `hud`.

Exact canvas sizes and per-overlay behaviour are in `docs/USAGE.md`.

## Stream Deck plugin

The plugin lives in `plugin/com.alex.tikbox.sdPlugin` and exposes 43 actions across two pages.

To install, copy that directory into your Stream Deck plugins folder (`%APPDATA%\Elgato\StreamDeck\Plugins` on Windows), copy `config.example.json` to `config.json` inside it, set the base URL and admin token, then restart Stream Deck.

## API

The backend exposes 68 HTTP paths and four WebSocket paths.

- `Authorization: Bearer <TIKBOX_ADMIN_TOKEN>` is required on every route that changes state.
- `/ingest` requires the separate ingest bearer token, checked before the socket is accepted.
- `/ws`, `/events/ws` and `/overlay/ws` are open by design: they carry state out to overlays and the plugin, and one of them is consumed by a process that cannot log in.
- `GET /api/points/leaderboard` is intentionally public for viewer-facing display.

The full route table is in the appendix of `docs/USAGE.md`.

## Configuration

Configuration is environment variables, all prefixed `TIKBOX_`. `.env.example` documents each one with its default. Two matter most:

- `TIKBOX_ENV`: anything outside `development`, `dev` and `test` is treated as production. In production the development tokens are refused and `/docs`, `/redoc` and `/openapi.json` are not served.
- `TIKBOX_DEV_TOKENS=1`: explicit opt-in. It is refused in production regardless, so both would have to be wrong for a development token to work.

## Tests

```bash
cd backend && PYTHONPATH=. ../.venv/bin/pytest -q
cd ingest && npm test
node plugin/test_plugin.js
```

Some integration tests are gated behind `TIKBOX_LIVE_TESTS=1` because they need a reachable device or service.

## Documentation

- `docs/USAGE.md`: operator manual. Every Stream Deck action with its key position and the route it calls, overlay geometry, operations, the full `TIKBOX_` reference, and troubleshooting.
- `docs/tiktok-signing.md`: how TikTok request signing is handled.
- `deploy/DEPLOYMENT.md`: deployment runbook, including systemd units and the reverse-proxy configuration.

## Security notes

- Administrative and ingest access are bearer-token only. Token rejections are logged without recording the token.
- Overlay files are served through a single allowlist predicate. There is no directory listing and no way to reach a non-overlay file through that route.
- Outbound HTTP calls to Home Assistant, JockeyBox, ShockBox and ShutterBox are restricted to configured hosts. Private address ranges are blocked for arbitrary URLs.
- Development tokens are disabled unless explicitly opted into, and are refused in production.

## Status

A personal project for a single live show. No support, no stability guarantees, and the schema may change.
