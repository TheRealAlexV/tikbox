# TikBox — Deployment Runbook

TikBox is two processes and a static overlay directory:

- **`tikbox-api`** — one uvicorn worker (FastAPI) serving HTTP *and* every WebSocket
  route on a single port. Binds **`127.0.0.1`**, never a LAN address
  (`package.json:7`).
- **`tikbox-ingest`** — a Node daemon that holds the TikTok Live connection and
  forwards normalized events into the API over `/ingest`.
- **overlays** — plain HTML/JS under `frontend/overlays/`, served by the API.

Everything else (`JockeyBox`, `ShockBox`, `ShutterBox`, OBS, Stream Deck) lives on the
Windows rig and is reached over the network by the API. The API is the only thing on
the CT.

| Item | Value | Verified in |
|---|---|---|
| CT | `112`, hostname `tikbox`, Debian 12 LXC, 4 cores / 4096 MB / 8 GB `ceph-ssd` | `deploy/provision-ct.sh:15-22` |
| Internal IP | `10.100.0.12/22`, gw `10.100.0.1`, DNS `10.100.0.2` | `deploy/provision-ct.sh:17-19` |
| Public name | `tikbox.therealalexv.com` | `backend/app/config.py:95-105` (CORS allow-list) |
| API port | `8980` (HTTP + all WS), bound `127.0.0.1` | `backend/app/config.py:8`, `package.json:7` |
| `8981` | Declared, **not bound** by the backend. Only a compose host mapping and a legacy plugin default | `backend/app/config.py:9`, `docker-compose.yml:48` |
| `8982` | Declared, **not bound** by the backend | `backend/app/config.py:10` |
| SQLite | `/home/alex/TikBox/data/tikbox.db` | `backend/app/config.py:12` |
| venv | `/home/alex/TikBox/.venv` | `deploy/tikbox.service:19` |
| Service user | `alex` | `deploy/tikbox.service:13` |

> **The loopback bind is the security boundary.** `uvicorn` listens on `127.0.0.1:8980`
> only. Nothing reaches the API except a process on the CT — in practice, nginx. Do not
> "fix" a missing header by changing the bind to `0.0.0.0`; you would expose the
> unauthenticated overlay routes to the whole network.

---

## 0. Prerequisites

### On the CT (`tikbox`, `10.100.0.12`)

- Debian 12, `python3`, `python3-venv`, `nginx`, `certbot`,
  `python3-certbot-dns-cloudflare`, `node` 20+ (22 recommended), `git` optional.
- The repo checked out at `/home/alex/TikBox`, owned by `alex`.
- Outbound HTTPS to `acme-v02.api.letsencrypt.org` and the Cloudflare API.

### On the Windows rig

- OBS Studio with **obs-websocket 5.x enabled** (Tools → WebSocket Server Settings),
  listening on `4455`, password set.
- `JockeyBox`, `ShockBox` and `ShutterBox` installed if you intend to control them.
  All three are optional: the API starts and runs without them and fails soft per call.
- Elgato Stream Deck 6.0+ with the `Streaming` profile containing a `Scenes 1` page.

### Accounts and access

- Proxmox (`root@pve1`) and the `ceph-ssd` store.
- NetBox, to reserve the address and record the CT.
- A Cloudflare API token scoped to `therealalexv.com` with **DNS:Edit**, for certbot.
- The `vaninollc-deploy` conventions for this estate: IPs are recorded in NetBox, and a
  service is either **public** (explicit Cloudflare `CNAME → hq.vaninollc.com`) or
  **internal** (no Cloudflare record; the name resolves to `10.100.0.12`). Section 3
  applies that rule to TikBox.

---

## 1. Generate the two tokens

TikBox uses two credentials, and they must be **different values**:

| Variable | Who presents it | Where it travels |
|---|---|---|
| `TIKBOX_ADMIN_TOKEN` | Stream Deck plugin, operator, `curl` | `Authorization: Bearer <token>` header |
| `TIKBOX_INGEST_TOKEN` | the Node ingest daemon | `?token=<token>` on the `/ingest` WebSocket upgrade |

Generate one value for each:

```bash
python3 -c "import secrets; print(secrets.token_urlsafe(32))"
python3 -c "import secrets; print(secrets.token_urlsafe(32))"
```

