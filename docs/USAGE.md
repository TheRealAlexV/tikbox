# TikBox — Operator's Manual

This is the document to have open while streaming. Every path, port, route and
event name below was read from the source in this repository; where a claim is
not obvious, the proof is cited as `file:line`.

Deployment and provisioning of the box itself live in
[`deploy/DEPLOYMENT.md`](../deploy/DEPLOYMENT.md). This file is about using the
thing once it is running.

---

## 1. What TikBox does

TikBox holds a TikTok Live connection, turns the room's events (gifts, chat,
likes, follows, shares, subs) into a normalised event stream, and republishes
that stream over a WebSocket. A FastAPI backend persists the events in SQLite,
runs a points/gamification layer (leaderboards, auctions, throne, goals, wheel,
timers), and serves static OBS overlay pages that react to those WebSocket
frames. A Node daemon owns the TikTok socket; a Stream Deck plugin drives the
backend's mutating HTTP routes from hardware. Nothing in the system talks to
TikTok from the browser and nothing in the browser can change backend state.

---

## 2. URLs

Production host:

```
https://tikbox.therealalexv.com
```

Spell it with **two** "al": `therealalexv.com`. The one-"al" spelling
(`therealexv.com`) is not a registered zone; a vhost, certificate or `certbot
-d` argument built on it fails, and an overlay URL built on it resolves to
nothing. The warning is repeated in `deploy/DEPLOYMENT.md:262-263`.

| URL | What it is |
|---|---|
| `https://tikbox.therealalexv.com/` | The API root. JSON only; not a UI. |
| `https://tikbox.therealalexv.com/overlays/` | Index of all 13 overlay widgets, each with a preview link (`backend/app/routers/overlay.py:248-276`). |
| `https://tikbox.therealalexv.com/overlays/<name>` | One widget, e.g. `/overlays/timer`. |
| `https://tikbox.therealalexv.com/healthz` | Unauthenticated liveness JSON: `{"app":"TikBox","state":"running","uptime_s":...}` (`backend/app/routers/health.py:8-17`). |
| `https://tikbox.therealalexv.com/api/...` | Mutating API. Every write needs `Authorization: Bearer $TIKBOX_ADMIN_TOKEN`. Not meant for hand-browsing; `curl` is the tool. |
| `wss://tikbox.therealalexv.com/ws` | Event WebSocket. `/events/ws` and `/overlay/ws` are aliases on the same handler (`backend/app/main.py:96-99`). |

The box itself is CT 146 (`10.100.0.46`); public TLS terminates on web01
(`10.200.4.12`), which proxies to the CT. uvicorn binds `127.0.0.1:8980` only
(`deploy/tikbox.service:19`), so the public name is the only way in from the
rig.

---

## 3. First-run checklist

Work top to bottom; each step is one command or one press.

1. **Token present.** On the CT:
   ```bash
   sudo grep -c '^TIKBOX_ADMIN_TOKEN=.\+' /home/alex/TikBox/.env
   ```
   `1` means set. `0` means every mutating route returns 401 — the backend fails
   closed by design (`backend/app/auth.py:15-17`).
2. **Plugin token matches.** `plugin/com.alex.tikbox.sdPlugin/config.json` must
   carry the same value under `"adminToken"`. `baseUrl` must be the URL the rig
   can reach: `https://tikbox.therealalexv.com`.
3. **Services up.**
   ```bash
   systemctl is-active tikbox.service tikbox-ingest.service
   curl -fsS https://tikbox.therealalexv.com/healthz
   ```
4. **Ingest connected.** Press **Ingest Status** (page 1, cell `0,0`) or:
   ```bash
   curl -fsS -H "Authorization: Bearer $TIKBOX_ADMIN_TOKEN" \
     https://tikbox.therealalexv.com/api/ingest/status
   ```
   Look for a connected/live payload. This route is read-only and cannot start
   the daemon (`backend/app/routers/ingest.py:1-13`).
5. **An overlay renders.** Open
   `https://tikbox.therealalexv.com/overlays/timer` in a normal browser. If it
   draws, the HTTPS origin, the WebSocket upgrade and the TLS vhost all work.
6. **The deck reaches the API.** Press **Timer +60s** (`6,0`). The key shows
   `+60s` on success and a red alert on failure. A red alert on every key means
   step 1 or 2 is wrong.

---

## 4. The Stream Deck, key by key

The plugin is `com.alex.tikbox` (manifest name `TikBox Live Controller`), 43
actions. The keys live in a **folder key** on the `Scenes 1` profile at cell
`6,0`; pressing it opens child page one, **"TikBox"** (`plugin/deploy.js:28-30`,
`61-62`). Cell `8,2` moves between the two child pages, cell `8,3` leaves the
folder for `Scenes 1`.

Coordinates below are `column,row`. Page one holds 34 actions; page two holds 9
plus the two navigation keys.

Every key sends the admin bearer token. Every key also survives a plugin
restart: client-side toggles are persisted in the action's Settings
(`app.js:66-74`).

### 4.1 Ingest, TTS and alerts

| Cell | Key | Does | Route | Gotcha |
|---|---|---|---|---|
| `0,0` (p1) | **Ingest Status** | Reads the daemon's live state; turns green/`Live` when connected, alerts when down. | `GET /api/ingest/status` | Read-only on purpose. It cannot start or stop the daemon; that is `systemctl`. |
| `1,0` (p1) | **TTS Mute** | Mutes or unmutes speech. | `GET /api/v1/tts/mute`, then `POST` `{muted: <inverse>}` | Reads the persisted flag first. A second press unmutes; it never mutes twice. Title shows `Muted`/`Unmuted`. |
| `2,0` (p1) | **TTS Skip** | Drops the pending queue and skips the line being spoken. | `POST /api/v1/tts/skip` | Skips **and** clears; use **TTS Queue Clear** (`7,3`) if you only want the queue emptied. |
| `2,3` (p1) | **TTS Blacklist** | Turns the profanity filter on or off. | `GET/POST /api/v1/tts/blacklist/enabled` | Rules stay stored while off; this is the instant kill switch (`backend/app/tts_engine.py:126-129`). |
| `6,3` (p1) | **TTS Voice** | Sets the global default voice from `Settings.ttsVoice`. | `POST /api/v1/tts/voice` `{voice}` | Must be one of the 10 keys in `VOICES` (`tts_engine.py:543-554`), e.g. `piper_en`. An unknown voice is a 400 that names the allowed list. |
| `7,3` (p1) | **TTS Queue Clear** | Empties queued audio, leaves the current utterance alone. | `POST /api/v1/tts/queue/clear` | Difference from TTS Skip: this one does not cut the line in progress. |
| `1,0` (p2) | **Alerts Mute** | Mutes/unmutes the alert overlay's sounds. | `GET /api/alerts/state`, then `POST /api/alerts/mute` `{muted}` | Persisted in SQLite, so a restart does not silently unmute (`backend/app/routers/alerts.py:34-40`). |
| `2,0` (p2) | **Alerts Volume** | Sets alert volume 0-100 from `Settings.volume`. | `POST /api/alerts/volume` `{volume}` | Clamped to 0-100. An unconfigured key sends the full-volume default rather than failing. |
| `3,3` (p1) | **Alert Test** | Fires one alert of `Settings.alertType` (default `follow`). | `POST /api/alerts/test` `{alert_type}` | Fires the real alert path, not a separate fake one. |

