# TikBox — Deployment Runbook

TikBox is two processes and a static overlay directory:

- **`tikbox-api`** — one uvicorn worker (FastAPI) serving HTTP *and* every WebSocket
  route on a single port. Binds **`127.0.0.1`**, never a LAN address
  (`deploy/tikbox.service:19`).
- **`tikbox-ingest`** — a Node daemon that holds the TikTok Live connection and
  forwards normalized events into the API over `/ingest`.
- **overlays** — plain HTML/JS under `frontend/overlays/`, served by the API.

Everything else (`JockeyBox`, `ShockBox`, `ShutterBox`, OBS, Stream Deck) lives on the
Windows rig and is reached over the network by the API. The API is the only thing on
the CT.

| Item | Value | Verified in |
|---|---|---|
| Host | `pve01`, unprivileged LXC **CT 146** | `pct config 146` on pve01 |
| CT | hostname `tikbox`, **Ubuntu 24.04**, 4 cores / 4096 MB / 8 GB `ceph-ssd` | `pct config 146` |
| Internal IP | `10.100.0.46/22`, gw `10.100.0.1`, resolver `10.100.0.2` | `pct config 146` |
| Toolchain | Python **3.12.3**, Node **22.23.5** (NodeSource), nginx **1.24.0**, certbot **2.9.0** + `dns-cloudflare` | `python3 -V`, `node -v`, `nginx -v`, `certbot --version` on CT 146 |
| Public name | `tikbox.therealalexv.com` → CNAME `hq.vaninollc.com` → `173.70.82.56`, **proxied false** (grey cloud) | Cloudflare; `dig @1.1.1.1` returns the CNAME, not a Cloudflare A record |
| Internal name | same FQDN → CNAME `ingress-ex.vaninollc.com` → `10.200.4.12`, TTL 3600 | `dig @10.100.0.2`, `dig @10.100.0.1` |
| Public terminator | `web01` (CT 102, `10.200.4.12`): own LE cert, `proxy_pass https://10.100.0.46:443` | `/etc/nginx/sites-available/tikbox.therealalexv.com` on web01 |
| API port | `8980` (HTTP + all WS), bound `127.0.0.1` | `backend/app/config.py:8`, `deploy/tikbox.service:19` |
| `8981` | Declared in `config.py`, **not bound** by anything. The only thing that listens there is the compose file's loopback alias `127.0.0.1:8981 -> 8980` (`docker-compose.yml:48`); the bare-metal unit and the plugin both use `8980`. Absent from `.env.example` on purpose. | `backend/app/config.py:9`, `docker-compose.yml:48` |
| `8982` | Declared in `config.py`, **not bound** by anything and read by no code path. Removed from `.env.example`. | `backend/app/config.py:10` |
| SQLite | `/home/alex/TikBox/data/tikbox.db` | `backend/app/config.py:12` |
| venv | `/home/alex/TikBox/.venv` | `deploy/tikbox.service:19` |
| Service user | `alex` | `deploy/tikbox.service:13` |

> **The loopback bind is the security boundary.** `uvicorn` listens on `127.0.0.1:8980`
> only. Nothing reaches the API except a process on the CT — in practice, nginx. Do not
> "fix" a missing header by changing the bind to `0.0.0.0`; you would expose the
> unauthenticated overlay routes to the whole network.

---

## Read this first: two failures that look like something else

### Signing is free by default — the Business-plan line was a daemon bug

`EULER_API_KEY` may be empty on the live CT and ingest still connects. The WebSocket
connect (`/webcast/rooms/{room_id}/connect`) runs on Euler's free Community tier: no key,
no paid plan, 25 concurrent sockets, roughly 1.5K requests a day. One streamer needs one
socket.

Earlier revisions of this file claimed the Business plan was required and cited this line
as proof:

```text
[fetchWebcastSignatureFromEulerRoute] Failed to sign a request: This endpoint requires a
Business plan. Purchase one at https://www.eulerstream.com/pricing.. Retrying in 5s...
```

That claim was wrong and would cost the next operator $50/month for nothing. The line was
caused by a single daemon option, `enableExtendedGiftInfo: true`, which makes the library
fetch `webcast/gift/list/` through Euler's generic signer `/tiktok/sign_url` — that route
*is* plan-gated. The daemon no longer sets the option (library default is `false`). Gift
name, cost and icon still arrive, because the `legacy` build this daemon imports flattens
the gift message's own `giftDetails`. Evidence and library line numbers:
`docs/tiktok-signing.md`.

