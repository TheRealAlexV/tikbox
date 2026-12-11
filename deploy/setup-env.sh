#!/usr/bin/env bash
# setup-env.sh — create /home/alex/TikBox/.env from .env.example if missing, then
# write fresh admin and ingest tokens plus the env/DB path keys, and report file
# facts only (never values).
# Run ON the TikBox CT (CT 146) as root, once after provisioning and again any
# time both tokens must be regenerated. Assumes the repo is checked out at
# /home/alex/TikBox and openssl is available; it overwrites the two tokens that
# are already there.
set -euo pipefail

ROOT=/home/alex/TikBox
cd "$ROOT"

[ -f .env ] || cp .env.example .env

ADM="$(openssl rand -hex 32)"
ING="$(openssl rand -hex 32)"
# A DISTINCT streamer session secret. It is never copied from
# TIKBOX_SESSION_SECRET: the streamer cookie is a separate authority, and the
# copy-paste is exactly the coupling the MAC domain separation exists to survive.
STR="$(openssl rand -hex 32)"

ADM="$ADM" ING="$ING" STR="$STR" python3 - <<'PY'
import os, pathlib, re

path = pathlib.Path('/home/alex/TikBox/.env')
lines = path.read_text().splitlines()

values = {
    'TIKBOX_ADMIN_TOKEN': os.environ['ADM'],
    'TIKBOX_INGEST_TOKEN': os.environ['ING'],
    'TIKBOX_STREAMER_SESSION_SECRET': os.environ['STR'],
    'TIKBOX_ENV': 'production',
    'TIKBOX_BACKEND_INGEST_WS': 'ws://127.0.0.1:8980/ingest',
    'TIKBOX_DB_PATH': '/home/alex/TikBox/data/tikbox.db',
}

# Added only when absent: the AuthBotLive service key is provisioned on the
# AuthBotLive side, so a rerun must never overwrite a real key with ''.
defaults = {
    'TIKBOX_AUTHBOTLIVE_URL': 'https://authbotlive.therealalexv.com',
    'TIKBOX_AUTHBOTLIVE_SERVICE_KEY': '',
    'TIKBOX_STREAMER_REDIRECT_URI': 'https://tikbox.therealexv.com/stream/callback',
}

out, seen, present = [], set(), set()
for ln in lines:
    m = re.match(r'^([A-Z][A-Z0-9_]*)=', ln)
    if m:
        present.add(m.group(1))
    if m and m.group(1) in values:
        key = m.group(1)
        out.append(f'{key}={values[key]}')
        seen.add(key)
    else:
        out.append(ln)

for key, val in values.items():
    if key not in seen:
        out.append(f'{key}={val}')

for key, val in defaults.items():
    if key not in present:
        out.append(f'{key}={val}')

path.write_text('\n'.join(out) + '\n')
print('env keys written:', ', '.join(sorted(values)))
PY

mkdir -p "$ROOT/data"
chown -R alex:alex "$ROOT/data"
chown alex:alex "$ROOT/.env"
chmod 600 "$ROOT/.env"
chmod 750 "$ROOT/data"

echo "--- env file facts (no values) ---"
stat -c '%n mode=%a owner=%U group=%G size=%s' "$ROOT/.env"
grep -cE '^TIKBOX_(ADMIN|INGEST)_TOKEN=.{64}$' "$ROOT/.env" | sed 's/^/tokens_64hex=/'
grep -cE '^TIKBOX_STREAMER_SESSION_SECRET=.{64}$' "$ROOT/.env" | sed 's/^/streamer_secret_64hex=/'
grep -E '^TIKBOX_ENV=' "$ROOT/.env"
grep -E '^TIKBOX_BACKEND_INGEST_WS=' "$ROOT/.env"
grep -E '^EULER_API_KEY=$' "$ROOT/.env" >/dev/null && echo "euler_key=empty"
