#!/usr/bin/env bash
# rotate-ingest-token.sh — replace TIKBOX_INGEST_TOKEN with a fresh 32-byte hex
# value, restart both units, then confirm the admin and ingest tokens differ.
# Run ON the TikBox CT (CT 146) as root, when a token has leaked or is due for
# rotation. Assumes /home/alex/TikBox/.env already exists (see setup-env.sh);
# the new value never reaches stdout. Every run invalidates the token clients
# were using, so update them afterwards.
set -euo pipefail

ENV_FILE=/home/alex/TikBox/.env
NEW_TOKEN="$(openssl rand -hex 32)"

NEW_TOKEN="$NEW_TOKEN" python3 - <<'PY'
import os, pathlib, re
path = pathlib.Path('/home/alex/TikBox/.env')
token = os.environ['NEW_TOKEN']
lines = path.read_text().splitlines()
out, seen = [], False
for ln in lines:
    if ln.startswith('TIKBOX_INGEST_TOKEN='):
        out.append(f'TIKBOX_INGEST_TOKEN={token}')
        seen = True
    else:
        out.append(ln)
if not seen:
    out.append(f'TIKBOX_INGEST_TOKEN={token}')
path.write_text('\n'.join(out) + '\n')
PY

chown alex:alex "$ENV_FILE"
chmod 600 "$ENV_FILE"

# Two distinct tokens: confirm they are not equal, without printing either.
python3 - <<'PY'
import pathlib, re
text = pathlib.Path('/home/alex/TikBox/.env').read_text()
vals = dict(re.findall(r'^(TIKBOX_(?:ADMIN|INGEST)_TOKEN)=(.*)$', text, re.M))
adm, ing = vals['TIKBOX_ADMIN_TOKEN'], vals['TIKBOX_INGEST_TOKEN']
print(f'admin_token_len={len(adm)} ingest_token_len={len(ing)} distinct={adm != ing}')
PY

MARKER="$(date '+%Y-%m-%d %H:%M:%S')"
echo "restart marker: $MARKER"

systemctl restart tikbox.service
systemctl restart tikbox-ingest.service
sleep 8

echo "tikbox=$(systemctl is-active tikbox.service) tikbox-ingest=$(systemctl is-active tikbox-ingest.service)"
echo "ingest_restarts=$(systemctl show tikbox-ingest -p NRestarts --value)"