What actually needs the paid signature add-on: `enableExtendedGiftInfo` (via
`/tiktok/sign_url`) and `sendChat`. The daemon uses neither.

If a key is set it must reach v2.5.0 as `signApiKey` (or the `SIGN_API_KEY` env var). The
v1.x `clientParams.apiKey` option is silently ignored by v2.5.0; `enableWebsocketUpgrade`
and `requestPollingIntervalMs` are v1.x options and are dead as well.

**Gift names degrade honestly.** `giftDetails` is absent on some combo repeats, so the
daemon falls back to `Gift #<id>` (and `diamond_count: 0`) rather than sending a missing
key. The backend's `GiftEventData` requires `gift_name: str`, so a dropped key would lose
the whole event — no goal progress, no alert. Seeing `Gift #123` in an overlay is this
fallback, not a new bug: it means TikTok sent no gift details for that message.

### `tiktok-live-connector@2.5.0` is ESM — the class lives on `legacy`

The package is `"type": "module"` and its main entry exports protobuf types only, so a bare
`require('tiktok-live-connector')` yields something that is not the connection class:

```text
TypeError: WebcastPushConnection is not a constructor
    at TikTokConnector.initTikTokConnection (/home/alex/TikBox/ingest/src/connector.js:61:23)
    at TikTokConnector.start (/home/alex/TikBox/ingest/src/connector.js:20:10)
```

The import must be the `legacy` subpath — `require('tiktok-live-connector/legacy')`
(`ingest/src/connector.js:10`). Nothing fails until the daemon first runs, so a deploy looks
finished for hours before this shows up.

---

## 0. Prerequisites

### On the CT (`tikbox`, `10.100.0.46`)

- **Ubuntu 24.04 — not Debian 12.** Both units run the venv interpreter
  (`deploy/tikbox.service:19`), and that venv is Python **3.12**. Debian 12 ships Python 3.11
  and has no 3.12 in any repository, so a Debian 12 CT cannot start `tikbox.service`: the unit
  path resolves, the interpreter behind it does not exist. Ubuntu 24.04 ships Python 3.12.3,
  which is what CT 146 runs.
- Packages: `python3`, `python3-venv`, `nginx`, `certbot`,
  `python3-certbot-dns-cloudflare`, `git` optional.
- **Node 22 from NodeSource.** Ubuntu's own `nodejs` is 18; `tiktok-live-connector@2.5.0`
  declares `"engines": {"node": ">=20.0.0"}`. Install 22 explicitly:

  ```bash
  curl -fsSL https://deb.nodesource.com/setup_22.x | sudo -E bash -
  sudo apt-get install -y nodejs
  node -v    # v22.23.5
  ```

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
  **internal** (no Cloudflare record; the name resolves through BIND to an internal
  address). TikBox needs **both**: the public CNAME for the name, and an internal CNAME in
  `therealalexv.com` so LAN clients — the streaming rig included — can resolve it. Section 3
  covers both records.

---

## 1. Generate the two tokens

TikBox uses two credentials, and they must be **different values**:

| Variable | Who presents it | Where it travels |
|---|---|---|
| `TIKBOX_ADMIN_TOKEN` | Stream Deck plugin, operator, `curl` | `Authorization: Bearer <token>` header |
| `TIKBOX_INGEST_TOKEN` | the Node ingest daemon | `Authorization: Bearer <token>` header on the `/ingest` WebSocket upgrade |

Generate one value for each:

```bash
python3 -c "import secrets; print(secrets.token_urlsafe(32))"
python3 -c "import secrets; print(secrets.token_urlsafe(32))"
```

**Do not reuse one value for both.** The ingest token travels only in the
`Authorization: Bearer <token>` header of the `/ingest` handshake. The query-string
carrier was removed because uvicorn's access log wrote `/ingest?token=…` to journald on
every reconnect, which left the secret in the journal indefinitely; a header is not
logged. The admin token
grants every mutating route (`/api/actions/*`, `/api/points/*`, `/api/overlay/*` writes,
TTS control, JockeyBox control). A leaked overlay of the ingest token must never be a
leaked admin credential.

Where each value goes:

| File | Key | Read by |
|---|---|---|
| `/home/alex/TikBox/.env` | `TIKBOX_ADMIN_TOKEN` | `backend/app/config.py:25` |
| `/home/alex/TikBox/.env` | `TIKBOX_INGEST_TOKEN` | `backend/app/config.py:26` and `ingest/src/index.js:11` |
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
- **Dev tokens** — `POST /api/auth/verify` has a development fallback that accepts
  `tok_dev_*` and `dev-secret-token` as an admin login. It exists so a local checkout can
  log in without AuthBot, and it is opt-in: `TIKBOX_DEV_TOKENS=1` must be set explicitly
  *and* the box must not be production. The deployed CT sets `TIKBOX_ENV=production` and
  does not set `TIKBOX_DEV_TOKENS` at all, so both strings are refused there. Do not add
  `TIKBOX_DEV_TOKENS` to its `.env`: those tokens are in git history and are public.

---

## 2. Create the CT

The live CT is **146** on **pve01**. `112` is taken — it is `mcp-gateway` on pve04 — and
`10.100.0.12` is `intweb01` (CT 301), so neither value in older notes is reusable. Do not
copy an id or an address out of this document; **look one up**:

```bash
for n in pve01 pve02 pve03 pve04; do ssh $n pct list; done
```

Pick an id that is absent from every node's list, then create the CT from an Ubuntu 24.04
template (present on pve01 as `local:vztmpl/ubuntu-24.04-standard_24.04-2_amd64.tar.zst`):

```bash
pct create <free-id> local:vztmpl/ubuntu-24.04-standard_24.04-2_amd64.tar.zst \
  --hostname tikbox --cores 4 --memory 4096 --swap 512 \
  --rootfs ceph-ssd:8 --unprivileged 1 --features nesting=1,keyctl=1 \
  --net0 name=eth0,bridge=vmbr0,ip=<free-ip>/22,gw=10.100.0.1 \
  --nameserver 10.100.0.2 --searchdomain vaninollc.com --onboot 1
```

`deploy/provision-ct.sh` still defaults to `CTID=112`, `CT_IP=10.100.0.12` and a
**Debian 12** template (`deploy/provision-ct.sh:37,48,52`). Running it unmodified rebuilds the
wrong machine — the CT that cannot start the units. Either override before running
(`CTID=<free> CT_IP=<free>/22 TEMPLATE=local:vztmpl/ubuntu-24.04-standard_24.04-2_amd64.tar.zst
sudo -E ./provision-ct.sh --apply`) or run `pct create` by hand as above. The script itself
needs updating; that is tracked separately.

**The address must be verified free cluster-wide, not just pinged.** A stopped CT keeps its
static address and answers nothing, so a clean `ping` proves very little:

```bash
ping -c1 -W1 <free-ip> || echo "nothing answers"
grep -rn '<free-ip>' /etc/pve/nodes/*/lxc/*.conf      # run on any cluster node
```

Only an address that appears in no CT config and answers no ping is free. Then reserve it in
NetBox under the INFRA prefix `10.100.0.0/22` and record the CT against it. Skipping the
NetBox record breaks DNS review later, because every other `vaninollc-deploy` service looks
the address up there.

---

## 3. DNS: TikBox is a public service

**Decision: public.** `tikbox.therealalexv.com` gets an explicit Cloudflare
`CNAME → hq.vaninollc.com`, **proxied `false`** (grey cloud). Record id
`bd6014fc489172af2fab406eb6f5c0e1` in the `therealalexv.com` zone.

**Unproxied is not cosmetic.** web01 terminates TLS for this name with its own Let's
Encrypt certificate and proxies to the CT over TLS. With the orange cloud on, Cloudflare
would answer instead, terminate TLS with its own certificate, and the CT's certificate —
the one web01 verifies with `proxy_ssl_verify on` — would never be presented. Grey cloud
also keeps the ACME HTTP-01 path off the table, which is fine: both certificates are
DNS-01.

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

Add the public record in the `therealalexv.com` zone:

```text
tikbox.therealalexv.com   CNAME   hq.vaninollc.com   proxied=false
```

Then add the **internal** record in the same zone, which is what makes the name resolvable
on the LAN at all:

```text
tikbox.therealalexv.com   CNAME   ingress-ex.vaninollc.com   TTL 3600
```

Managed in NetBox (zone `therealalexv.com`, zid 49, no `unmanaged` tag) and pushed by
`notify-bind.py` to BIND on `10.100.0.2` and `10.100.0.36`. OPNsense Unbound on `10.100.0.1`
needs **no** change: it forwards that zone to BIND, so the record appears there for free.

### Why the internal record is not optional