**Do not reuse one value for both.** The ingest token is a URL query parameter, so it
can land in an nginx access log, a proxy log, or a terminal scrollback. The admin token
grants every mutating route (`/api/actions/*`, `/api/points/*`, `/api/overlay/*` writes,
TTS control, JockeyBox control). A leaked overlay of the ingest token must never be a
leaked admin credential.

Where each value goes:

| File | Key | Read by |
|---|---|---|
| `/home/alex/TikBox/.env` | `TIKBOX_ADMIN_TOKEN` | `backend/app/config.py:25` |
| `/home/alex/TikBox/.env` | `TIKBOX_INGEST_TOKEN` | `backend/app/config.py:26` and `ingest/src/index.js:10` |
| `plugin/com.alex.tikbox.sdPlugin/config.json` | `adminToken` | the Stream Deck plugin |

Both systemd units load the **same** `EnvironmentFile` (`deploy/tikbox.service:18`,
`deploy/tikbox-ingest.service:18`), so both variables are visible to both processes.
The directive is `EnvironmentFile=-/home/alex/TikBox/.env`; the leading `-` makes the
file optional, so a missing `.env` cannot abort the unit at load time.
That is harmless: each process only checks its own. Never put `TIKBOX_INGEST_TOKEN` in
the plugin's `config.json`.

### What fails without them

- **Admin token unset** — `backend/app/auth.py:43-64` fails closed. Every route with
  `dependencies=[Depends(require_admin)]` returns `401 Authentication required`. There is
  no "unset means open" path.
- **Ingest token unset** — the backend rejects the `/ingest` handshake before `accept()`
  (`backend/app/main.py:137-140`), and the daemon refuses to start at all:
  `process.exit(1)` with a FATAL line (`ingest/src/index.js:11-20`).
- Set `TIKBOX_ENV=production` so a missing token is surfaced at startup rather than
  silently failing closed (`backend/app/config.py:30-31`, `main.py:50-51`).

---

## 2. Create the CT

Dry run first, then apply. The script changes nothing without `--apply`
(`deploy/provision-ct.sh:5-9`).

```bash
cd /home/alex/TikBox/deploy
./provision-ct.sh                 # prints the plan, changes nothing
sudo ./provision-ct.sh --apply    # creates CT 112
```

Override with environment variables if a value differs:
`CTID`, `CT_HOSTNAME`, `PVE_NODE`, `CEPH_STORAGE`, `DISK_GB`, `CORES`, `MEMORY_MB`,
`BRIDGE` (`deploy/provision-ct.sh:35-46`).

Before the CT exists, confirm the address is free and record it:

```bash
ping -c1 -W1 10.100.0.12 || echo "free"
```

Reserve `10.100.0.12` in NetBox under the INFRA prefix `10.100.0.0/22`, then record the
CT against it. Every other `vaninollc-deploy` service expects to find this address in
NetBox; skipping it breaks DNS review later.

---

## 3. DNS: TikBox is a public service

**Decision: public.** `tikbox.therealalexv.com` gets an explicit Cloudflare
`CNAME → hq.vaninollc.com`, proxied.

Why: the operator drives TikBox remotely (Stream Deck at the desk, `curl` and the
settings UI from anywhere), and the Windows rig is not guaranteed to route to the INFRA
VLAN. A public name is the only one that works for both without a VPN.

What that costs, stated plainly: the overlay routes and the overlay WebSocket are
**unauthenticated by design** (Section 6), so anyone who knows the name can load an
overlay page. They render broadcast graphics; they cannot mutate state. Every mutating
route requires the Bearer token, and `/ingest` requires the ingest token. Accept that
trade or make the service internal — do not "protect" the overlays with a header, because
OBS's CEF browser source cannot send one.

The zone **`therealalexv.com` must already exist in the VaninoLLC Cloudflare account**
before either the record or the certificate can be created — `certbot --dns-cloudflare`
creates the `_acme-challenge` record inside that zone and fails immediately if it is
absent. The single-"alex" spelling `therealexv.com` is **not** a registered zone: never
use it in a vhost, a certificate path or a `certbot -d` argument.

Add the record in the `therealalexv.com` zone:

```text
tikbox.therealalexv.com   CNAME   hq.vaninollc.com   (proxied)
```

