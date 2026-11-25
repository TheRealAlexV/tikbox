#!/usr/bin/env bash
# verify-deploy.sh — end-to-end smoke check of a deployed TikBox: DNS and the
# certificate first, then /healthz, the overlays routes, authenticated and
# unauthenticated /api/alerts/test, WebSocket upgrades, and the listening ports.
# Run ON the TikBox CT (CT 146) after any deploy or config change. Talks to the
# local nginx over real TLS by resolving the canonical host below to 127.0.0.1,
# and reads TIKBOX_ADMIN_TOKEN from .env without printing it. Read-only: it does
# not restart anything. Every check asserts; any failure exits non-zero. TLS is
# never downgraded.
set -uo pipefail

# The one canonical name, defined once and used for SNI, --resolve, the
# certificate check and the browser-facing URLs. It is the only spelling that
# both resolves and matches the certificate (Let's Encrypt, SAN for this name,
# valid to 2027-02-22). Change it here and nowhere else.
HOST=tikbox.therealalexv.com

RES=(--resolve "$HOST:443:127.0.0.1")
BASE="https://$HOST"
ENVF=/home/alex/TikBox/.env
CACERT=/etc/ssl/certs
CURL_ERR=$(mktemp)
trap 'rm -f "$CURL_ERR"' EXIT

FAILS=0
fail() { echo "   FAIL: $*" >&2; FAILS=$((FAILS + 1)); }

# openssl's verdict for the certificate on a given address and SNI.
tls_report() { # connect_addr sni
  echo | openssl s_client -connect "$1:443" -servername "$2" \
      -verify_hostname "$2" -verify_return_error -CApath "$CACERT" 2>&1 \
    | grep -E 'Verify return code|verify error' | sed 's/^/     /' >&2
}

# curl's own error plus the certificate verdict, then stop. A failed handshake
# must never be reported as a status code.
tls_fail() { # curl_exit url
  cat "$CURL_ERR" >&2
  echo "   openssl s_client 127.0.0.1:443 ->" >&2
  tls_report 127.0.0.1 "$HOST"
  echo "FAIL: request to $2 did not complete (curl exit $1); verification failures are never downgraded" >&2
  exit 1
}

code() { # curl args; prints the status code, or stops the run on a transport/TLS error
  local out rc=0
  out=$(curl -sS "${RES[@]}" -o /dev/null -w '%{http_code}' "$@" 2>"$CURL_ERR") || rc=$?
  [ "$rc" -eq 0 ] || tls_fail "$rc" "$*"
  printf '%s' "$out"
}

expect() { # want label curl args...
  local want=$1 label=$2 got
  shift 2
  got=$(code "$@")
  if [ "$got" = "$want" ]; then
    echo "   ok   $label ($got)"
  else
    fail "$label: expected $want, got ${got:-<none>}"
  fi
}

echo "0. precondition: $HOST resolves and serves a certificate for that name"
if [ -z "$(getent ahosts "$HOST" 2>/dev/null)" ]; then
  echo "FAIL: $HOST does not resolve; a DNS regression stops the run here" >&2
  exit 1
fi

PUB_RC=0
PUB=$(curl -sS --connect-timeout 5 --max-time 20 -o /dev/null \
      -w '%{http_code} %{ssl_verify_result}' "$BASE/healthz" 2>"$CURL_ERR") || PUB_RC=$?
if [ "$PUB_RC" -ne 0 ]; then
  cat "$CURL_ERR" >&2
  echo "   openssl s_client $HOST:443 ->" >&2
  tls_report "$HOST" "$HOST"
  echo "FAIL: https://$HOST/healthz did not complete (curl exit $PUB_RC); a DNS or certificate problem stops the run here" >&2
  exit 1
fi
read -r PUB_CODE PUB_VERIFY <<<"$PUB"
if [ "$PUB_VERIFY" != 0 ]; then
  echo "FAIL: certificate for $HOST did not verify (ssl_verify_result=$PUB_VERIFY, want 0)" >&2
  tls_report "$HOST" "$HOST"
  exit 1
fi
if [ "$PUB_CODE" != 200 ]; then
  echo "FAIL: https://$HOST/healthz returned $PUB_CODE through the public terminator, want 200" >&2
  exit 1
fi

# Every other check sends --resolve to 127.0.0.1, so the origin's own
# certificate is the one they verify against: prove it names this host and
# chains to a trusted CA before trusting a single status code below.
LOCAL_HOST=$(echo | openssl s_client -connect 127.0.0.1:443 -servername "$HOST" \
    -verify_return_error -CApath "$CACERT" 2>/dev/null \
  | openssl x509 -noout -checkhost "$HOST" 2>&1)
case "$LOCAL_HOST" in
  *"does match"*) ;;
  *) echo "FAIL: certificate on 127.0.0.1:443 does not match $HOST ($LOCAL_HOST)" >&2
     exit 1 ;;
