#!/usr/bin/env bash
# verify-deploy.sh — end-to-end smoke check of a deployed TikBox: /healthz, the
# overlays routes, authenticated and unauthenticated /api/alerts/test, WebSocket
# upgrades, and the listening ports.
# Run ON the TikBox CT (CT 146) after any deploy or config change. Talks to the
# local nginx over real TLS by resolving tikbox.therealalexv.com to 127.0.0.1,
# and reads TIKBOX_ADMIN_TOKEN from .env without printing it. Read-only: it does
# not restart anything.
set -uo pipefail

HOST=tikbox.therealalexv.com
RES=(--resolve "$HOST:443:127.0.0.1")
BASE="https://$HOST"
ENVF=/home/alex/TikBox/.env

code() { curl -sS "${RES[@]}" -o /dev/null -w '%{http_code}' "$@"; }

echo "1. healthz"
curl -sS "${RES[@]}" -w '\n   status=%{http_code} ssl_verify=%{ssl_verify_result}\n' "$BASE/healthz"

echo "2. overlays index    status=$(code "$BASE/overlays/")"
echo "2b. overlays no-slash status=$(code "$BASE/overlays")"

echo "3. overlay page      status=$(code "$BASE/overlays/alerts")"

echo "4. POST /api/alerts/test unauthenticated"
UNAUTH=$(code -X POST -H 'Content-Type: application/json' -d '{}' "$BASE/api/alerts/test")
echo "   status=$UNAUTH"

echo "5. POST /api/alerts/test authenticated (token read from .env, never printed)"
TOKEN=$(grep -m1 '^TIKBOX_ADMIN_TOKEN=' "$ENVF" | cut -d= -f2-)
AUTH=$(curl -sS "${RES[@]}" -o /dev/null -w '%{http_code}' -X POST -H "Authorization: Bearer $TOKEN" -H 'Content-Type: application/json' -d '{}' "$BASE/api/alerts/test")
echo "   status=$AUTH"

echo "6. WebSocket upgrades"
for path in /ws /events/ws; do
  LINE=$(curl -sS -i -N --max-time 4 "${RES[@]}" \
    -H 'Connection: Upgrade' -H 'Upgrade: websocket' \
    -H 'Sec-WebSocket-Version: 13' \
    -H "Sec-WebSocket-Key: $(openssl rand -base64 16)" \
    "$BASE$path" 2>/dev/null | head -1 | tr -d '\r')
  echo "   $path -> ${LINE:-<no status line>}"
done

echo "7. listeners"
ss -tlnp | grep -E ':(80|443|8980|8981) ' || ss -tlnp | tail -n +2
