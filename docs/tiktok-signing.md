# TikTok LIVE signing in `tiktok-live-connector` v2.5.0

Status: research note, 2026-11-24. Applies to `tiktok-live-connector@2.5.0` (installed at
`/home/alex/TikBox/node_modules/tiktok-live-connector`, ESM `dist` build) with
`tiktok-live-api-sdk@0.4.0-beta1`.

## Short answer

There is **no free, built-in, client-side signing route** in v2.5.0. All signing is delegated
to a single provider: **Euler Stream** (`https://api.eulerstream.com`). The daemon's current
failure is not the WebSocket connect itself (that part is free), it is the **generic request
signer** (`/tiktok/sign_url`), which is a **Business-plan feature**.

The daemon triggers it by passing `enableExtendedGiftInfo: true`. That option makes the
library fetch the room gift list from TikTok's own `webcast/gift/list/` endpoint *signed*
(`signRequest: true`), which requires the Business-gated `/tiktok/sign_url` route. The free
Community tier does **not** include `/tiktok/sign_url`.

Recommended route (free, no paid plan):

1. Remove `enableExtendedGiftInfo: true` (the library default is `false`). This is the one
   option that forces the Business-gated signer in this daemon's connect path.
2. If an Euler key is provided, pass it via the `signApiKey` option (or the `SIGN_API_KEY`
   env var), **not** `clientParams.apiKey`. The daemon currently passes
   `clientParams: { apiKey }`, which v2.5.0 ignores; the v2.5.0 option is `signApiKey`.
3. The WebSocket connection itself then uses Euler's free Community tier (no key needed, or
   a free key to raise the limits). No Business plan required.

## What v2.5.0 actually supports (from the installed source)

Every `*FromProvider` route in the `RouteConfig` map points at Euler Stream. There is no
second provider, no built-in X-Bogus/msToken signer, and no `signProvider` option.

`dist/lib-DWhiWLli.js`, `RouteConfig` (line ~1363):

| Route | Implementation | Euler endpoint (via SDK) | Free tier? |
|---|---|---|---|
| `fetchRoomGiftsFromProvider` | `fetchRoomGiftsFromEulerRoute` | premium gifts endpoint | no (premium) |
| `fetchRoomGiftGalleryFromProvider` | `fetchRoomGiftGalleryFromEulerRoute` | premium gift gallery | no (premium) |
| `fetchRoomIdFromProvider` | `fetchRoomIdFromEulerRoute` | `retrieveRoomId` | yes |
| `fetchRoomInfoFromProvider` | `fetchRoomInfoFromEulerRoute` | room info | yes |
| `fetchSignedWebSocketFromProvider` | `fetchSignedWebSocketFromEulerRoute` | `/webcast/rooms/{room_id}/connect` | **yes (Community)** |
| `fetchWebcastSignatureFromProvider` | `fetchWebcastSignatureFromEulerRoute` | `/tiktok/sign_url` (`signTikTokUrl`) | **no (Business + Signature add-on)** |
| `sendRoomChatFromProvider` | `sendRoomChatFromEulerRoute` | `sendRoomChat` | no (paid, cloud-managed) |

The generic signer is `apiClient.general.signTikTokUrl` → `POST /tiktok/sign_url`
(`tiktok-live-api-sdk/dist/index.js:1856-1858`). Its non-200 response is what produces the
log line:

```
[fetchWebcastSignatureFromEulerRoute] Failed to sign a request: This endpoint requires a Business plan
```

That message is assembled in `fetchWebcastSignatureFromEulerRoute` at
`dist/lib-DWhiWLli.js:992` (`SignatureMissingTokensError`, with the server's
`response.data.message` appended).

The WebSocket connect is `fetchSignedWebSocketFromEulerRoute` →
`/webcast/rooms/{room_id}/connect` (`tiktok-live-api-sdk/dist/index.js:5297`). It treats
`402` as `PremiumFeatureError` but otherwise runs on the Community tier (the README FAQ calls
it "free community rate limits").