That is the only DNS record TikBox needs. There is no internal name and no LAN origin:
the API binds `127.0.0.1` only (`package.json:7`), so the HTTPS vhost on the CT is the
single entry point for every client. A machine on the LAN uses the same public hostname
over the same vhost; it does not get a second name or a second port. Overlay pages derive
their `wss://` URL from `window.location`
(`frontend/overlays/overlay-client.js`), so whatever hostname loads the page is the
hostname the socket uses. Nothing to add.

---

## 4. nginx and TLS

### Topology correction

The previous revision of this runbook proxied from `web01` to `10.100.0.12:8980`. That no
longer works: the API binds `127.0.0.1` (`package.json:7`), so nothing off-box can reach
`8980`. **nginx must run on the TikBox CT itself** and proxy to `127.0.0.1:8980`.

### Install the vhost

```bash
sudo cp /home/alex/TikBox/deploy/nginx-tikbox.therealalexv.com.conf \
        /etc/nginx/sites-available/tikbox.therealalexv.com.conf
sudo ln -sf /etc/nginx/sites-available/tikbox.therealalexv.com.conf \
            /etc/nginx/sites-enabled/tikbox.therealalexv.com.conf
sudo nginx -t && sudo systemctl reload nginx
```

The file defines one server block, and one origin:

1. `443` for `tikbox.therealalexv.com` — the operator API **and** the overlays. TLS is
   terminated here; auth is the app's Bearer check.

Overlay pages derive their WebSocket URL from `window.location`
(`frontend/overlays/overlay-client.js:resolveWsUrl`), so an `https` page opens
`wss://tikbox.therealalexv.com/ws` — same origin, no extra port. That is why the old
`10.100.0.12:8980` plain-HTTP overlay origin is gone: it existed only to feed a
hardcoded `ws://<host>:8980/ws`. If the CT's IP changes, nothing in the vhost moves.

### Certificate

One certificate per domain, no wildcards:

The zone must already exist in Cloudflare (Section 3) or this exits non-zero before any
DNS write is attempted.

```bash
sudo certbot --dns-cloudflare \
  --dns-cloudflare-credentials /root/.secrets/cloudflare.ini \
  -d tikbox.therealalexv.com \
  --nginx
```

`-d` takes the double-"alex" spelling only. The certificate lands in
`/etc/letsencrypt/live/tikbox.therealalexv.com/`, which is the path the vhost expects.

`cloudflare.ini` holds the scoped token:

```ini
dns_cloudflare_api_token = <token with DNS:Edit on therealalexv.com>
```

```bash
sudo chmod 600 /root/.secrets/cloudflare.ini
```

Renewal is a systemd timer from the certbot package; confirm with
`sudo certbot renew --dry-run`.

Overlays ride the same TLS vhost as the API. There is no separate overlay origin and no
plain-HTTP listener: an `https` page opens a `wss` socket to the host that served it.

---

## 5. Install the backend and ingest

### Environment file

```bash
cd /home/alex/TikBox
cp .env.example .env
chmod 600 .env
```

Create it before first start if you want the API usable. The service **does start
without it**: `EnvironmentFile=-...` and `env_file.required: false` both treat the file
as optional. With no `.env`, `TIKBOX_ADMIN_TOKEN` is unset and the backend fails closed
(`backend/app/auth.py:52`): every mutating route returns `401 Authentication required`.
That is the intended behaviour, not a bug to chase. The same applies to the ingest
daemon, which exits `1` on a missing `TIKBOX_INGEST_TOKEN`.

Fill in at minimum:

```ini
TIKBOX_ENV=production
TIKBOX_ADMIN_TOKEN=<first generated value>
TIKBOX_INGEST_TOKEN=<second generated value>
TIKBOX_DB_PATH=/home/alex/TikBox/data/tikbox.db
TIKBOX_STREAMER_HANDLE=therealalexv
```

Optional, only if the integration exists on your rig — defaults shown
(`backend/app/config.py:61-90`):