### 4.2 Overlays

| Cell | Key | Does | Route | Gotcha |
|---|---|---|---|---|
| `4,0` (p1) | **Panic Clear** | Broadcasts `clear_overlays`; every widget drops its animation. | `POST /api/overlay/clear` | Use when something is stuck on screen. State on the server is untouched. |
| `7,2` (p1) | **Overlays Show/Hide** | Toggles all overlays' visibility flag. | `GET /api/overlay/visibility`, then `POST` `{visible: <inverse>}` | It posts the **inverse of the stored value**, and the response is authoritative. States: 0 = Showing, 1 = Hidden. |
| `7,1` (p1) | **Rotator Next** | Advances the rotator widget to its next message. | `POST /api/overlay/rotator/next` | Broadcast only; no stored index. |
| `7,0` (p2) | **Rotator Pause** | Pauses or resumes rotation. | `POST /api/overlay/rotator/pause` `{paused}` | Sends `paused=true` when the key was **not** paused; the key keeps its own state. |
| `3,0` (p2) | **Event Feed Clear** | Clears the feed's list. | `POST /api/overlay/eventfeed/clear` | Broadcast `eventfeed_clear`. History in SQLite is untouched. |
| `4,0` (p2) | **Event Feed Pause** | Stops/starts new entries appearing. | `POST /api/overlay/eventfeed/pause` `{paused}` | Inverted from the key state, same pattern as Rotator Pause. Title `Feed Off`/`Feed On`. |
| `1,1` (p1) | **Throne Reset** | Clears the throne. | `POST /api/overlay/throne/reset` | Overlay only; it does not revoke stored points. |
| `3,1` (p1) | **Auction Overlay** | Toggles the auction board. | `POST /api/overlay/auction/toggle` `{action: "show"\|"hide"}` | There is no server-side visibility state, so the key sends an **explicit** `show`/`hide` derived from its own state. A lost response cannot leave the icon inverted. |
| `5,0` (p2) | **Auction Close** | Closes the auction and posts the result. | `POST /api/actions/auction/close` | Ends it; see §6.3 for the full sequence. |
| `0,3` (p1) | **Auction Cancel** | Cancels without settling. | `POST /api/actions/auction/cancel` | Different from Close: no winner is posted. |

### 4.3 Songs (JockeyBox)

| Cell | Key | Does | Route | Gotcha |
|---|---|---|---|---|
| `8,0` (p1) | **Song Skip** | Marks the playing request `played` and tells JockeyBox to stop. | `POST /api/jockeybox/skip` | JockeyBox has no skip route; "skip" means stop-all (`backend/app/routers/jockeybox.py:14-24`). |
| `0,1` (p1) | **Song Pause** | Pauses/resumes JockeyBox transport A. | `POST /api/jockeybox/toggle-pause` | Forwards `playpause` to JockeyBox; the local queue is still the record. |

There is no queue key on the deck. The queue is `GET /api/jockeybox/queue`;
adding a request is `POST /api/jockeybox/request` and changing a request's
status is `POST /api/jockeybox/{song_id}/status`.

If JockeyBox is unreachable, the key reports `forwarded: false` and still
succeeds locally — see §8.5.

### 4.4 Auction

| Cell | Key | Does | Route | Gotcha |
|---|---|---|---|---|
| `4,1` (p1) | **Auction Start** | Opens an auction from `Settings` (item, duration, min bid, increment). | `POST /api/actions/auction/start` | Defaults: item `TikBox Auction`, 120 s, min bid 10, increment 10. |
| `5,3` (p1) | **Auction +30s** | Extends the running auction. | `POST /api/actions/auction/extend` `{seconds}` | Default 30 s from `Settings.auctionExtendSeconds`. |
| `5,0` (p2) | **Auction Close** | Settles and announces the winner. | `POST /api/actions/auction/close` | — |
| `0,3` (p1) | **Auction Cancel** | Aborts the auction. | `POST /api/actions/auction/cancel` | No winner, no settle. |

Bids are not on the deck by default: `POST /api/actions/auction/bid`
`{user_id, username, amount}`. A rejected bid is a 400 with the reason in
`detail` (`actions.py:88-89`).

### 4.5 Throne

| Cell | Key | Does | Route | Gotcha |
|---|---|---|---|---|
| `2,1` (p1) | **Throne Claim** | Crowns a viewer from `Settings` (user id, username, diamonds). | `POST /api/actions/throne/claim` | Claim requires a diamond figure; it is a score, not a purchase. |
| `1,1` (p1) | **Throne Reset** | Clears the throne overlay. | `POST /api/overlay/throne/reset` | — |
| `1,3` (p1) | **Throne Crown** | Crowns without a diamond figure. | `POST /api/actions/throne/crown` | Sits below Throne Reset; the difference from Throne Claim is the missing diamond score. |

### 4.6 Points and goals