### Configuration surface (all of it)

- `signApiKey` (constructor option) → writes `SignConfig.apiKey`. `dist/lib-DWhiWLli.js:1686`.
- `eulerApiInstance` (constructor option) → inject a pre-built `EulerStreamApiClient`; takes
  precedence over `signApiKey`.
- `SIGN_API_KEY` (env, read at module load) → `SignConfig.apiKey`.
- `SIGN_API_URL` (env, read at module load) → `SignConfig.basePath` (default
  `https://api.eulerstream.com`). `dist/lib-DWhiWLli.js:788-790`.
- `RouteConfig` (exported global) → swap any single route (self-host hook; see below).
- `SignConfig` (exported global) → mutate `basePath`/`apiKey` at runtime.

`clientParams`, `enableWebsocketUpgrade`, and `requestPollingIntervalMs` are **v1.x option
names and are ignored in v2.5.0**. The v2.5.0 constructor only reads `processInitialData`,
`fetchRoomInfoOnConnect`, `enableExtendedGiftInfo`, `authenticateWs`, `useMobile`,
`signApiKey`, `clientPresets`, `webConfigOverrides`, `session`, `eulerApiInstance`,
`webClientOptions`, `wsConfigOverrides`, `wsClientOptions` (`dist/lib-DWhiWLli.js:1678-1701`).

## What `EULER_API_KEY` gates

- It gates **only Euler traffic** — it is just an Euler Stream API key. It does not unlock a
  local signer or any non-Euler path.
- With **no key**: the library still connects (unauthenticated Euler rate limits apply). The
  SDK's rate-limit endpoint documents "unauthenticated limits if no key is provided"
  (`tiktok-live-api-sdk/dist/index.js:466-467`).
- With a **free-tier key**: raises the Community rate limits for the endpoints the Community
  tier includes (WebSocket connect, room id/info). It does **not** unlock `/tiktok/sign_url`
  or the premium gift endpoints.
- In this daemon the key is currently **not even reaching Euler**, because it is passed as
  `clientParams.apiKey` (v1.x) instead of `signApiKey`.

## Routes that work without paid infrastructure

1. **Euler free Community tier — the WebSocket connect.** This is the one that matters for
   ingesting chat/gift/like/viewer events. Free: 25 concurrent WebSockets, ~1.5K
   requests/day (the EulerStream GitHub README quotes 2,500/day; the current pricing page
   says 1.5K), 100 rooms/day, 5 webhook alerts. No key required. **Officially the intended
   free path.**
2. **Self-host via `RouteConfig` / `SIGN_API_URL`.** Since v2.3.0-beta1 the routes are
   swappable ("Decoupled Euler Stream fully… run the library without Euler by swapping out
   routes via `RouteConfig`"). You can point `SIGN_API_URL` at your own server, or replace
   `RouteConfig.fetchSignedWebSocketFromProvider` with your own signer. But the server must
   speak the **Euler Stream API protocol** (`EulerStreamApiClient`), and you must implement
   the actual TikTok signature computation (X-Bogus/msToken/X-Gnarly/`webmssdk`), which is
   the hard part. Community-maintained, not officially supported. The well-known self-hosted
   signer (`isaackogan/TikTok-Signature`) targets the **Python** `TikTokLive` ecosystem and
   is not a drop-in for the Node v2.5.0 Euler client.
3. **Cookie/session (`authenticateWs` + `session`).** Does **not** bypass signing: the signed
   URL is still fetched from Euler; the session only authenticates the resulting WebSocket.
   Not a free path; it forwards your login cookies to a third party (README calls this out
   explicitly).

## What changed across versions

- **v1.x** — client-side signing built in (X-Bogus), plus `signProvider` /
  `signProviderOptions` (added v1.1.9) to point at any third-party signer. This is the era
  the daemon's option names (`clientParams`, `enableWebsocketUpgrade`,
  `requestPollingIntervalMs`) come from.