esac
LOCAL_END=$(echo | openssl s_client -connect 127.0.0.1:443 -servername "$HOST" \
    -CApath "$CACERT" 2>/dev/null | openssl x509 -noout -enddate 2>/dev/null)
echo "   ok   resolves, verifies, certificate matches ($LOCAL_END)"

echo "1. healthz"
HZ=$(curl -sS "${RES[@]}" -w $'\n%{http_code}' "$BASE/healthz" 2>"$CURL_ERR") \
  || tls_fail $? "$BASE/healthz"
HZ_CODE=${HZ##*$'\n'}
if [ "$HZ_CODE" = 200 ]; then
  echo "   ok   healthz (200) ${HZ%$'\n'*}"
else
  fail "healthz: expected 200, got ${HZ_CODE:-<none>}"
fi

echo "2. overlays index"
expect 200 "overlays index" "$BASE/overlays/"
expect 301 "overlays no-slash" "$BASE/overlays"

echo "3. overlay page"
expect 200 "overlay page" "$BASE/overlays/alerts"

echo "4. POST /api/alerts/test unauthenticated"
expect 401 "unauthenticated alerts/test" -X POST \
  -H 'Content-Type: application/json' -d '{}' "$BASE/api/alerts/test"

echo "5. POST /api/alerts/test authenticated (token read from .env, never printed)"
TOKEN=$(grep -m1 '^TIKBOX_ADMIN_TOKEN=' "$ENVF" 2>/dev/null | cut -d= -f2-)
if [ -z "$TOKEN" ]; then
  fail "TIKBOX_ADMIN_TOKEN is empty or missing in $ENVF"
else
  expect 200 "authenticated alerts/test" -X POST \
    -H "Authorization: Bearer $TOKEN" -H 'Content-Type: application/json' \
    -d '{}' "$BASE/api/alerts/test"
fi

echo "6. WebSocket upgrades (HTTP/1.1; 101 = upgraded)"
# curl cannot upgrade over HTTP/2, and an accepted socket then stays open with
# no response until --max-time fires, so curl exit 28 after a 101 is the socket
# behaving correctly. Any other non-zero exit is a transport/TLS failure.
ws() { # path want
  local path=$1 want=$2 out rc=0
  out=$(curl --http1.1 -sS "${RES[@]}" -o /dev/null -w '%{http_code}' \
      --connect-timeout 5 --max-time 3 \
      -H 'Connection: Upgrade' -H 'Upgrade: websocket' \
      -H 'Sec-WebSocket-Version: 13' \
      -H "Sec-WebSocket-Key: $(openssl rand -base64 16)" \
      "$BASE$path" 2>"$CURL_ERR") || rc=$?
  if [ "$rc" -ne 0 ] && [ "$rc" -ne 28 ]; then
    tls_fail "$rc" "$BASE$path"
  fi
  if [ "$out" = "$want" ]; then
    echo "   ok   $path ($out)"
  else
    fail "$path: expected $want, got ${out:-<none>} (curl exit $rc)"
  fi
}
ws /ws 101
ws /events/ws 101
# The ingest socket requires its bearer token; an unauthenticated upgrade must
# be refused at the handshake rather than accepted and left open.
ws /ingest 403

echo "7. listeners"
for port in 443 8980; do
  if ss -tln 2>/dev/null | grep -q ":$port "; then
    echo "   ok   listening on :$port"
  else
    fail "nothing listening on :$port"
  fi
done

echo "8. deploy tree ownership"
# A root-owned path inside the checkout breaks the next deploy: `git reset --hard`
# rewrites tracked files in place and needs write access to every directory
# holding one, so it dies with "Permission denied" on a path nobody touched.
# This happens when a deploy extracts files as root (pct push + tar), which
# creates new directories as root even when the files inside land as alex.
# node_modules/ and .venv/ are ignored by git, so their ownership cannot break a
# reset; they are skipped to keep this check fast.
TREE=${VERIFY_ROOT:-/home/alex/TikBox}
OWNERS=$(find "$TREE" \
  \( -path "$TREE/node_modules" -o -path "$TREE/.venv" \) -prune -o \
  ! -user alex -print 2>/dev/null)
if [ -n "$OWNERS" ]; then
  echo "   FAIL: deploy tree is not owned by alex" >&2
  printf '%s\n' "$OWNERS" | sed 's/^/     /' >&2
  echo "   every tracked path must be alex:alex or the next git reset fails;" >&2
  echo "   fix: chown -R alex:alex $TREE   (as root, then re-run this check)" >&2
  FAILS=$((FAILS + 1))
else
  echo "   ok: every path outside node_modules/ and .venv/ is owned by alex"
fi

if [ "$FAILS" -ne 0 ]; then
  echo "FAILED: $FAILS check(s)" >&2
  exit 1
fi
echo "all checks passed"