| Cell | Key | Does | Route | Gotcha |
|---|---|---|---|---|
| `0,2` (p1) | **Points Top-Up** | Adjusts the configured viewer's balance. | `POST /api/points/{user_id}/adjust` `{points_delta, reason}` | `user_id` comes from `Settings.userId` (default `operator`); `points_delta` default 100. |
| `8,1` (p1) | **Goal +1** | Adds progress to `Settings.goalKey`. | `POST /api/actions/goals/update` `{goal_key, increment}` | Known keys: `like_goal`, `gift_goal`, `follow_goal`, `heart_me`; an unknown key is created with target 100 (`backend/app/gamification.py:462-466`). |
| `4,3` (p1) | **Goal Reset** | Zeroes one goal or all of them. | `POST /api/actions/goals/reset` `{kind}` | `Settings.goalResetKind`: `gift`, `like`, `follow`, `heartme`, or `all` (default). |
| `0,3` (p2) | **Season Reset** | Wipes **every** balance. | `POST /api/points/season/reset` `{confirm: true}` | Arms on the first press, fires only on a second press within **2 s** (`app.js:44`, `656-674`). There is no undo. |

### 4.7 Simulation

Simulated events go through the same bus and stores as real ones, so you can
rehearse an auction or an alert stack with an empty room.

| Cell | Key | Does | Route |
|---|---|---|---|
| `3,0` (p1) | **Simulate Burst** | Fires `Settings.count` events of `Settings.preset` (default `gift_combo`) at `Settings.intervalMs`. | `POST /api/simulator/events/batch` |
| `1,2` (p1) | **Sim Gift** | Fires one gift (`giftName`, `comboCount`). | `POST /api/simulator/gift` |
| `2,2` (p1) | **Sim Follow** | Fires one follow. | `POST /api/simulator/follow` |
| `3,2` (p1) | **Sim Like** | Fires likes (`likeCount`). | `POST /api/simulator/like` |
| `4,2` (p1) | **Sim Chat** | Fires one chat line (`comment`, default `!points`). | `POST /api/simulator/chat` |
| `0,0` (p2) | **Sim Clear** | Deletes simulated events from the store (admin token only). | `POST /api/simulator/events/clear` |

### 4.8 Scenes, webhooks, Home Assistant

| Cell | Key | Does | Route | Gotcha |
|---|---|---|---|---|
| `5,2` (p1) | **Scene Switch** | Asks OBS to switch to `Settings.sceneName`. | `POST /api/actions/trigger` `{action_type:"obs_scene", ...}` | Needs OBS WebSocket reachable from the CT; see §8.4. |
| `6,2` (p1) | **Webhook Fire** | Posts to `Settings.url`. | `POST /api/actions/trigger` `{action_type:"webhook", ...}` | No URL configured = key shows `No URL`, nothing sent. The host must be on `TIKBOX_WEBHOOK_ALLOW_HOSTS`. |
| `5,1` (p1) | **Smart Plug** | Toggles `Settings.smartplugEntity` (default `switch.stream_plug`). | `POST /api/homeassistant/call_service` | Not `toggle`; the handler builds the service call from domain + service. |
| `6,1` (p1) | **HA Service** | Calls a configured HA service (`haDomain`, `haService`, `haEntity`). | `POST /api/homeassistant/call_service` | Returns HA's own status. 503 means **HA is not configured**, not broken — see §8.6. |

---

## 5. Overlays in OBS

Each widget is a **Browser Source**. Add it with:

- URL: `https://tikbox.therealalexv.com/overlays/<name>`
- Width/height: the recommendation in the table (the CSS is fixed-width for
  most widgets; a bigger source just centres the same card).
- "Shutdown source when not visible" off, "Refresh browser when scene becomes
  active" off. A reload re-derives the socket and re-subscribes.

The widgets work over HTTPS with **no configuration**: each one builds its
socket URL from the page's own origin — `https` becomes `wss`, `http` becomes
`ws`, and the page's port is kept (`frontend/overlays/overlay-client.js:23-43`).
That means an overlay loaded from the public name connects to
`wss://tikbox.therealalexv.com/ws` automatically, and one loaded from
`http://127.0.0.1:8980/overlays/timer` connects to `ws://127.0.0.1:8980/ws`.
There is no overlay-side host setting to get wrong.

**They are unauthenticated on purpose.** OBS's CEF browser source cannot attach
an `Authorization` header, so `/overlays/*` and the browser-source audio route
are open (`backend/app/auth.py:19-26`). What that implies: anyone who knows the
URL can *view* a widget; nobody can *change* anything through it. Every
mutating route still demands the bearer token. Do not "fix" this by adding a
header to an overlay route — it blanks the source.

| Widget | Recommended source size | Drawn by these WS events |
|---|---|---|
| `alerts` | 480 × 220 | `gift`, `follow`, `subscribe`, `share`, `alerts_mute`, `alerts_volume`, `clear_overlays` |
| `auction` | 380 × 340 | `auction_toggle`, `auction_extend`, `auction_settle`, `auction_cancel`, `gift` |
| `eventfeed` | 360 × 480 | `gift`, `follow`, `subscribe`, `share`, `points_season_reset`, `eventfeed_clear`, `eventfeed_pause`, `clear_overlays` |
| `fireworks` | 1920 × 1080 (full canvas) | `gift`, `clear_overlays` |
| `fountains` | 1920 × 1080 (full canvas) | `gift`, `chat`, `like`, `clear_overlays` |
| `giftbox` | 240 × 280 | `gift` |
| `goals` | 420 × 220 | `gift`, `follow`, `like`, `goal_updated`, `goal_reset` |
| `hud` | 1920 × 1080 (16:9 or 9:16) | `like`, `clear_overlays` |
| `rotator` | 360 × 200 | `rotator_next`, `rotator_pause`, `gift` |
| `songticker` | 420 × 120 | `song_request_added`, `song_update` |
| `throne` | 320 × 300 | `throne_crown`, `throne_reset`, `gift` |
| `timer` | 320 × 140 | `timer_control`, `timer_extended`, `gift`, `subscribe` |
| `wheel` | 440 × 500 | `wheel_spin`, `wheel_reset`, `gift` |

The widget list is closed: only the 13 names above are routable; anything else
is a 404 (`backend/app/routers/overlay.py:201-215`). Static assets a widget
loads for itself (`.css`, `.js`, images, fonts) are served from the same
directory through a suffix allowlist, so a stray file is not published.