```ini
TIKBOX_OBS_URL=ws://127.0.0.1:4455
OBS_WEBSOCKET_PASSWORD=
TIKBOX_JOCKEYBOX_URL=http://127.0.0.1:17890
TIKBOX_JOCKEYBOX_TOKEN=
TIKBOX_JOCKEYBOX_PORT_SCAN=10
TIKBOX_SHOCKBOX_URL=http://127.0.0.1:8972
TIKBOX_SHUTTERBOX_PIPE=\\.\pipe\ShutterBox.Control.v1
TIKBOX_SHUTTERBOX_WS_URL=ws://127.0.0.1:47821
TIKBOX_SHUTTERBOX_HTTP_URL=http://127.0.0.1:47822
TIKBOX_SHUTTERBOX_TOKEN=
TIKBOX_HA_URL=http://127.0.0.1:8123
TIKBOX_HA_TOKEN=
TIKBOX_BACKEND_INGEST_WS=ws://127.0.0.1:8980/ingest
EULER_API_KEY=
AUTH_BOT_LIVE_URL=https://authbotlive.therealalexv.com
TIKBOX_WEBHOOK_ALLOW_HOSTS=
```

`TIKBOX_WS_PORT` and `TIKBOX_OVERLAY_PORT` are read into config but **nothing binds
them**. Setting them changes nothing.

### Backend

```bash
cd /home/alex/TikBox
python3 -m venv .venv
. .venv/bin/activate
pip install -r backend/requirements.txt
deactivate

sudo cp deploy/tikbox.service /etc/systemd/system/tikbox.service
sudo systemctl daemon-reload
sudo systemctl enable --now tikbox
```

The unit runs `uvicorn app.main:app --host 127.0.0.1 --port 8980` from
`/home/alex/TikBox/backend` with `/home/alex/TikBox/.venv/bin/uvicorn`
(`deploy/tikbox.service:15-19`). It writes only under `/home/alex/TikBox/data`, which is
the one path re-opened read-write by the sandbox (`ReadWritePaths=`,
`deploy/tikbox.service:31`).

### Ingest

```bash
cd /home/alex/TikBox/ingest
npm install --no-audit --no-fund

sudo cp /home/alex/TikBox/deploy/tikbox-ingest.service /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable --now tikbox-ingest
```

The unit `Requires=tikbox.service` and is ordered `After=` it
(`deploy/tikbox-ingest.service:7-9`), so stopping the API stops ingest too. The daemon
appends `?token=` itself and exits non-zero if the token is missing
(`ingest/src/index.js:10-27`) — a crash-looping ingest service is almost always a missing
or mismatched token, not a code fault.

### Docker alternative

`docker-compose.yml` is the containerised form of the same two services. It publishes
`127.0.0.1:8980` and `127.0.0.1:8981` only; nginx on the host is still the way in. Do not
run it and the systemd units at the same time — both want port 8980.

---

## 6. OBS setup

Add each overlay you want as a **Browser** source. Everything is on the one public origin:
the page is served over HTTPS and its WebSocket is `wss://tikbox.therealalexv.com/ws`, same
origin, no extra port. Nothing has to be exposed on the LAN for OBS.

| Overlay | URL |
|---|---|
| HUD | `https://tikbox.therealalexv.com/overlays/hud` |
| Alerts | `https://tikbox.therealalexv.com/overlays/alerts` |
| Goals | `https://tikbox.therealalexv.com/overlays/goals` |
| Timer | `https://tikbox.therealalexv.com/overlays/timer` |
| Throne | `https://tikbox.therealalexv.com/overlays/throne` |
| Auction | `https://tikbox.therealalexv.com/overlays/auction` |
| Wheel | `https://tikbox.therealalexv.com/overlays/wheel` |
| Giftbox | `https://tikbox.therealalexv.com/overlays/giftbox` |
| Fireworks | `https://tikbox.therealalexv.com/overlays/fireworks` |
| Fountains | `https://tikbox.therealalexv.com/overlays/fountains` |
| Event feed | `https://tikbox.therealalexv.com/overlays/eventfeed` |
| Rotator | `https://tikbox.therealalexv.com/overlays/rotator` |
| Song ticker | `https://tikbox.therealalexv.com/overlays/songticker` |

Every one of those is served by the API (`backend/app/routers/overlay.py:147-167`) and
requires no token. OBS's CEF browser source cannot attach an `Authorization` header, which
is why `/overlays/` and the WebSocket routes are open in the app and bypassed in nginx —
see the security-boundary comment at the top of the vhost.