Without it, LAN clients cannot resolve `tikbox.therealalexv.com` at all — the public record
is only visible to resolvers that reach Cloudflare, and an internal client asking an internal
resolver gets NXDOMAIN or an unrelated answer. The failure mode is cruel: the public URL is
healthy from a phone on mobile data and from `dig @1.1.1.1`, while every OBS browser source
on the streaming rig fails to connect. Overlay pages derive their `wss://` URL from
`window.location` (`frontend/overlays/overlay-client.js:21`), so a name that does not resolve
inside the LAN means a blank overlay, a reconnect loop, and no useful error in OBS — the page
simply never loads. Check the internal answer before blaming the overlay:

```bash
dig +short @10.100.0.2 tikbox.therealalexv.com     # expect ingress-ex.vaninollc.com. / 10.200.4.12
dig +short @10.100.0.1 tikbox.therealalexv.com     # same answer via Unbound forwarding
```

Both records point at the same name and the same web01 origin. There is no separate internal
hostname and no separate port: clients on either path reach `10.200.4.12:443`.

---

## 4. nginx and TLS

### The two hops

The name is served by **two** nginx instances. Both matter; forgetting either breaks the
deploy in a way that looks like an application bug.

1. **web01** (CT 102, `10.200.4.12`, VLAN 53) is the public terminator. Its vhost
   `/etc/nginx/sites-available/tikbox.therealalexv.com` holds web01's own Let's Encrypt
   certificate for the name (expires 2027-02-22) and proxies to the CT over **TLS**:
   `proxy_pass https://10.100.0.46:443`, verified with `proxy_ssl_verify on` against
   `/etc/ssl/certs/ca-certificates.crt`, `proxy_ssl_server_name on`, depth 3. The CT has no
   `:80` listener, so the internal hop is never downgraded to plain HTTP.
2. **CT 146** holds `/etc/nginx/sites-available/tikbox.therealalexv.com.conf` with its own
   Let's Encrypt certificate for the same name and `proxy_pass http://127.0.0.1:8980`
   (`upstream tikbox_api`). The app binds loopback; this is the only process that can reach
   it.

web01 must keep the same WebSocket locations as the CT, or overlays and ingest go dark one
hop earlier than expected: `/ws`, `/events/ws`, `/overlay/ws`, `/ingest` each need
`proxy_set_header Upgrade $http_upgrade`, `Connection $http_upgrade`, and
`proxy_http_version 1.1`. The audio path (`/api/tts/audio/`, `/api/v1/tts/audio/`) needs
`proxy_buffering off` on both hops, or playback stutters and the TTS stream arrives late.

**The web01 vhost must not be `default_server`.** That box serves 116 `server_name` entries;
the `default` site owns `default_server` on 80 and 443, so an unknown Host lands there, not
on TikBox. Never add `default_server` to this file to "make it work".

The repo keeps a verbatim copy of the live web01 file at
`deploy/nginx-web01-van.vaninollc.com.gated.conf`. Edit the live file, `nginx -t`, reload, then
copy it back over that path in the same commit — a copy that has drifted is worse than none.

**Two surfaces skip `auth_request` at the edge; the app polices both.** web01 puts
`auth_request /oauth2/auth` in front of everything, which is right for the operator API and
wrong for the two audiences who do not hold an estate Google account: a streamer logging in
through AuthBotLive, and a viewer logging in with the stream code. Those locations in the
tikbox vhost on web01 (the file is `/etc/nginx/sites-available/van.vaninollc.com.gated` — the
tikbox vhost lives inside it) proxy to `https://tikbox_ct` with **no** `auth_request`:

| location | why it is open | what polices it |
|---|---|---|
| `location = /stream` | renders the page or 302s to `/stream/login` | the app: cookie verify, else redirect |
| `location ^~ /stream/` | `/stream/login`, `/stream/callback`, `/stream/logout` | the app: single-use OAuth `state` |
| `location ^~ /api/my/` | the page's own reads | the app: `require_streamer`, 401/403 |
| `location = /events` | the log page; its users log in with the stream code or AuthBotLive | the app: 302 `/stream/login?next=/events` without a session |
| `location ^~ /api/events` | the page's own reads (`/stats`, `/gifts`, `/arrivals`, `/export`) | the app: `TIKBOX_EVENTS_REQUIRE_SESSION`, 401 |
| `location = /api/translate` | the page's translate button; reads no stream data | the app: rate limiter |
| `location ^~ /locales/` | the page's i18n JSON (`frontend/i18n.js`) | static files only; no stream data |

`/events/ws`, `/ws` and `/overlay/ws` were already sibling locations with no `auth_request`.
`/events/ws` is now refused by the backend unless a stream session is present; the shared
`/ws` stays open because keyless overlays and the Stream Deck use it.