---

## 6. Day-to-day operations

### 6.1 Starting a stream

1. `systemctl is-active tikbox.service tikbox-ingest.service` — both `active`.
2. Open `https://tikbox.therealalexv.com/overlays/` and click through the two or
   three widgets you use. If one is blank, fix that now, not mid-gift.
3. Wait for the ingest daemon to see the room. It connects on its own at start
   and retries the TikTok session every **5 s** (`ingest/src/connector.js:20`,
   `207-226`). Press **Ingest Status**; `Live` is the green light.
4. Start your scene in OBS. Overlays keep their sockets across scene switches.
5. Press **Timer +60s** once as a smoke test.

The daemon is `Wants=`-ed by the API, not `Requires=`-ed: restarting the API
does **not** restart ingest (`deploy/tikbox-ingest.service:8-12`). Ingest
survives a backend restart and reconnects its socket every **3 s**
(`ingest/src/connector.js:52`) — but see §7-lite below: events during that
window are lost.

### 6.2 TTS and its blacklist

- **Mute/unmute**: **TTS Mute** (`1,0`). It reads the stored flag, so the title
  always matches reality.
- **Skip vs clear**: **TTS Skip** (`2,0`) cuts the current line and empties the
  queue. **TTS Queue Clear** (`7,3`) only empties the queue.
- **Voice**: **TTS Voice** (`6,3`) sets the **global default**; per-viewer
  voices go through `POST /api/v1/tts/settings/{unique_id}`.
- **Moderation**: **TTS Blacklist** (`2,3`) is the on/off switch. Rules are
  managed over HTTP: `GET /api/v1/tts/blacklist` to list,
  `POST /api/v1/tts/blacklist` to add
  (`{type: exact|wildcard|regex, pattern, action: skip|bleep|mask, exempt_roles,
  gift_threshold_exemption}`), and `DELETE /api/v1/tts/blacklist/{rule_id}` to
  remove one. Turning the filter off does not delete rules; turning it back on
  restores them immediately.
- The `/api/tts/*` paths are legacy aliases of `/api/v1/tts/*` and behave
  identically (`backend/app/routers/tts.py:20`).

### 6.3 Running an auction end to end

1. **Auction Overlay** (`3,1`) to `Showing`.
2. **Auction Start** (`4,1`). It opens with the configured item, 120 s and a
   minimum bid of 10 unless your Settings say otherwise.
3. Bids arrive via `POST /api/actions/auction/bid` (a bot or a panel; the deck
   has no bid key). Rejected bids are 400s and do not change the leader.
4. **Auction +30s** (`5,3`) when the bidding is close. There is no cap in the
   route; the timer just moves.
5. **Auction Close** (`5,0`, page 2) to settle and announce, or **Auction
   Cancel** (`0,3`, page 1) to abandon it.
6. Hide the board with **Auction Overlay** again.

`GET /api/actions/auction/status` is the live read if you need the current
leader without pressing anything.

### 6.4 Awarding the throne

**Throne Claim** (`2,1`) crowns `Settings.userId`/`username` with the configured
diamond score; **Throne Crown** (`1,3`) crowns without a diamond figure.
**Throne Reset** (`1,1`) clears the card. `GET /api/actions/throne/status`
shows who holds it.

### 6.5 Driving goals

**Goal +1** (`8,1`) adds `Settings.increment` to `Settings.goalKey`. The four
built-in bars are `like_goal`, `gift_goal`, `follow_goal` and `heart_me`.
**Goal Reset** (`4,3`) zeroes one kind (`gift`, `like`, `follow`, `heartme`) or
`all`. Progress also arrives from real events; the overlay listens for
`goal_updated` and `goal_reset`.

### 6.6 The wheel and the rotator

- **Wheel Spin** (`7,0`, page 1) picks a weighted slice server-side, broadcasts
  `wheel_spin`, and the overlay animates to the index it was told. The default
  slices are confetti, disco, airhorn, +500 points and a jumpscare
  (`backend/app/gamification.py:380-390`).
- **Wheel Reset** (`6,0`, page 2) clears the last result and the overlay's
  winner banner.
- **Rotator Next** (`7,1`) and **Rotator Pause** (`7,0`, page 2) control the
  message rotator. Pause is a key-state toggle; Next is stateless.

### 6.7 When something is stuck on screen

Press **Panic Clear** (`4,0`, page 1). It broadcasts `clear_overlays` and every
widget that renders animations drops them: fireworks, fountains, giftbox, the
event feed list, the alert box, the HUD. If an overlay is still wrong after
that, refresh the browser source in OBS; the page re-derives the socket and
re-subscribes on load. If the overlay is wrong *and* the deck is dead, the
backend is the suspect — `curl /healthz`, then `journalctl -u tikbox.service`.

### 6.8 What a backend restart costs

The ingest daemon holds the TikTok session and pushes into the backend's
`/ingest` socket. It has **no buffer and no replay**: if the backend socket is
down, `sendToBackend` silently drops the event
(`ingest/src/connector.js:59-67`). The daemon reconnects every 3 s
(`connector.js:52`), so a `systemctl restart tikbox.service` costs roughly the
restart time plus up to 3 s — a few gifts, a few chat lines, possibly a streak's
count. The TikTok session itself is untouched by a backend restart, so the room
does not drop. Plan restarts between beats, not during a gift train.

### 6.9 Where viewers come from (arrival sources)

Every member frame (a viewer entering the room) is forwarded by the daemon as
one `arrival` frame and stored in `stream_arrivals`. It is **not** an event: no
`events` row is written and nothing is broadcast on `/ws`, so arrival traffic
never appears in the event log or reaches an overlay.

Ask for a window with:

```
curl -s 'http://127.0.0.1:8980/api/events/arrivals?stream=<stream_id>&last=24h'
```

Each response reports `total`, `unique_users`, `by_source`, `by_client_type`,
`followers`, `hourly`, and two groupings:

- `recommended` — sources starting with `homepage_hot` (TikTok's own name for
  the For-You feed), and nothing else. `follow_recommend-*` is the
  recommendation surface reached from the Following tab, rendered as its own
  `Follow recommendation` row, so it is not folded into this rollup.
