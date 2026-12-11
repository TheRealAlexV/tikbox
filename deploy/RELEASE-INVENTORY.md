# Release inventory — tenancy, exports, translation, i18n

Prepared 2026-12-10 against the uncommitted batch on the workstation and CT 146
(`/home/alex/TikBox`, clean tree, `HEAD = c9953fd4`). Read-only: nothing on the box
was changed, nothing was deployed.

**Updated 2026-12-11** for the batch that landed after `c9953fd4`: `HEAD = 3c74d51`
(link/guest events, device-blocked class, room id, HeartMe, translate + i18n, event
export, Euler status, preflight guard). Sections 1–6 keep their numbering and their
2026-12-10 text except where this batch changed the answer; those lines are corrected
in place and marked *updated*. Sections 7–9 are the delta. Still read-only: the box
was not touched in either pass.

---

## 1. Required environment

Names only, no values. Box `.env` at `/home/alex/TikBox/.env` was read by name and
length only.

| Name | State on CT 146 | Needed by | Without it |
|---|---|---|---|
| `TIKBOX_STREAMCODE_SECRET` | **PRESENT** (64 characters) *updated* | `/stream/login` code login (`streamaccess.py`, `scoping.py`) | Nothing today — this is what turns the code form on. If it were removed, `GET /stream/login` still answers 200 but prints "Stream access codes are not configured on this server.": no CSRF token is minted, `POST /stream/login/code` fails `403` ("That code did not work.") and `mint_code_session()` would be `503`. Verified by length only; the value is not recorded here. |
| `TIKBOX_REQUIRE_SCOPE` | **MISSING** (defaults `false`) | HTTP tenancy enforcement (`events`, `points`, `tts`, `exports`, `overlay`) | Flag off: every route keeps today's anonymous answer. Scoped credentials are still narrowed (403 on another stream), so enabling is a behaviour change only for *uncredentialed* callers. With `TIKBOX_STREAMCODE_SECRET` now present, the code login exists to hand visitors a credential — see section 6 before flipping either flag. |
| `TIKBOX_WS_REQUIRE_SCOPE` | **MISSING** (defaults `false`) | `/ws`, `/events/ws`, `/overlay/ws` | Flag off: every socket is accepted and registered as `Scope.ALL` — today's broadcast. On: a socket with no verifiable credential is refused before `accept()`. |
| `TIKBOX_AUTHBOTLIVE_SERVICE_KEY` | **EMPTY** (present, no value) | "Continue with TikTok" (`/stream/login/tiktok`, `authbotlive_oauth.require_configured`) | `503 Streamer auth is not configured`. Verified live: `GET /stream/login/tiktok` → 503 today (404 before this release, the route did not exist). Streamer login via TikTok is dead until the key is filled in. |
| `TIKBOX_STREAMCODE_TTL_SECONDS` | absent → 8 h | code-session cookie lifetime | Harmless default. |
| `LIBRETRANSLATE_URL` | absent → `http://10.100.0.34:5000` | `translate.py` | Default engine reachable from CT 146 (`/languages` → 200). If it dies, `/api/translate` degrades through the circuit breaker (answers, but `quality: "degraded"` / degraded language list), it does not 500. |
| `TIKBOX_STREAMER_SESSION_SECRET` | SET | `/stream` page, streamer cookie | n/a |
| `TIKBOX_STREAMER_REDIRECT_URI` | SET | login callback | n/a |
| `EULER_OAUTH_CLIENT_ID` | **ABSENT — by design** | Euler analytics (`euler_oauth.py`, `/api/euler/*`) | `/api/euler/status` answers 200 with `configured: false` (not 409, not 500); `/api/euler/authorize-start` and `/api/euler/analytics` answer `409 {"error": "not_configured"}`. The feature is inert until the operator creates an OAuth client. Nothing else reads it. |
| `EULER_OAUTH_CLIENT_SECRET` | **ABSENT — by design** | same | Only consumed by the token exchange after `CLIENT_ID` exists; irrelevant while the feature is off. |
| `EULER_OAUTH_REDIRECT_URI` | **ABSENT — default `http://127.0.0.1:8983/callback`** | same | A placeholder default; harmless. Set it only when the client is created, to match the registered callback. |