Geometry:

- **9:16 canvas (vertical live)** — add the overlay at the full canvas size (1080×1920
  for a 1080p vertical stream) so percentage-positioned elements land where the CSS
  expects. Do not scale a 16:9 source into a 9:16 scene; the anchors drift.
- **16:9 canvas** — 1920×1080, full canvas. The overlays are transparent PNG-style
  layers, so a full-canvas source costs nothing visually.
- Set **Shutdown source when not visible** and **Refresh browser when scene becomes
  active** *off* for overlays that hold state (timer, goals, throne, rotator). They
  reconnect on their own (`overlay-client.js:66-69`); a refresh mid-segment resets them.

> **Never reload a wall or overlay browser source while on air.** A reload drops the
> WebSocket and the page repaints from empty state — on stream that is a visible flash of
> blank graphics, and for stateful overlays it loses the current timer/goal/rotation. If
> an overlay is stale, fix the cause (host reachability, backend health) and refresh
> between segments, not during one.

OBS control (scene switches, source visibility) goes through obs-websocket 5.x on
`ws://127.0.0.1:4455` (`backend/app/obs_client.py`, `TIKBOX_OBS_URL`). Enable the server
and set the password in OBS, then put the same password in `OBS_WEBSOCKET_PASSWORD`.

---

## 7. Stream Deck plugin deploy (gated)

`plugin/deploy.js` is a **dry run by default**. It refuses while Stream Deck is running,
because Stream Deck rewrites its profile on exit and would clobber the written page. It
backs up the profile before writing and verifies by reading the profile back from disk
(`plugin/deploy.js:1-17`).

Run this sequence exactly:

```bash
# 1. Quit Stream Deck completely (tray icon -> Quit, not just close the window).

# 2. Dry run: shows the plan, writes nothing.
cd /home/alex/TikBox/plugin
node deploy.js

# 3. Write for real.
node deploy.js --write

# 4. Put the admin token in the plugin config.
#    config.json is operator-local; never commit it.
cd com.alex.tikbox.sdPlugin
cp config.example.json config.json      # first install only
$EDITOR config.json                     # set "adminToken": "<TIKBOX_ADMIN_TOKEN>"

# 5. Relaunch Stream Deck.
```

The keys land in a **child page** reached from `Scenes 1`, cell `6,0`
(`plugin/deploy.js:28-35`). Press that cell to open the TikBox page. The parent and child
cells are verified against the profile on disk, so a half-write fails loudly instead of
leaving empty keys.

`config.json` keys that matter for the deploy (`config.example.json`):

```json
{
  "baseUrl": "http://127.0.0.1:8980",
  "adminToken": "",
  "sceneName": "Scenes 1"
}
```

If the plugin runs on the rig and the API is on the CT, set `baseUrl` to the URL the rig
can reach — `https://tikbox.therealalexv.com`. There is no separate LAN origin any more:
`127.0.0.1` is only correct when the plugin and the API share a host.

### Testing without touching the live profile

Set both sandbox variables. The app gate is then bypassed by design so a harness can
write into `/tmp` (`plugin/deploy.js:14-16`):

```bash
STREAMDECK_PROFILES_PATH=/tmp/opencode/sd-profiles \
STREAMDECK_PLUGINS_PATH=/tmp/opencode/sd-plugins \
node deploy.js --write
```

Both must be set. Setting only one leaves the gate armed.

---

## 8. Verification

Run these from the CT first, then from the rig.

### Health (unauthenticated)

```bash
curl -s http://127.0.0.1:8980/healthz
```

Expected:

```json
{"app":"TikBox","version":"1.0.0","protocol":1,"state":"running","uptime_s":12.3}
```

`uptime_s` is a float and changes on each call (`backend/app/routers/health.py:8-17`).

### Auth: 401 without the token, 200 with it

```bash
# No token -> 401
curl -s -o /dev/null -w '%{http_code}\n' \
  -X POST http://127.0.0.1:8980/api/overlay/wheel/spin
# 401

# With the admin token -> 200
TOKEN=$(grep '^TIKBOX_ADMIN_TOKEN=' /home/alex/TikBox/.env | cut -d= -f2-)
curl -s -o /dev/null -w '%{http_code}\n' \
  -H "Authorization: Bearer $TOKEN" \
  -X POST http://127.0.0.1:8980/api/overlay/wheel/spin
# 200
```