- `unlabelled` — entries whose `clientEnterSource` carried no label: absent on
  the wire (`null`) or the literal string `unknown`, which mean the same thing.
  No label is ever invented for them, and the `unknown` row still appears in
  `by_source` so the summary and the table agree.

`share` is the **share of observed entries, not of concurrent viewers**: it
says what fraction of the arrivals we saw came through that surface, never how
many people were watching. `unique_users` counts a viewer once per source, keyed
on `user_id` and on the username when the wire omitted the id.

The daemon's in-memory probe (`/api/ingest/status` → `member_probe`) still
exists and now also reports non-zero `distinct_users_by_source`; the database is
the durable copy a page or overlay should query.

### 6.10 Exporting the event log and the revenue report

Both are plain `GET` downloads with no auth, same as the pages that offer them.
Paste the address into a browser and the file lands in `~/Downloads`.

**Event log** — the same rows the log page is showing, because the export calls
the page's own filter parser and `WHERE` builder:

```
curl -s -OJ 'http://127.0.0.1:8980/api/events/export?stream=<stream_id>&last=24h&format=csv'
```

- Filters are exactly `/api/events`'s: `stream`, `event_type`, `user_id`, `user`,
  `q`, `gift`, `min_`/`max_diamonds`, `min_`/`max_repeat`, `min_`/`max_like`,
  `since`/`until`, `last`, `is_command`, `order`.
- `format` is one of `csv`, `json`, `xlsx`, `pdf`; anything else is a 400 that
  lists the four.
- `limit` defaults to 10,000 and is capped at 50,000. The response carries
  `X-Total-Count` and `X-Truncated` so a client can say so; the PDF caps at
  5,000 rows and prints a note on its last page when it had to stop early.
- CSV is UTF-8 **with a BOM** so Excel opens Chinese comments correctly; the
  columns are `timestamp_iso, timestamp_unix, stream_id, event_type, user_id,
  username, display_name, to_username, to_display_name, comment, gift_name,
  gift_count, diamond_count, diamonds_total, like_count, is_command,
  raw_source`.
- `gift_count` is the wire's `repeat_count` (the streak's running total), and
  `diamonds_total` is that frame's own diamond value — it is deliberately **not**
  `diamond_count × gift_count`, so a sum down the column equals the revenue
  total instead of billing a combo once per step.
- `raw_source` is `real` or `sim` (from `events.is_simulated`), the one origin
  marker exported. `raw_payload` is **never** exported: it holds the whole
  upstream frame, including ids and text nobody asked for.
- Filenames: `tikbox_<stream>_events_<yyyymmdd-HHMM>.<ext>` (`all` when no
  stream was given).

**Revenue** — what the gift frames in a window were worth:

```
curl -s 'http://127.0.0.1:8980/api/revenue?stream=<stream_id>&last=24h'
curl -s -OJ 'http://127.0.0.1:8980/api/revenue/export?stream=<stream_id>&last=24h&format=xlsx'
```

`/api/revenue` returns `totals` (`frames`, `diamonds`, `unique_gifters`,
`unique_gifts`, `est_payout_low/mid/high_usd`, `est_gift_cost_low/high_usd`,
`unknown_price_frames`, the three `usd_per_diamond_*` constants and the rate
labels verbatim), `by_gift` (`gift_limit`/`gift_offset`, default 20, max 200, plus
`by_gift_more`), `by_gifter` (`gifter_limit`/`gifter_offset`, default 25, max 100,
plus `by_gifter_more`), `by_day`, and `hourly` (both UTC). Ranges, never single
figures; cents are rounded per row, and a sub-cent estimate is returned as the
small number it is — the page decides how to print it. `unknown_price_frames`
counts gift frames with no usable price, which contribute 0 diamonds and are
named rather than quietly priced as free.

The export carries the same four blocks as sections (Totals, By gift, By gifter,
By day) in all four formats, with a `meta` sheet/object describing the window and
filters. Revenue exports ignore the pagination parameters on purpose: a download
is the whole window. `by gifter` is capped at 5,000 rows in a download.

**Who earned it (recipients).** In a guest box the diamond goes to the guest on
the box, not to the host, so `/api/revenue` also reports `by_recipient` (one row
per recipient: `to_username`, `to_display_name`, `entries`, `diamonds`, the three
payout estimates, `share_of_diamonds`; `recipient_limit`/`recipient_offset`,
default 25, max 100, with `by_recipient_more`). `totals.split` then splits the
window three ways — `to_host`, `to_guests`, `unknown_recipient` — and
`sum(by_recipient.diamonds) + unknown_recipient.diamonds` always equals
`totals.diamonds` exactly.

- `to_host` is only filled when the database names the stream's anchor
  (`streams.streamer_handle`) and a recipient matches it. When it does not,
  `split.host_unknown` is `true`, `to_host` stays at zero, `split.note` says why,
  and every named recipient is reported as a guest. Nothing is guessed into the
  host slot.
- A gift frame with no recipient recorded is **never** credited to its sender —
  that would pay the host for a guest's diamond. It goes to `unknown_recipient`
  (or, when the `to_user_id`/`to_username`/`to_display_name` columns are not in
  the table yet, the entire window does), and the payout columns of that bucket
  say what it is worth.
- `totals.metrics` carries the numbers a streamer asks for:
  `diamonds_per_gifter`, `diamonds_per_recipient`, `gifters_who_also_received`
  (the guest-swap pattern), `received_by_non_host_share`, and
  `top_recipient_share` (concentration: 1.0 when one recipient took everything).

The event export carries `to_username` and `to_display_name` beside the sender's
columns, and the revenue export has a `By recipient` section in all four formats.
Both are safe to read before the recipient columns exist: the code probes
`PRAGMA table_info(events)` and degrades to blank cells / an empty table rather
than failing.

Both endpoints share `/api/events/gifts`'s accounting: diamonds are summed once
per frame, never multiplied by the streak count.

**Who may download.** These are bulk copies of chat text and gift money, so they
sit behind the tenant boundary in `backend/app/scoping.py`:

- an **overlay key** is refused with 403 `{"detail": "overlay keys cannot read
  the event log"}` on all three routes, whatever stream it names and whether or
  not `TIKBOX_REQUIRE_SCOPE` is on — an overlay key reads overlays;