No new variable was added for i18n: locales are static files under
`frontend/locales/`, the choice is the `tikbox_lang` cookie, and the backend only
reads `accept-language`. Ingest gained no new env var either (`ingest/src/connector.js`
changed without a `process.env` addition).

Action before the release: the `AUTHBOTLIVE` service key is still the only env edit
outstanding. `TIKBOX_STREAMCODE_SECRET` is now present, so nothing to add for code
login. Leave the three `EULER_OAUTH_*` names unset (absent is the intended state), and
leave `TIKBOX_REQUIRE_SCOPE` / `TIKBOX_WS_REQUIRE_SCOPE` unset unless the release is
*meant* to start refusing anonymous readers — that is a product decision, not a deploy
step.

---

## 2. Schema and data

`init_db()` (runs in the API lifespan) adds, all idempotently:

| Object | Change |
|---|---|
| `events` | `+ to_user_id TEXT`, `+ to_username TEXT`, `+ to_display_name TEXT` (nullable, no backfill, no index) |
| `streams` | `+ access_code_hash TEXT`, `+ code_version INTEGER NOT NULL DEFAULT 0`, `+ access_code_updated_at REAL`, `+ overlay_key_required INTEGER NOT NULL DEFAULT 0`, `+ overlay_local_url INTEGER NOT NULL DEFAULT 0` |
| `stream_overlay_keys` | new table (`id, stream_id, token_sha256 UNIQUE, purpose, created_at, created_by, revoked_at, previous_token_sha256, previous_valid_until, last_used_at, last_used_ip, last_used_ua`) + `idx_stream_overlay_keys_stream` |
| `stream_access_failures` | new table (`id, scope, ident, at`) + `idx_stream_access_failures_lookup` |
| `viewer_heart_me` *updated* | new table (`stream_id TEXT NOT NULL DEFAULT 'default', user_id TEXT NOT NULL, last_heart_me_at REAL, send_count INTEGER NOT NULL DEFAULT 0`, `PRIMARY KEY (stream_id, user_id)`) + **`idx_viewer_heart_me_time`** on `(stream_id, last_heart_me_at)` |
| `streams` `last_room_id` / `last_room_id_at` *updated* | `+ last_room_id TEXT`, `+ last_room_id_at REAL` (both nullable, ALTER-ADD probe; written only when the connector reports a changed room id) |
| `events` `idx_events_user_name` *updated* | `CREATE INDEX IF NOT EXISTS idx_events_user_name ON events (user_id, username)` — turns the page's batched `WHERE user_id IN (...) AND username <> ''` name lookup into an index seek instead of a scan |
| `schema_meta` | `schema_version` → `8` (guarded `WHERE CAST(value AS INTEGER) < 8`) |

Evidence (copy of the live CT 146 DB, WAL replayed, `PRAGMA integrity_check` = ok):

- run 1 → 48 `sqlite_master` rows (was 43); runs 2 and 3 → identical 48, byte-for-byte
  identical schema dump. Idempotent.
- `events` row hash over the pre-existing columns unchanged across all runs
  (10,626 → 10,626). `streams` 3 → 3, `stream_arrivals` 447 → 447, `user_points`,
  `viewer_activity`, `point_events`, `gamification`, `overlay_settings`,
  `schema_meta`, `sqlite_sequence` all unchanged by count and content hash.
- The only "changed" table hashes are `events` and `streams`, and only because
  `SELECT *` now returns the added, NULL/defaulted columns. **No existing row is
  rewritten.** `to_user_*` stays NULL on all 10,626 historical gifts (0 non-NULL),
  which is intended: the recipient was never recorded.