Every one of these clears `X-Auth-Request-Email` and `X-Tikbox-Email` (`proxy_set_header ... ""`).
That is load-bearing, not tidiness: the CT mints an operator session from `X-Auth-Request-Email`,
so a skipped location that forwarded it would hand an anonymous caller the master key.

The event-log carve-out depends on **`TIKBOX_EVENTS_REQUIRE_SESSION=true`** in the CT's
`.env`; without it the app serves the log to anyone who reaches it and the edge is the only
gate. That switch is deliberately narrower than `TIKBOX_REQUIRE_SCOPE`, which also refuses
anonymous *overlay* reads (`/api/overlay/visibility`, leaderboard, TTS audio) and would break
keyless overlays. Deployment order is therefore: set the flag and restart `tikbox` first,
prove the app answers 401/302, and only then reload nginx.

Nothing else is on that list on purpose. `/settings`, `/control`, `/api/ingest/*`,
`/api/streams`, `/api/revenue*`, admin exports and every mutating route keep `auth_request`
*and* their bearer check. Do **not** add `skip_auth_route` to `/opt/oauth2-proxy/auth.cfg`
instead: that config serves 21 vhosts, so one entry there opens the path for every tenant on
the box.

### Install the CT vhost

```bash
sudo cp /home/alex/TikBox/deploy/nginx-tikbox.therealalexv.com.conf \
        /etc/nginx/sites-available/tikbox.therealalexv.com.conf
sudo ln -sf /etc/nginx/sites-available/tikbox.therealalexv.com.conf \
            /etc/nginx/sites-enabled/tikbox.therealalexv.com.conf
sudo nginx -t && sudo systemctl reload nginx
```

The file defines one server block and one origin:

1. `443` for `tikbox.therealalexv.com` — the operator API **and** the overlays. TLS is
   terminated here as well as at web01; auth is the app's Bearer check.

Overlay pages derive their WebSocket URL from `window.location`
(`frontend/overlays/overlay-client.js:21`), so an `https` page opens
`wss://tikbox.therealalexv.com/ws` — same origin, no extra port, and the same path through
both hops.

### Certificates

Two certificates exist for one name, both DNS-01, both renewed by the certbot timer: web01's
(public terminator, expires 2027-02-22) and the CT's. Check both:

```bash
openssl x509 -enddate -noout -in /etc/letsencrypt/live/tikbox.therealalexv.com/cert.pem   # on web01
openssl x509 -enddate -noout -in /etc/letsencrypt/live/tikbox.therealalexv.com/cert.pem   # on CT 146
```

Create the CT's certificate with the Cloudflare DNS plugin (Section 3 zone must exist or this
exits non-zero before any DNS write):

```bash
sudo certbot --dns-cloudflare \
  --dns-cloudflare-credentials /root/.secrets/cloudflare.ini \
  -d tikbox.therealalexv.com \
  --nginx
```

`-d` takes the double-"alex" spelling only. The certificate lands in
`/etc/letsencrypt/live/tikbox.therealalexv.com/`, which is the path both vhosts expect on
their own host.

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
(`backend/app/auth.py:53`): every mutating route returns `401 Authentication required`.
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

**`TIKBOX_BACKEND_INGEST_WS` must be set explicitly on a bare-metal deploy.** The value
shipped in `.env.example:68` is `ws://tikbox-api:8980/ingest` — `tikbox-api` is the
docker-compose service name, which does not resolve inside the CT. The daemon's fallback
default is `ws://127.0.0.1:8980/ingest` (`ingest/src/index.js:23-24`), but a copied
`.env` wins over the fallback, so set `ws://127.0.0.1:8980/ingest` in `/home/alex/TikBox/.env`
(that is what CT 146 runs). With the Docker hostname in place the daemon fails DNS resolution
on every retry and never attaches.

**`EULER_API_KEY` may stay empty.** The default connect path is free; see "Read this
first". If a key is set, pass it as `signApiKey` — not `clientParams.apiKey`, which v2.5.0
ignores.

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

`ingest/` is an npm workspace of the repo root (`package.json:13-15`), so dependencies
install into `/home/alex/TikBox/node_modules`, not `ingest/node_modules`. Run it from the
root:

```bash
cd /home/alex/TikBox
npm install --no-audit --no-fund          # resolves the ingest workspace too

sudo cp /home/alex/TikBox/deploy/tikbox-ingest.service /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable --now tikbox-ingest
```