- a **code/streamer session** is narrowed to its own stream; asking for another
  stream is a 403, never a silent fallback to the caller's own;
- with no credential and `TIKBOX_REQUIRE_SCOPE=false`, nothing changes: the
  requested stream (or all streams) is exported, exactly as before. With the
  flag on, an uncredentialed request is a 401 `{"detail": "login required"}`.

**Turning enforcement on.** `TIKBOX_REQUIRE_SCOPE` covers HTTP reads (`/events`,
`/api/events*`, `/api/points*`, TTS audio) and `TIKBOX_WS_REQUIRE_SCOPE` covers live
`/ws` frames. Both ship `false`, and they stay that way until each stream's OBS
sources already carry a credential: set that stream's access code or mint its
overlay key, point the source at the `?k=` URL, confirm the overlay still updates,
and only then flip the flag for the whole box. Flipping first blanks or freezes the
overlays that are on air, because every existing source is cookieless, and sends
`/events` to `/stream/login`.

---

## 7. Configuration reference

All variables are read in `backend/app/config.py` unless marked *ingest*.
Secrets are marked **secret**; never paste a real one into a doc, a chat, a
journal excerpt or a commit — show `$TIKBOX_ADMIN_TOKEN`, never its value.

| Variable | Default | Purpose | Secret |
|---|---|---|---|
| `TIKBOX_HTTP_PORT` | `8980` | The only port that is actually bound. HTTP and every WebSocket route (`/ws`, `/events/ws`, `/overlay/ws`, `/ingest`) are on it (`main.py:96-99`). | no |
| `TIKBOX_DB_PATH` | `/home/alex/TikBox/data/tikbox.db` | SQLite file. The unit's only writable path. | no |
| `TIKBOX_ADMIN_TOKEN` | *(empty)* | Operator/Stream Deck bearer credential for every mutating route. Empty ⇒ fail closed, 401 everywhere (`auth.py:39-64`). | **secret** |
| `TIKBOX_INGEST_TOKEN` | *(empty)* | The Node daemon's `/ingest` handshake token. Must differ from the admin token; delivers ingest impersonation only. | **secret** |
| `TIKBOX_ENV` | `development` | Any non-`development`/`dev`/`test` value makes a missing token an ERROR at startup instead of a warning. Set `production`. | no |
| `TIKBOX_STREAMER_HANDLE` | `therealalexv` | TikTok handle the daemon follows. *ingest* reads it too (`connector.js:14`). | no |
| `TIKBOX_COMBO_DEBOUNCE_MS` | `2000` | How long a gift streak is held to merge combo events. | no |
| `TIKBOX_USD_PER_DIAMOND` | `0.005` | Payout estimate per diamond used by `/api/events/gifts`. **Not an official rate** — TikTok publishes none; this is the 2026 third-party consensus midpoint (half of a ~$0.01 coin), and the response says so. | no |
| `TIKBOX_USD_PER_DIAMOND_LOW` | `0.0025` | Lower bound of the same payout estimate. | no |
| `TIKBOX_USD_PER_DIAMOND_HIGH` | `0.0053` | Upper bound of the same payout estimate. | no |
| `EULER_API_KEY` | *(empty)* | EulerStream key for the TikTok connector. May be empty: the free Community tier covers the connect. Needed only for extended gift info and `sendChat`, which the daemon does not use (`connector.js:83-89`). | **secret** |
| `AUTH_BOT_LIVE_URL` | `https://authbotlive.therealalexv.com` | Base URL for viewer-token verification (`authbot_client.py`). | no |
| `TIKBOX_HA_URL` | `http://127.0.0.1:8123` | Home Assistant base URL. | no |
| `TIKBOX_HA_TOKEN` | *(empty)* | HA long-lived token. Empty ⇒ `/api/homeassistant/*` returns **503**, not a fake 200. | **secret** |
| `TIKBOX_SONG_TICKER` | `1` | `0` disables the song-ticker poller entirely. | no |
| `TIKBOX_JOCKEYBOX_URL` | `http://127.0.0.1:17890` | JockeyBox base URL. | no |
| `TIKBOX_JOCKEYBOX_TOKEN` | *(empty)* | JockeyBox bearer token. | **secret** |
| `TIKBOX_JOCKEYBOX_PORT_SCAN` | `10` | How many ports above 17890 discovery will try (17890 upward). | no |
| `TIKBOX_SHOCKBOX_URL` | `http://127.0.0.1:8972` | ShockBox base URL. | no |
| `TIKBOX_SHUTTERBOX_PIPE` | `\\.\pipe\ShutterBox.Control.v1` | ShutterBox named pipe. | no |
| `TIKBOX_SHUTTERBOX_WS_URL` | `ws://127.0.0.1:47821` | ShutterBox WS. | no |
| `TIKBOX_SHUTTERBOX_HTTP_URL` | `http://127.0.0.1:47822` | ShutterBox HTTP. | no |
| `TIKBOX_SHUTTERBOX_TOKEN` | *(empty)* | ShutterBox token. | **secret** |
| `TIKBOX_OBS_URL` | `ws://127.0.0.1:4455` | OBS WebSocket endpoint. | no |
| `OBS_WEBSOCKET_PASSWORD` | *(empty)* | OBS WebSocket password. | **secret** |
| `TIKBOX_WEBHOOK_ALLOW_HOSTS` | *(empty)* | Comma-separated allowlist for `webhook` actions. Empty means no host is allowed. | no |
| `TIKBOX_BACKEND_INGEST_WS` | `ws://127.0.0.1:8980/ingest` | *ingest only*. Where the daemon dials the backend (`ingest/src/index.js:27`). | no |

**Removed on purpose.** `TIKBOX_WS_PORT` (8981) and `TIKBOX_OVERLAY_PORT`
(8982) were declared in `config.py:9-10`, imported once, and **nothing binds
them** — no second listener, no vhost, no compose publish beyond a legacy
loopback alias. They have been removed from `.env.example` rather than kept as
decoration: a variable that does nothing is worse than an absent one. The
Stream Deck plugin and every overlay derive their socket URL from `baseUrl` /
the page origin and land on the `/events/ws` and `/ws` aliases of `8980`
anyway.

---

## 8. Troubleshooting

### 8.1 Every key returns 401