- Same test on `tikbox.db-pre-deploy-2026-12-05-b2` also converges and stays put
  (that copy predates `stream_arrivals`, so it is the weaker of the two proofs).

**Delta added 2026-12-11 — not re-replayed.** The objects this batch adds are one
table and two indexes (`viewer_heart_me`, `idx_viewer_heart_me_time`,
`idx_events_user_name`, so `sqlite_master` 48 → 51) and two nullable `streams`
columns. Every one is `CREATE ... IF NOT EXISTS` or the same ALTER-ADD probe used
above, so a second and third `init_db()` are still no-ops; confirm on the box by
starting the API twice and diffing `SELECT type,name,sql FROM sqlite_master ORDER BY
name` (section 8, step 3). No existing row is rewritten.

**One object needs a backfill.** `viewer_heart_me` starts empty; the state is inferred
from gift rows already in `events`. Run once after the restart:

```bash
cd /home/alex/TikBox/backend && ../.venv/bin/python -m scripts.backfill_heart_me
```

It is re-runnable and idempotent (recomputes `last_heart_me_at`/`send_count` from
`events`, replacing rather than doubling), and prints JSON with the before/after row
and distinct-user counts. Until it runs, `/api/events` still answers — every viewer
just reads `heart_me` as the empty state — so running it late is a gap in the panel,
not an error. Nothing else in this batch needs a backfill ("data migration" in the old
sense of rewriting rows: none).

Before-numbers (live CT 146 DB, taken while running):

```
events            10626
stream_arrivals     447
streams               3
```

---

## 3. Rollback

Previous deployable and rollback target: **`c9953fd4`**
(`c9953fd4af6520ef9869ca3f6e90387d2fafe846`, "deploy: edge list for streamer paths")
— it is exactly what CT 146 runs now with a clean tree, and it is the commit that last
passed `deploy/verify-deploy.sh`. The outgoing commit is `3c74d51`.

Return to it **without `reset --hard`** (that is banned on the box, see
`deploy/preflight.sh`):

```bash
cd /home/alex/TikBox
git status --porcelain            # must be empty; a dirty tree aborts the revert
git revert --no-edit --no-commit c9953fd4..HEAD
git commit -m "rollback: tree back to c9953fd4"
git rev-parse HEAD                # new commit; its tree equals c9953fd4
sudo systemctl restart tikbox tikbox-ingest
bash deploy/verify-deploy.sh
```

If the revert conflicts: `git revert --abort`, then land a revert commit on the
workstation, bundle it and `git merge --ff-only` it on the box — the same channel as
a normal deploy.

**The exact ff-only path back** (the one `deploy/preflight.sh` allows, and the one to
use if the box tree is not clean enough to revert in place). On the workstation:

```bash
cd /home/alex/TikBox
git checkout main && git pull --ff-only
git revert --no-edit 3c74d51bc7..HEAD     # or: git revert -n c9953fd4..HEAD && git commit
git push origin main                      # lands a commit whose tree == c9953fd4
```

On the box, the normal deploy channel then walks back the same way it walked forward:

```bash
cd /home/alex/TikBox
git fetch origin
bash deploy/preflight.sh                  # HEAD must be an ancestor of the incoming commit
git merge --ff-only origin/main           # the revert commit; tree equals c9953fd4
sudo systemctl restart tikbox
sudo systemctl restart tikbox-ingest      # same order as forward, see section 7
bash deploy/verify-deploy.sh
```

`git merge --ff-only` cannot move the box backwards to an older commit on its own —
`c9953fd4` is an ancestor, so it would refuse. The move back is the *revert commit*
fast-forwarded onto the box, which is why the revert is created and pushed first.