- **v2.0** — rewrite; signing delegated to Euler Stream.
- **v2.3.0-beta1** — "Decoupled Euler Stream fully", routes swappable via global
  `RouteConfig`; v3 protobuf schema (30+ new events).
- **v2.5.0** — current. Uses `tiktok-live-api-sdk` (`EulerStreamApiClient`); authenticated
  session connect fixed; anonymous WebSocket strips session cookies.

Upgrading is **not** the fix here: v2.5.0 is the latest, and no newer version restores a
free built-in signer.

## Cost and terms

- **Free (Community)**: `$0`. Covers WebSocket connect (25 concurrent), room id/info. Does
  not cover `/tiktok/sign_url` or premium gift endpoints.
- **Paid**: Business from `$50/month`; the generic "TikTok Signature Access" (sign arbitrary
  TikTok URLs, decrypt X-Gnarly/X-Dynosaur) is an add-on shown on the pricing page, not part
  of the free or base Business tier. `/tiktok/sign_url` is the endpoint `enableExtendedGiftInfo`
  and `sendChat` require.
- **ToS risk**: the library and Euler are both unofficial reverse-engineering of TikTok's
  Webcast; TikTok can change the protocol without notice. Community free tier is
  rate-limited and may be throttled; the README routes "production, guaranteed-uptime"
  workloads to Euler's managed WebSocket API.

## Living within the free daily budget (implemented)

The free Community tier allows **1,500 sign requests/day**. That number, not the
WebSocket, is the thing that kills a daemon left running overnight.

Flat retry arithmetic, which is what the daemon used to do:

```
24h / 5s flat retry = 86,400 / 5 = 17,280 attempts per stream per day
1,500 / 17,280        = 0.087 day ≈ 2 hours
```

So two hours of retrying a room that is not live spent the whole day's allowance, and the
daemon then could not sign **anything**, including the room that later went live. The budget
is per day and does not refill because the process restarted.

What the daemon does now (`ingest/src/connector.js`):

| State | How it is recognised | Delay before the next attempt |
|---|---|---|
| first failures, unknown cause | anything else | 15s, 30s, 60s, 120s |
| not live / room unavailable | `not live`, `offline`, `user_not_found`, … | same ladder, then 10 min forever |
| rate limited / 429 | status 429 or `rate limit` / `too many requests` | never faster than 15 min |
| bad credentials / signature | status 401/403 or `unauthorized` / `invalid api key` / `signature` | 1 h |
| budget refused | a window counter at zero, or a wait still running | waits exactly the time the budget names, **no outbound request**; reported as `budget_exhausted` only when a counter is at zero, else `waiting` |

A successful connect resets the ladder to 15s. Worst case for an offline room is
4 attempts + 144 ten-minute rechecks = **148 attempts/day**, about 10% of the free tier, which
leaves the budget for a stream that actually starts.

### The local attempt budget

- Three rolling windows (minute, hour, day) of outbound connect-attempt timestamps, counted
  **before** the connect is attempted, so a refused attempt costs no vendor request.
- Caps follow the credential, not a plan tier guessed in code: a **keyed** credential gets the
  Euler Community numbers **5/min, 60/h and 1,500/day**, while an anonymous, keyless one keeps
  the IP-scoped **3/min, 30/h and 100/day**. `TIKBOX_ATTEMPT_MINUTE_CAP`,
  `TIKBOX_ATTEMPT_HOUR_CAP` and `TIKBOX_ATTEMPT_CAP` override them; set them lower, never
  higher than the plan allows. The daemon reports the cap it enforced as `attempts_cap` in each
  status frame, and the settings page meters against that instead of its own constant.
- The counters are per credential (that is what the sign server limits), but a wait
  (`next_allowed_at`) is stored **per stream** inside the same file. A room that goes offline and
  defers its next try by an hour therefore no longer refuses another room on the same key before
  its first attempt. The one-connection-per-account lock is unchanged.