**Cause:** no admin token, or the plugin's token differs from the backend's.
**Check:**
```bash
sudo grep '^TIKBOX_ADMIN_TOKEN=' /home/alex/TikBox/.env | wc -l   # 1 expected
grep -c '"adminToken": *"[^"]' /home/alex/TikBox/plugin/com.alex.tikbox.sdPlugin/config.json
curl -s -o /dev/null -w '%{http_code}\n' -H "Authorization: Bearer $TIKBOX_ADMIN_TOKEN" \
  https://tikbox.therealalexv.com/api/ingest/status
```
A correct token gives 200; a wrong or missing one gives 401. The key title reads
`No token` or `Bad token` in that case (`app.js:265-276`). Fix the `.env` and
restart `tikbox.service`; fix `config.json` and restart Stream Deck.

### 8.2 Ingest shows disconnected

**Cause:** the daemon is down, crash-looping on a missing token, or the TikTok
room is offline.
**Check:**
```bash
systemctl status tikbox-ingest.service --no-pager
journalctl -u tikbox-ingest.service -n 50 --no-pager
```
Look for `FATAL` about a missing `TIKBOX_INGEST_TOKEN` (the daemon exits 1
without one) or repeated `Failed to connect to TikTok Live` lines every 5 s.
The backend side will say the handshake was refused if the token does not match.
`GET /api/ingest/status` is read-only; it cannot restart anything.

### 8.3 Overlay blank in OBS

**Cause, in order of likelihood:** wrong URL, a stale cached page, or the
WebSocket blocked. **Check:** open the exact URL in a normal browser first. If
it renders there but not in OBS, the OBS source has the old URL or a cached
failure — remove and re-add the source. If it is blank in the browser too, open
devtools and look at the `wss://` connection: a mixed-content block means the
page was loaded over `http` while the socket resolved to `wss`, which cannot
happen when the page itself came from the HTTPS name. A 404 means the widget
name is misspelled; only the 13 names in §5 exist.

### 8.4 OBS actions do nothing

**Cause:** the CT cannot reach OBS WebSocket (`ws://127.0.0.1:4455` by default,
which is only correct if OBS and the backend share a host).
**Check:** `journalctl -u tikbox.service -n 50` after pressing **Scene Switch**;
the error names the URL it tried. Point `TIKBOX_OBS_URL` at the rig's address
and `OBS_WEBSOCKET_PASSWORD` at OBS's configured password.

### 8.5 JockeyBox forwarding reports `forwarded: false`

**Cause:** JockeyBox is not running, not reachable, or answered too slowly. The
key still commits the local change (a skip is still a skip in the queue).
**Check:** the error body says what happened:
- `JockeyBox did not answer within 2s` — it is up but slow or wedged;
- a `JockeyBoxError` text naming the ports it tried, from **17890 upward** for
  `TIKBOX_JOCKEYBOX_PORT_SCAN` ports.

Fix the rig-side address (`TIKBOX_JOCKEYBOX_URL`) or start JockeyBox; no restart
is needed on the TikBox side, the next press rediscovers.

### 8.6 A 503 from Home Assistant

**Cause:** `TIKBOX_HA_TOKEN` is empty. This is the honest "not configured"
answer, not a fault (`backend/app/routers/homeassistant.py:34-35`). A 400 means
the domain/service/entity failed validation and was never forwarded; a 502/504
means HA itself was unreachable or silent. Set the token and restart, then the
Smart Plug and HA Service keys work without further changes.

### 8.7 A key does nothing and the title stays blank

**Cause:** the action is not one of the 43 the plugin implements, or the plugin
did not load.
**Check:** `journalctl` is not the place; Stream Deck logs it. The plugin logs
`no handler for action <uuid>` when this happens (`app.js:682-684`). Re-run
`node plugin/test_plugin.js` on the rig checkout: it fails if the manifest and
handlers ever drift apart.

---

## 9. Deploying an update

The CT is **not a git checkout**. It is a directory tree pushed over the
Proxmox transport; the repo lives elsewhere and `pct push` copies files in. Do
not `git pull` on CT 146 — there is no `.git` there to pull into, and if a copy
ever exists it is stale.

1. **Push** the changed files from pve01:
   ```bash
   pct push 146 /path/in/repo/backend/app ./app --recursive
   pct push 146 /path/in/repo/frontend/overlays ./overlays --recursive
   ```
   (Adjust the destination to `/home/alex/TikBox/...`; the unit's
   `WorkingDirectory` is `/home/alex/TikBox/backend`.)
2. **Ownership**: the unit runs as `alex:alex` with `ProtectHome=read-only`
   (`deploy/tikbox.service:13-14`, `30`). A pushed file owned by `root` is
   readable but a pushed *directory* that later needs writing is not; keep
   `/home/alex/TikBox/data` owned by `alex`.
3. **Restart only the API** if only Python or overlay files changed:
   ```bash
   sudo systemctl restart tikbox.service
   ```
   Ingest is `Wants=`-ed, not `Requires=`-ed (`deploy/tikbox-ingest.service:8-12`),
   so this restart no longer tears down the TikTok session. It still costs the
   3 s socket gap in §6.8.
4. **Restart ingest** only when `ingest/` changed:
   ```bash
   cd /home/alex/TikBox && npm install --no-audit --no-fund
   sudo systemctl restart tikbox-ingest.service
   ```
   Restarting ingest drops the TikTok room and re-dials it (5 s retry); warn the
   stream.
5. **Parity check** — prove the box matches HEAD before and after:
   ```bash
   # on the box
   cd /home/alex/TikBox && sha256sum backend/app/main.py \\
     backend/app/routers/*.py frontend/overlays/*.js frontend/overlays/*.html
   # on the repo
   sha256sum backend/app/main.py backend/app/routers/*.py \\
     frontend/overlays/*.js frontend/overlays/*.html
   ```
   Identical hashes mean the push landed. A difference on one file is a
   half-push; re-push that file rather than restarting again.
6. **Verify** after the restart: `curl -fsS .../healthz`, then press **Ingest
   Status** and **Timer +60s**. Those two keys cover the read path and the
   authenticated write path.

`plugin/deploy.js` is the Stream Deck side and has its own gate (dry run by
default, refuses while Stream Deck is running); see
[`deploy/DEPLOYMENT.md`](../deploy/DEPLOYMENT.md) §7.