**Is rollback unsafe because of the schema? No.** Every change is additive: five
nullable columns (`events.to_user_*`, `streams.last_room_id`, `last_room_id_at`), five
columns with defaults, three new tables, three new indexes. Nothing is dropped or
rewritten, no column changes type or nullability, and the old code never reads the
new objects. `schema_version` is left at `8`; grep shows the code only ever writes it
with a `< N` guard and never compares it for equality, so the old binary's
`init_db()` is a no-op on the newer schema. Existing rows stay valid in both
directions. The cost of a rollback is the missing *feature*, not data.

Restart order:

1. `sudo install -m 0644 deploy/nftables-tikbox.conf /etc/nftables.conf`
   (the API's `ExecStartPre` loads it; this is the firewall activation)
2. `tikbox` (API) — `init_db()` runs here, before anything can query. **This batch
   needs this restart**: HeartMe (`viewer_heart_me` + its index), the i18n/translate
   routes, the event export columns and the Euler status route are all Python.
3. `tikbox-ingest` — `After=tikbox.service`, `Wants=` not `Requires=`, and it retries
   `/ingest` on its own, so ordering it second is enough. **This batch needs this
   restart too**: link/guest events, the `device_blocked` failure class and the room
   id are all `ingest/src/*.js`.
4. `bash deploy/verify-deploy.sh`

See section 7 for why each process is mandatory here, not just ordered.

One-time jobs after the restart: **one — the HeartMe backfill** (`python -m
scripts.backfill_heart_me`, section 8). `init_db()` in the API lifespan is the whole
schema step; minting overlay keys and setting stream access codes are operator actions
in the settings page, not deploy steps.

---

## 4. Verification (after the deploy)

```bash
B=http://127.0.0.1:8980
curl -s -o /dev/null -w 'healthz   %{http_code}\n' $B/healthz                  # 200
curl -s -o /dev/null -w 'arrivals  %{http_code}\n' "$B/api/events/arrivals?last=6h"   # 200
curl -s -o /dev/null -w 'export    %{http_code}\n' "$B/api/events/export?format=csv&limit=5"
curl -s -o /dev/null -w 'xlsx      %{http_code}\n' "$B/api/events/export?format=xlsx&limit=5"
curl -s -o /dev/null -w 'pdf       %{http_code}\n' "$B/api/events/export?format=pdf&limit=50"
curl -s -o /dev/null -w 'revenue   %{http_code}\n' "$B/api/revenue?last=24h"
curl -s -o /dev/null -w 'translate %{http_code}\n' $B/api/translate/languages   # 200
bash deploy/verify-deploy.sh
```

- `arrivals` and `export` are 404 on `c9953fd4`; after the deploy they must be 200.
- `export` with `format=csv|xlsx` and `limit` must agree with `/api/events?limit=` row
  for row — the routes share the feed's validators.
- `xlsx`/`csv` need no credential only while `TIKBOX_REQUIRE_SCOPE` is off; with it on,
  expect `401`. An overlay key on these routes is always `403` (`overlay keys cannot
  read the event log`), flag or no flag.

Streamer login — the 503-vs-302 expectation:

```bash
curl -s -o /dev/null -w 'page   %{http_code}\n' $B/stream/login            # 200 (always)
curl -s -o /dev/null -w 'tiktok %{http_code}\n' $B/stream/login/tiktok     # 503 while AUTHBOTLIVE key empty
```

503 is *correct* while `TIKBOX_AUTHBOTLIVE_SERVICE_KEY` is empty: unconfigured, not
broken. It becomes `302` to the broker the moment the key is set. `GET /stream/login`
itself is the new shared page and answers 200 even when no secret is configured (it
then says codes are off).

Overlay `?k=` *updated*:

```bash
curl -s -o /dev/null -w 'ovl-no-key %{http_code}\n' "$B/api/overlay/streams"
```

`scoping._overlay_key_token()` now accepts the `k` query parameter **first**, then the
legacy `key` parameter, then the `X-Overlay-Key` header — so `?k=` is a real
credential, not decoration. Mint a key in the settings page, then:

- with the key, `GET /overlay/<widget>?stream=<id>&k=<token>` → 200;
- without any key, → 200 **while `streams.overlay_key_required` is 0** (today's state
  for every stream), and `403` (plain-text `this stream's overlays require a key`)
  once the operator ticks "Require overlay key" for that stream. `_enforce_overlay_key`
  is called by the render and data routes, so the stored flag is enforced now, not
  merely displayed.

### New surfaces, current box state (2026-12-11)

`$B` as above; `$TOKEN` is `TIKBOX_ADMIN_TOKEN` (operator/bearer). Each line states
the **expected** result for the box as it stands after this release; the ones that
fail today are called out.

```bash
# 1. event rows carry heart_me, and link rows carry name_source
curl -s "$B/api/events?stream=default&limit=5" | python3 -c '
import json,sys
rows=json.load(sys.stdin); assert rows, "no events for stream=default"
for r in rows: assert "heart_me" in r and "name_source" in r, r
print("ok", len(rows), rows[0]["event_type"], rows[0]["name_source"])'
# expected: 200, ok N <type> <roster|frame|history|none>

# 2. guest_join query validates and answers
curl -s -o /dev/null -w 'guest_join %{http_code}\n' \
  "$B/api/events?event_type=guest_join"        # expected 200 ([] is fine if none occurred)

# 3. event CSV carries a heart_me_state column and guest/co-host rows
curl -s "$B/api/events/export?format=csv&limit=5000" | head -1 \
  | tr ',' '\n' | grep -x 'heart_me_state'
# expected: prints heart_me_state  (resolved; see section 9)

# 4. revenue xlsx is a real file
curl -s -o /tmp/rev.xlsx -w 'revenue-xlsx %{http_code} %{size_download}\n' \
  "$B/api/revenue/export?format=xlsx"          # expected 200, size_download > 0

# 5. the UI locale list
curl -s "$B/api/translate/languages" | python3 -c '
import json,sys; d=json.load(sys.stdin); c=[x["code"] for x in d["ui"]]
assert len(c)==10, c; print("locales", ",".join(c))'
# expected: 200, locales en,es,pt,fr,de,it,ru,hi,id,zh

# 6. one batched translation
curl -s -X POST "$B/api/translate" -H 'Content-Type: application/json' \
  -d '{"texts":["hola"],"target":"en"}' | python3 -c '
import json,sys; d=json.load(sys.stdin)
assert d["results"][0]["translated"], d
print("translated:", d["results"][0]["translated"])'
# expected: 200; note the field is results[0].translated -- there is no top-level
# "translated" key. Null is possible only on a degraded engine; then re-run.

# 7. Euler is inert, not broken (operator-only: router requires auth)
curl -s -H "Authorization: Bearer $TOKEN" "$B/api/euler/status"
# expected: 200 {"configured": false, ...} -- never 409, never 500.
# anonymous curl gets 401 by design; that is not the check.

# 8. the code form is back
curl -s "$B/stream/login" | grep -c 'name="code"'
# expected: 200 and >=1; header line below confirms the status
curl -s -o /dev/null -w 'login %{http_code}\n' "$B/stream/login"   # 200
# NB: GET /stream/login answered 200 before this release too (it printed the
# "codes are not configured" note). The 503 belonged to POST -> mint_code_session,
# not to the page. The change to verify is the form + CSRF token appearing.

# 9. overlay key accepted; no-key still served while the flag is 0
KEY=<mint one in Settings -> Overlay key>
curl -s -o /dev/null -w 'ovl-key %{http_code}\n' "$B/overlays/alerts?stream=default&k=$KEY"  # 200
curl -s -o /dev/null -w 'ovl-nokey %{http_code}\n' "$B/overlays/alerts?stream=default"       # 200
```

`/overlays/alerts` is the widget placeholder in the walkthrough; use any widget in
`OVERLAY_WIDGETS` (`overlay.py:639`). If `overlay_key_required` is 1 on that stream the
no-key line is expected to be `403` with a one-line plain-text body — that is the
enforcement working, not a regression.

---

## 5. Five things that will bite if nobody looks

*Status as of 2026-12-11 — items 1, 3 and 4 are now resolved in code; keep them here as
the reason the corresponding checks exist.*

1. ~~`TIKBOX_STREAMCODE_SECRET` is absent~~ — **resolved**: it is present (64 chars).
   The check that catches a regression is `GET /stream/login` must render the code
   form (section 4).
2. `TIKBOX_AUTHBOTLIVE_SERVICE_KEY` is present but empty — TikTok streamer login is 503.
   Unchanged; this is the one env gap left.
3. ~~`?k=` vs `key=`~~ — **resolved**: `scoping.py` reads `k`, `key` and
   `X-Overlay-Key`; `?k=` now authenticates the overlay.
4. ~~`overlay_key_required` has no enforcement~~ — **resolved**:
   `overlay.py::_enforce_overlay_key` refuses an unkeyed request with 403 once the
   flag is set. It is still off for every stream, so today's no-key overlays stay 200.
5. `openpyxl` and `reportlab` were used before they were declared; `bc63223` adds both
   to `backend/requirements.txt` with a test that fails if they are missing. The box
   must `pip install -r backend/requirements.txt` (or it is already installed —
   verify with `verify-deploy.sh`) or the xlsx/pdf export 500s on import.

---

## 6. Turning enforcement on

Both flags ship `false` and stay unset for this release. A global flip is not a
deploy step: every OBS browser source in service today is **cookieless**, so turning
either flag on converts those sources into 401/403 responses or a refused socket, and
the overlay freezes or blanks on air. Enforcement has to arrive one stream at a time.

- `TIKBOX_REQUIRE_SCOPE` — HTTP reads: `/events`, `/api/events*`, `/api/points*`, and
  TTS audio. Off (default), an uncredentialed reader gets today's anonymous answer.
- `TIKBOX_WS_REQUIRE_SCOPE` — live socket frames: `/ws`, `/events/ws`, `/overlay/ws`.
  Off (default), every socket is accepted and registered as `Scope.ALL`.

Safe order, per stream:

1. Set an access code for that stream, or mint an overlay key for it.
2. Update that stream's OBS browser source to the `?k=` URL (or sign in once at
   `/stream/login` where a code was issued), one source at a time.