The daemon **must** import the connection class from the `legacy` subpath —
`require('tiktok-live-connector/legacy')` (`ingest/src/connector.js:10`). `2.5.0` is
`"type": "module"` and its main entry exports protobuf types only, so the bare import throws
`TypeError: WebcastPushConnection is not a constructor` the first time the daemon runs. See
"Read this first".

All logging goes through `ingest/src/redact.js`; nothing else may touch `console` (a test
asserts it), so the ingest token cannot reach a log line from the daemon.

The unit uses `Wants=tikbox.service` and `After=tikbox.service`
(`deploy/tikbox-ingest.service:7-12`) — deliberately **not** `Requires=`. Stopping or
restarting the API therefore does **not** stop ingest: the daemon keeps its TikTok
session and reconnects its backend socket every 3 s (`ingest/src/connector.js:52`).
With `Requires=`, an API restart tore down this unit too and dropped a live TikTok room
mid-stream. The cost of `Wants=` is the opposite trade: events produced while the
backend socket is down are dropped, not buffered — the daemon has no replay
(`ingest/src/connector.js:59-67`). The daemon
sends the token in an `Authorization: Bearer` header on the upgrade and exits non-zero
if the token is missing
(`ingest/src/index.js:14-24`). A crash-looping ingest service is almost always a missing
or mismatched token, not a code fault. The query carrier is gone for the same reason it
was always risky: uvicorn's own access log recorded the `/ingest?token=…` request line
and wrote it to journald on every reconnect, so the secret outlived the connection in
the journal. The log now records `/ingest` with no credential in it, and the ingest
token still must never be reused as the admin token.

### Docker alternative

`docker-compose.yml` is the containerised form of the same two services. It publishes
`127.0.0.1:8980` and `127.0.0.1:8981` only; nginx on the host is still the way in. Do not
run it and the systemd units at the same time — both want port 8980.

---

## 6. OBS setup

Add each overlay you want as a **Browser** source. Everything is on the one public origin:
the page is served over HTTPS and its WebSocket is `wss://tikbox.therealalexv.com/ws`, same
origin, no extra port. Nothing has to be exposed on the LAN for OBS — but the rig must be able
to **resolve** `tikbox.therealalexv.com`, which is what the internal DNS record in Section 3
provides. On the rig, `nslookup tikbox.therealalexv.com` must return `ingress-ex.vaninollc.com`
/ `10.200.4.12`; if it returns a public address or nothing, fix DNS before touching OBS.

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

A `502` means nginx is up and uvicorn is not. A `521`/`525` means the edge cannot reach the
origin (TLS or firewall), not an app fault. Then prove the **internal** path separately,
because a healthy public URL says nothing about the LAN:

```bash
dig +short @10.100.0.2 tikbox.therealalexv.com   # ingress-ex.vaninollc.com. + 10.200.4.12
curl -s https://tikbox.therealalexv.com/healthz  # from the rig, not from the CT
```

A blank overlay on the rig with a green public URL is almost always the second command
failing to resolve, not an overlay bug (Section 3).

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

## 10. Deploying a new revision

The CT has been a real git checkout since 2026-11-24. `/home/alex/TikBox` tracks
`origin/main`, and `origin` is not a network remote: it is a **git bundle** at
`/home/alex/.tikbox-deploy/tikbox.bundle` (mode 600, owned by `alex`). The bundle is
the deploy channel — it carries the full history, so replacing one file moves the box
to any commit.

### Build and ship the bundle

On the workstation that holds the repo:

```bash
git bundle create /tmp/tikbox.bundle --all
git bundle verify /tmp/tikbox.bundle
sha256sum /tmp/tikbox.bundle
```

`pct push` resolves its source on pve01, not on the workstation, and **exits 0 when it
cannot open the source**. Copy to pve01 first, push from there, and hash at every hop:

```bash
scp /tmp/tikbox.bundle pve01:/tmp/tikbox.bundle
ssh pve01 'sha256sum /tmp/tikbox.bundle'          # must match the workstation hash
ssh pve01 'pct push 146 /tmp/tikbox.bundle /tmp/tikbox.bundle'
ssh pve01 'pct exec 146 -- sha256sum /tmp/tikbox.bundle'
```

Install over the durable copy — `/tmp` is wiped on reboot, so a bundle left there is
not a deploy:

```bash
ssh pve01 'pct exec 146 -- install -o alex -g alex -m 600 /tmp/tikbox.bundle /home/alex/.tikbox-deploy/tikbox.bundle'
```

### Apply it