The gate is `require_admin` (`backend/app/auth.py:43-64`); the route is
`POST /api/overlay/wheel/spin` (`backend/app/routers/overlay.py:98`). Any mutating route
works the same way.

### Overlay page (unauthenticated)

```bash
curl -s -o /dev/null -w '%{http_code}\n' http://127.0.0.1:8980/overlays/hud
# 200
```

### Simulator event

```bash
curl -s -H "Authorization: Bearer $TOKEN" -H 'Content-Type: application/json' \
  -X POST http://127.0.0.1:8980/api/simulator/gift \
  -d '{"username":"DeployCheck","user_id":"deploy_check","gift_name":"Rose","combo_count":1}'
```

Expected: a `TikTokEvent` JSON object with `"event_type": "gift"` and a fresh `id`
(`backend/app/routers/simulator.py:129-132`). A HUD or alerts browser source connected to
`/ws` should react within a second. If the event is created but no overlay reacts, the
overlay's WebSocket is not connected — go to Section 9.

### Through the proxy

```bash
curl -s https://tikbox.therealalexv.com/healthz
curl -s -o /dev/null -w '%{http_code}\n' https://tikbox.therealalexv.com/overlays/hud
```

A `502` means nginx is up and uvicorn is not. A `521`/`525` means Cloudflare cannot reach
the origin (TLS or firewall), not an app fault.

### WebSocket contract

A `curl` probe that performs the upgrade handshake and proves the proxy passes it:

```bash
curl -i -N -H "Connection: Upgrade" -H "Upgrade: websocket" \
  -H "Sec-WebSocket-Version: 13" \
  -H "Sec-WebSocket-Key: $(openssl rand -base64 16)" \
  https://tikbox.therealalexv.com/events/ws
```

`101 Switching Protocols` proves the whole overlay path: TLS vhost up, `/events/ws`
routed, and the three upgrade headers (`Upgrade`, `Connection`, `Host`) reaching uvicorn.
Anything else is the failure to chase: `404` means the location block is missing, `400` or
`426` means the upgrade headers are being dropped, `502` means uvicorn is down. Overlays
use `/ws`; the same handshake applies to `/overlay/ws` and `/ingest`.

### Test suite

The venv is `/home/alex/TikBox/.venv` — **not** `backend/.venv`.

```bash
cd /home/alex/TikBox/backend
PYTHONPATH=. ../.venv/bin/pytest -q
```

Some integration tests connect to real apps (OBS, JockeyBox, ShockBox, ShutterBox) and are
skipped unless `TIKBOX_LIVE_TESTS=1` (`backend/tests/test_integrations.py:39-40`). A green
run on the CT with skips is the expected result.

```bash
# Only meaningful on the rig, with the apps running.
cd /home/alex/TikBox/backend
TIKBOX_LIVE_TESTS=1 PYTHONPATH=. ../.venv/bin/pytest -q
```

Do not report the suite as "passing" without saying which of those two you ran.

---

## 9. Troubleshooting

### Every control from the deck returns 401

The plugin has no admin token, or a stale one.

- Check `plugin/com.alex.tikbox.sdPlugin/config.json` → `adminToken`.
- Check the backend actually has `TIKBOX_ADMIN_TOKEN` in `/home/alex/TikBox/.env` and that
  `systemctl show tikbox -p Environment` reflects it.
- `journalctl -u tikbox | grep 'Admin auth'` shows `admin token not configured`, `missing
  token`, or `bad token` — the value itself is never logged.

### Ingest refuses to connect

Symptom: `tikbox-ingest` restarts every few seconds.

- Missing token → the process exits 1 immediately by design (`ingest/src/index.js:11-20`).
- Mismatched token → backend logs `Ingest auth rejected: bad token` and closes the
  handshake with `1008` before `accept()` (`backend/app/main.py:137-141`).
- Wrong URL → check `TIKBOX_BACKEND_INGEST_WS`; the default is
  `ws://127.0.0.1:8980/ingest`.

Compare the two values explicitly:

```bash
grep '^TIKBOX_INGEST_TOKEN=' /home/alex/TikBox/.env
systemctl show tikbox-ingest -p Environment
```