3. Confirm the overlay still updates on screen — prove it is reconnecting with a
   credential, not being silently refused.
4. Only after every source for that stream is credentialed, flip the flag for the
   whole box. Both flags are box-wide; there is no per-stream switch, so the last
   stream converted is what lets you flip them at all.

Symptom of flipping before step 3: overlays blank or frozen mid-stream, and
`/events` redirects to `/stream/login`. That reads as an on-air regression, not a
slow rollout.

---

## 7. Restart order and why each process must restart

```bash
sudo systemctl restart tikbox
sudo systemctl restart tikbox-ingest
```

`tikbox` first, then `tikbox-ingest`. Two different processes changed, and each
restart is mandatory — restarting only one leaves half the batch live:

| Process | What this batch changed in it | If it is not restarted |
|---|---|---|
| `tikbox` (API) | HeartMe (`viewer_heart_me` schema, `heart_me` on `/api/events`, the backfill module), i18n/translate routes, the event-export column set and `idx_events_user_name`, Euler `/api/euler/status`, overlay `?k=`/key enforcement, stream-code login | `/api/events` rows have no `heart_me`, `/api/translate*` is 404, the CSV/xlsx routes lack the new columns, `/api/euler` is 404, and `init_db()` never creates `viewer_heart_me` — which also makes the backfill fail. |
| `tikbox-ingest` (Node) | link/guest/co-host events (`link_events.js`), the `device_blocked` failure class + `device_blocked_today` counter, room-id reporting (`_roomId` → `last_room_id`) | No `guest_join`/`cohost_*` rows ever arrive, `device_blocked_today` stays absent from `/api/ingest/status`, and `streams.last_room_id` is never written — so Euler analytics has no room id even once OAuth is configured. |