- A pre-migration file may still carry a top-level `next_allowed_at`. It is **ignored** on load:
  the file is account-scoped, so the value cannot be attributed to the stream that wrote it, and
  honouring it globally is exactly the starvation this per-stream split removes. The first
  attempt after the upgrade is therefore allowed once the counters permit it.
- Persisted to `data/ingest-attempts-<handle>.json` (`TIKBOX_ATTEMPT_BUDGET_PATH` overrides).
  Written atomically (temp file + rename); a restart reloads the spent count instead of
  starting fresh. `data/` is git-ignored. `deploy/tikbox-ingest.service` grants
  `ReadWritePaths=/home/alex/TikBox/data` for exactly this file: with only `ProtectSystem=strict`
  and `ProtectHome=read-only` the write dies with `EROFS` and the count is memory-only.
- On write failure the counter continues in memory, and `status()` exposes `saveError`. A
  corrupt file is treated as empty and `loadError` is reported — the file is small enough to
  delete and let it start again.
- Read it from code with `connector.getAttemptBudgetStatus()` → `{ used, remaining, cap }`;
  the startup log line reports `attempt N/cap, M left today`.

### Guard

`ingest/test/gift_flag_guard.test.js` fails if `enableExtendedGiftInfo` is ever passed `true`,
both at runtime (the options object actually handed to the library) and in the source text.
That flag is the single thing that turns a free install into a paid one.

## Evidence / sources

- Installed package source (authoritative for v2.5.0 behavior):
  - `/home/alex/TikBox/node_modules/tiktok-live-connector/dist/lib-DWhiWLli.js`
    (RouteConfig ~1363, constructor options 1678-1701, `signTikTokUrl` sign route 969-993,
    `fetchSignedWebSocketFromEulerRoute` 885-951, `SignConfig` 783-808).
  - `/home/alex/TikBox/node_modules/tiktok-live-connector/README.md` (FAQ "Is it free?",
    options table incl. `signApiKey`/`eulerApiInstance`).
  - `/home/alex/TikBox/node_modules/tiktok-live-api-sdk/dist/index.js` (endpoints
    `/tiktok/sign_url` at 1858, `/webcast/rooms/{room_id}/connect` at 5297, rate-limit note
    466-467).
- Daemon config (the original break, now fixed):
  - `/home/alex/TikBox/ingest/src/connector.js` (used to pass `enableExtendedGiftInfo: true`,
    `clientParams: { apiKey }`, `enableWebsocketUpgrade`, `requestPollingIntervalMs`; now
    `processInitialData: false` plus `signApiKey` only, guarded by
    `ingest/test/gift_flag_guard.test.js`).
  - `/home/alex/TikBox/ingest/src/index.js` (`eulerApiKey: process.env.EULER_API_KEY`).
- Releases: https://github.com/zerodytrash/TikTok-Live-Connector/releases
  (v2.5.0 notes; v2.3.0-beta1 "Decoupled Euler Stream fully").
- Euler pricing: https://www.eulerstream.com/pricing (Community `$0`, Business `$50/mo`,
  Signature Access add-on), https://www.eulerstream.com/websockets (25 concurrent WS free).
- EulerStream API README (freemium tiers): https://github.com/EulerStream/TikTok-Live-Api

## Open questions

1. **Gift-name resolution.** Disabling `enableExtendedGiftInfo` removes the resolved
   `extendedGiftInfo` (name/cost/icon) from `WebcastGiftMessage`. The daemon will still get
   `giftId`; it needs its own static `giftId → name/cost` map, or a paid Euler gift endpoint.
   Unconfirmed whether the daemon currently depends on `extendedGiftInfo`.
2. **Exact free-tier request quota.** The EulerStream GitHub README says 2,500 req/day; the
   pricing page says 1.5K. Either is ample for one streamer, but the discrepancy is unresolved.
3. **Self-hosted Euler-compatible signer.** Whether any public server implements the
   `EulerStreamApiClient` protocol (so `SIGN_API_URL` can be repointed) was not established.
   The known self-hosted signer targets the Python ecosystem and is not drop-in for v2.5.0.