### Overlays are blank

An overlay can only be blank in three ways now. Each looks different:

1. **The vhost is not serving `/overlays/`.** Every overlay URL returns `404`/`502`, or the
   overlay hub `/overlays` lists nothing. Check from the rig:
   `curl -s -o /dev/null -w '%{http_code}\n' https://tikbox.therealalexv.com/overlays/hud`
   — anything but `200` and the problem is nginx or the app, not the overlay. A `404` for
   one widget means the name is not in `OVERLAY_WIDGETS`
   (`backend/app/routers/overlay.py:157-158`); a `502` means uvicorn is down.
2. **The proxy is not passing the WebSocket upgrade.** The page loads and renders, but the
   DevTools console shows the socket failing — normally `400`/`502` on the handshake, or
   "WebSocket connection to 'wss://…/ws' failed". Prove the contract from the rig with the
   `curl` upgrade probe in Section 8; if that does not return `101`, one of the three
   upgrade headers in the `/ws` location is missing or the `map $http_upgrade` block was
   dropped.
3. **The backend is down.** The page renders its static shell and reconnects forever (the
   console logs "WebSocket closed. Reconnecting in 3000ms…" every three seconds) while
   `/healthz` fails. That is the app, not the overlay or the proxy: `curl` `/healthz` on
   the CT tells you which side is dead.

### OBS actions do nothing

- obs-websocket is disabled, on a different port, or using a different password.
- In OBS: Tools → WebSocket Server Settings → Enable, port `4455`, set/show password.
- Put the same password in `.env` as `OBS_WEBSOCKET_PASSWORD` and restart `tikbox`.
- The client logs `ObsAuthError` for a wrong password and `ObsUnavailable` when nothing
  answers (`backend/app/obs_client.py:42-54`).

JockeyBox, ShockBox and ShutterBox failures look the same way but are separate: check
their own logs and the token/port variables in Section 5. None of them can prevent the
API from starting.

### `bind() to 0.0.0.0:80 failed (13: Permission denied)`

That is the harness running nginx unprivileged, not a config error. `nginx -t` parses
without binding, so validation succeeds regardless.

---

## Appendix A — what the previous revision got wrong

| Old claim | Reality | Source |
|---|---|---|
| nginx on `web01` proxies to `10.100.0.12:8980` | API binds `127.0.0.1`; nginx must run on the CT | `package.json:7` |
| Ports 8980, 8981, 8982 are three listeners | One uvicorn on 8980 serves HTTP and every WS route; 8981/8982 are never bound | `backend/app/config.py:8-10`, `backend/app/main.py:99-128` |
| No authentication | Bearer admin token + ingest token, both fail closed | `backend/app/auth.py`, `backend/app/main.py:137-141` |
| `backend/.venv` | `/home/alex/TikBox/.venv` | `deploy/tikbox.service:19` |
| `pytest backend/tests` from the repo root | `cd backend && PYTHONPATH=. ../.venv/bin/pytest -q` | `pytest.ini`, `backend/tests/conftest.py` |
| Overlays at `http://localhost:8982` | Overlays at `:8980/overlays/<name>`; the client derives `wss://<page-host>/ws` from `window.location` | `overlay-client.js`, `overlay.py:147-167` |
| Integrations are stubs / unspecified | OBS `:4455`, JockeyBox `:17890`+probe, ShockBox `:8972`, ShutterBox pipe/`47821`/`47822` | `backend/app/config.py:61-90`, `backend/app/livebox/` |
| Plugin install is "copy the folder" | Gated `deploy.js`: quit → dry run → `--write` → set token → relaunch | `plugin/deploy.js:1-17` |

### Not verified / open

- The exact Cloudflare → origin path beyond the `CNAME → hq.vaninollc.com` convention
  (whether the ingress terminates TLS before the CT) depends on estate config not in this
  repo.
- No `vaninollc-deploy` repository exists on this host; the DNS/NetBox conventions above
  are taken from the estate rules as given, not read from a file.
- `TIKBOX_SHUTTERBOX_*` defaults are Windows surfaces; the ShutterBox app source is not in
  this repo, so its contract is documented from
  `backend/app/livebox/shutterbox_client.py:1-17`.