Ordering matters because the daemon opens `/ingest` against the API: bring the API up
first so `init_db()` has created `viewer_heart_me` and the new columns before the
daemon starts reporting. The daemon retries anyway (`Wants=`, not `Requires=`), but the
first minute of frames would otherwise be replayed against a schema mid-change.

## 8. Post-deploy one-time steps

1. **HeartMe backfill** (after `tikbox` is up; safe any time after that):

   ```bash
   cd /home/alex/TikBox/backend && ../.venv/bin/python -m scripts.backfill_heart_me
   ```

   Report the printed `touched_rows` and `touched_users`, and `before_rows` →
   `after_rows`. It is re-runnable: a second run recomputes the same groups, so
   `touched_rows` stays roughly the same while `after_rows`/`after_users` must not
   change (that is the idempotence check). Nothing on the wire depends on it — a
   skipped backfill shows every viewer at the empty HeartMe state, it does not error.

2. **Confirm the new ingest fields are actually reported** (bearer is
   `TIKBOX_ADMIN_TOKEN`):

   ```bash
   curl -s -H "Authorization: Bearer $TOKEN" "$B/api/ingest/status" | python3 -c '
   import json,sys
   d=json.load(sys.stdin); streams=d.get("streams") or d
   s=streams[0] if isinstance(streams,list) else next(iter(streams.values()))
   for k in ("device_blocked_today","key_pinned_at","room_id"):
       assert k in s, (k, sorted(s)[:40])
   print("ok", {k:s[k] for k in ("device_blocked_today","key_pinned_at","room_id")})'
   ```

   `device_blocked_today` is `null` until the daemon has counted a refusal — `null` is
   "not reported", not zero. `key_pinned_at` is epoch **milliseconds** on the wire.
   `room_id` is `null` until the daemon has connected to a room at least once; a
   non-null value on a stream that was never live is the failure to look for.