---

## Appendix: routes this manual relies on

Read from `backend/app/routers/` on the date of writing. `auth` = requires
`Authorization: Bearer $TIKBOX_ADMIN_TOKEN`.

| Route | Method | auth | Used by |
|---|---|---|---|
| `/healthz` | GET | no | §2, §3 |
| `/api/ingest/status` | GET | yes | Ingest Status key |
| `/api/events` | GET | no | event log tail; filters: `stream`, `event_type`, `user_id`, `user`, `q`, `gift`, `min_`/`max_diamonds`, `min_`/`max_repeat`, `min_`/`max_like`, `since`/`until`, `last`, `is_command`, `order`, `limit`, `cursor` (next page in `X-Next-Cursor`) |
| `/api/events/stats` | GET | no | same filters minus `limit`/`cursor`/`order`; `total`, `by_type`, `by_gift`, like totals, `range`, `capped` |
| `/api/events/gifts` | GET | no | gift accounting over the same filters (plus `gifter_limit`/`gifter_offset`): `totals` with `diamonds`, a **payout range** and a **viewer gift-cost range** plus the constants used, `by_gift` (top 20 + `more`), paginated `by_gifter` and `by_gifter_total`. Every money figure is an estimate and carries its label. |
| `/api/overlay/visibility` | GET / POST | POST only | Overlays Show/Hide |
| `/api/events/arrivals` | GET | no | arrival sources (§6.9): filters `stream`, `since`/`until` (epoch s, `until` clamped to now) or `last` (`30m`…`7d`, default 24 h); returns `window`, `total`, `unique_users`, `by_source`, `by_client_type`, `followers`, `recommended`, `unlabelled`, `hourly`. `share` is of observed entries, not viewers. |
| `/api/events/export` | GET | no | the filtered event list as a file (§6.10): `format=csv\|json\|xlsx\|pdf`, every `/api/events` filter, `limit` default 10 000 / max 50 000; `X-Total-Count` and `X-Truncated` headers; no `raw_payload` ever. |
| `/api/revenue` | GET | no | revenue roll-up over gift frames (§6.10): `totals` (ranges + rate labels + `unknown_price_frames` + `split` host/guests/unknown + `metrics`), paginated `by_gift` / `by_gifter` / `by_recipient`, `by_day`, `hourly`. |
| `/api/revenue/export` | GET | no | the revenue report as a file (§6.10): Totals, By gift, By gifter, By recipient, By day in `csv\|json\|xlsx\|pdf`. |
| `/api/overlay/clear` | POST | yes | Panic Clear |
| `/api/overlay/rotator/next` | POST | yes | Rotator Next |
| `/api/overlay/rotator/pause` | POST | yes | Rotator Pause |
| `/api/overlay/throne/reset` | POST | yes | Throne Reset |
| `/api/overlay/timer/extend` | POST | yes | Timer Pause / Timer +60s |
| `/api/overlay/wheel/spin` | POST | yes | Wheel Spin |
| `/api/overlay/auction/toggle` | POST | yes | Auction Overlay |
| `/api/overlay/eventfeed/clear` | POST | yes | Event Feed Clear |
| `/api/overlay/eventfeed/pause` | POST | yes | Event Feed Pause |
| `/api/actions/trigger` | POST | yes | Scene Switch, Webhook Fire |
| `/api/actions/wheel/reset` | POST | yes | Wheel Reset |
| `/api/actions/auction/start` | POST | yes | Auction Start |
| `/api/actions/auction/extend` | POST | yes | Auction +30s |
| `/api/actions/auction/close` | POST | yes | Auction Close |
| `/api/actions/auction/cancel` | POST | yes | Auction Cancel |
| `/api/actions/auction/bid` | POST | yes | bids (§6.3) |
| `/api/actions/auction/status` | GET | no | auction read |
| `/api/actions/throne/claim` | POST | yes | Throne Claim |
| `/api/actions/throne/crown` | POST | yes | Throne Crown |
| `/api/actions/throne/status` | GET | no | throne read |
| `/api/actions/goals/update` | POST | yes | Goal +1 |
| `/api/actions/goals/reset` | POST | yes | Goal Reset |
| `/api/points/{user_id}/adjust` | POST | yes | Points Top-Up |
| `/api/points/season/reset` | POST | yes | Season Reset |
| `/api/points/leaderboard` | GET | no | leaderboard read |
| `/api/jockeybox/skip` | POST | yes | Song Skip |
| `/api/jockeybox/toggle-pause` | POST | yes | Song Pause |
| `/api/jockeybox/queue` | GET | no | queue read |
| `/api/jockeybox/request` | POST | yes | add a request |
| `/api/v1/tts/mute` | GET / POST | POST only | TTS Mute |
| `/api/v1/tts/skip` | POST | yes | TTS Skip |
| `/api/v1/tts/queue/clear` | POST | yes | TTS Queue Clear |
| `/api/v1/tts/voice` | POST | yes | TTS Voice |
| `/api/v1/tts/blacklist` | GET / POST | POST only | moderation rules |
| `/api/v1/tts/blacklist/{rule_id}` | DELETE | yes | remove a moderation rule |
| `/api/v1/tts/blacklist/enabled` | GET / POST | POST only | TTS Blacklist |
| `/api/v1/tts/settings/{unique_id}` | GET / POST | POST only | per-viewer voice |
| `/api/alerts/state` | GET | no | Alerts Mute |
| `/api/alerts/mute` | POST | yes | Alerts Mute |
| `/api/alerts/volume` | POST | yes | Alerts Volume |
| `/api/alerts/test` | POST | yes | Alert Test |
| `/api/homeassistant/call_service` | POST | yes | Smart Plug, HA Service |
| `/api/simulator/events/batch` | POST | yes | Simulate Burst |
| `/api/simulator/gift` / `chat` / `like` / `follow` / `subscribe` | POST | yes | Sim keys |
| `/api/simulator/events/clear` | POST | yes (admin only, not the simulator token) | Sim Clear |
| `/ws`, `/events/ws`, `/overlay/ws` | WS | no | every overlay |
| `/ingest` | WS | ingest token | the daemon |