```bash
cd /home/alex/TikBox
git fetch origin
bash deploy/preflight.sh        # required: refuses a dirty tree or a non-fast-forward
git merge --ff-only origin/main
git rev-parse HEAD        # the commit the box is now running
sudo install -m 0644 deploy/nftables-tikbox.conf /etc/nftables.conf
sudo systemctl restart tikbox tikbox-ingest
bash deploy/verify-deploy.sh
```

`preflight.sh` is a required step, not a courtesy: it is what turns "the box was
overwritten" into a refusal before anything is written. See
[Never `reset --hard` on the box](#never-reset---hard-on-the-box) for what it protects.

The `install` + `restart` pair is the firewall activation, not housekeeping: `tikbox.service`
loaded the ruleset as its last start step, so restarting it reloads `deploy/nftables-tikbox.conf`
into the live chain; the `install` keeps the file a reboot loads identical to it.
`verify-deploy.sh` last is the gate: a deploy that skipped either step does not pass it,
because step 10 fails when the ruleset is absent, when the live chain differs from the
file, or when `/etc/nftables.conf` differs from it.

A newer commit on the box implies a newer bundle: the objects come from the bundle, so
a stale bundle makes `fetch` a no-op, and `reset` a no-op with it. If `git rev-parse
HEAD` does not name the commit you meant to deploy, the bundle was not replaced.

**`git rev-parse HEAD` on the box is the authority on what is running.** Not the
workstation repo, not a manifest, not file mtimes.

### Never `reset --hard` on the box

`/home/alex/TikBox` is not a disposable checkout, and a deploy is not allowed to treat
it like one. Three kinds of state live only there:

- **Live config edited in place.** The port-80 plaintext overlay vhost, and
  `/etc/nftables.conf`, which is installed from `deploy/nftables-tikbox.conf` but is
  routinely hot-fixed during an incident. A hard reset rewrites the tracked copy to
  whatever the bundle says and the listener, the allowed sources, or both silently
  change back.
- **Uncommitted work.** Whatever a lane left staged, unstaged or half-typed. `reset
  --hard` discards the index and every tracked modification, with no copy anywhere and
  no prompt.
- **Commits made on the box** that never reached origin. `reset --hard origin/main`
  moves the branch past them; they survive only in the reflog, which is exactly the
  place nobody looks.

The deploy therefore *moves forward*; it never *overwrites*:

```bash
cd /home/alex/TikBox
git fetch origin
bash deploy/preflight.sh          # asserts HEAD is an ancestor of origin/main
git merge --ff-only origin/main   # the deploy command: refuses instead of losing work
```

`git merge --ff-only` is the whole point: when it cannot fast-forward it stops, prints
the divergence and changes nothing. `deploy/preflight.sh` refuses earlier and louder —
on a dirty tree, on a `reset --hard` that is still advertised as a deploy step in
`deploy/*.sh` or a fenced block of this document, and on a `HEAD` that is not an
ancestor of the target, listing the box-only commits and the differing files and
telling you to land them upstream first. `deploy/verify-deploy.sh` runs the same static
guard, so a tree that still documents a hard reset does not pass verification.

### The ingress firewall starts with the app

The rule an operator has to remember is the one that gets skipped, and this is not
hypothetical: `/etc/nftables.conf` once matched the repo byte for byte while no service
had loaded it, so the origin was reachable directly and only a manual `nft -f` closed
it. The ruleset is therefore loaded by the unit, not by a documented step:

- `deploy/tikbox.service` has `ExecStartPre=+/usr/sbin/nft -f .../deploy/nftables-tikbox.conf`.
  The `+` prefix runs that one step as root even though the service is `User=alex`,
  because nft needs `CAP_NET_ADMIN`. Every start, restart and crash-restart of the API
  reloads the ruleset from the deployed tree, atomically.
- A missing or invalid ruleset fails `tikbox.service`. The API stays down and the origin
  stays closed; it never comes up behind an empty chain. That is the deliberate trade:
  a visible outage instead of a silent hole.
- `Wants=`/`After=nftables.service` pulls in the boot-time loader and orders the API
  after it. `Wants=`, not `Requires=`: stopping the API must not take the firewall down.
- `deploy/verify-deploy.sh` step 10 compares the **loaded** input chain to
  `deploy/nftables-tikbox.conf` (comments, counter statistics, set ordering and nft's
  `ipv6-icmp` spelling normalised), so a rule added, removed or changed by hand is
  caught rather than just an absent table. It also asserts `/etc/nftables.conf` matches
  the shipped file, so a reboot cannot load a different ruleset.
- Run as `alex` the check cannot read the chain (`nft` needs root). It now reports
  `skip` with the reason instead of seven false failures; as root it asserts.

If the live chain is deliberately changed, change `deploy/nftables-tikbox.conf`, run
`sudo install -m 0644 deploy/nftables-tikbox.conf /etc/nftables.conf`, then
`sudo systemctl restart tikbox` and `bash deploy/verify-deploy.sh`.

### Two rules that keep it working

- **Never `git clean` here, in any form.** `node_modules/`, `.venv/`, `.env`,
  `data/tikbox.db` and the plugin's `config.json` are gitignored and live in this tree.
  `git clean -fdx` deletes the venv, the live database and both production tokens.
- **The deploy must leave the tree owned by `alex`.** `git reset --hard` rewrites
  tracked files in place and needs write access to every directory that holds one. A
  deploy that extracts as root (`pct push` + tar) creates new directories as `root`,
  and the next reset then dies with `Permission denied` on a path nobody touched.
  `deploy/verify-deploy.sh` step 8 asserts this and fails listing the offending paths;
  fix with `chown -R alex:alex /home/alex/TikBox`.

---

## Appendix A — what earlier revisions got wrong

| Old claim | Reality | Source |
|---|---|---|
| CT `112`, `10.100.0.12`, Debian 12 | CT **146** on pve01, `10.100.0.46/22`, **Ubuntu 24.04** — `112` is `mcp-gateway` on pve04, `.12` is `intweb01` (CT 301), and Debian 12 has no Python 3.12 for the units' venv | `pct config 146`; `python3 -V` → 3.12.3 |
| Node 18 is enough | Ubuntu's `nodejs` is 18; `tiktok-live-connector@2.5.0` declares `engines.node >= 20`. Node 22.23.5 comes from NodeSource | dependency package.json on CT 146, `node -v` |
| Public CNAME is proxied | `proxied=false`; web01 terminates TLS and the CT's cert must be presented and verified | Cloudflare record `bd6014fc489172af2fab406eb6f5c0e1`; `dig @1.1.1.1` shows the CNAME |
| nginx on `web01` proxies to `10.100.0.12:8980` | Two hops: web01 terminates TLS and proxies `https://10.100.0.46:443`; the CT's nginx proxies `127.0.0.1:8980` | web01 + CT vhosts, `deploy/tikbox.service:19` |
| A public name is all the DNS needed | LAN clients need the internal CNAME `→ ingress-ex.vaninollc.com` (`10.200.4.12`) or nothing resolves and every OBS source stays blank | `dig @10.100.0.2` and `@10.100.0.1` |
| Ports 8980, 8981, 8982 are three listeners | One uvicorn on 8980 serves HTTP and every WS route; 8981/8982 are never bound | `backend/app/config.py:8-10`, `backend/app/main.py:99-128` |
| No authentication | Bearer admin token + ingest token, both fail closed | `backend/app/auth.py:53`, `backend/app/main.py:137-141` |
| `backend/.venv` | `/home/alex/TikBox/.venv` | `deploy/tikbox.service:19` |
| `pytest backend/tests` from the repo root | `cd backend && PYTHONPATH=. ../.venv/bin/pytest -q` | `pytest.ini`, `backend/tests/conftest.py` |
| Overlays at `http://localhost:8982` | Overlays at `:8980/overlays/<name>`; the client derives `wss://<page-host>/ws` from `window.location` | `overlay-client.js:21`, `overlay.py:147-167` |
| Integrations are stubs / unspecified | OBS `:4455`, JockeyBox `:17890`+probe, ShockBox `:8972`, ShutterBox pipe/`47821`/`47822` | `backend/app/config.py:61-90`, `backend/app/livebox/` |
| Plugin install is "copy the folder" | Gated `deploy.js`: quit → dry run → `--write` → set token → relaunch | `plugin/deploy.js:1-17` |

### Not verified / open

- The exact Cloudflare → origin path is now known for this service (public CNAME is
  unproxied, ingress to origin is web01's own nginx on `10.200.4.12:443`). Other services in
  the estate may differ; check per service.
- No `vaninollc-deploy` repository exists on this host; the DNS/NetBox conventions above
  are taken from the estate rules as given, not read from a file.
- `deploy/provision-ct.sh` still ships the old defaults (id `112`, `10.100.0.12`, Debian 12
  template). The runbook works around it; the script itself needs a follow-up change.
- `TIKBOX_SHUTTERBOX_*` defaults are Windows surfaces; the ShutterBox app source is not in
  this repo, so its contract is documented from
  `backend/app/livebox/shutterbox_client.py:1-17`.