3. **Schema idempotence spot-check** (cheap, catches a half-applied start):

   ```bash
   sqlite3 /home/alex/TikBox/data/tikbox.db \
     "SELECT type,name FROM sqlite_master WHERE name IN
      ('viewer_heart_me','idx_viewer_heart_me_time','idx_events_user_name')
      ORDER BY name;"
   ```

   Expected: three rows. Restart `tikbox` once more and confirm the same three exist
   and `SELECT COUNT(*) FROM viewer_heart_me` did not change.

## 9. Resolved: the event CSV now carries the HeartMe columns

Section 4 check 3 expected a `heart_me_state` column and used to fail. The export
change closed that gap: `EVENT_COLUMNS` in `backend/app/exports.py` now carries
both `heart_me_state` and `heart_me_last_sent` (`text`, empty when the user never
sent a HeartMe), fed by the same batched state the events feed uses. The check
passes as written, and the earlier "drop the expectation or add a column" choice
is no longer open.

### Two deploy facts this release learned

**`origin` on the box is a bundle, and it must be rebuilt and sha256-verified at
every hop.** The box's `origin` is not a network remote: it is
`/home/alex/.tikbox-deploy/tikbox.bundle` (mode 600, owned by `alex`), because
`/tmp` is wiped on reboot and a bundle left there is lost. After the commit that
is meant to deploy, rebuild the bundle, `git bundle verify` it, and compare
`sha256sum` on the workstation, on the host and inside the container before
installing over the durable path. A stale bundle makes `git fetch` a no-op and
the deploy silently ships the previous commit.

**`git` on the box must run as `alex`, never as root.** A push or tar that
extracts as root creates root-owned directories, which trips the ownership
assertion in `deploy/verify-deploy.sh` step 8 (the same ownership the nftables
check depends on), and the next in-place rewrite then dies with `Permission
denied`. Remedy: `chown -R alex:alex /home/alex/TikBox`.
