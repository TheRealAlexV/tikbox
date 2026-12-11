#!/usr/bin/env bash
# verify-deploy.sh — end-to-end smoke check of a deployed TikBox: the public
# entry point first, then /healthz, the overlays routes, authenticated and
# unauthenticated /api/alerts/test, WebSocket upgrades, and the listening ports.
# Read-only: it restarts nothing and writes nothing. Every check asserts; any
# failure exits non-zero. TLS is never downgraded.
#
# TWO NAMES, TWO CERTIFICATES — READ BEFORE CHANGING A HOST BELOW
# --------------------------------------------------------------
# TLS is terminated at the edge (web01, 10.200.4.12), not in the CT. The edge
# holds the certificate for the name a browser uses; the CT holds one for its
# own server_name only, with no SAN for the public name, because it is not the
# terminator for it and cannot be. So:
#
#   * public checks talk to PUBLIC_HOST over the internet and validate the
#     EDGE's certificate for PUBLIC_HOST;
#   * origin checks talk to ORIGIN_ADDR:443 with SNI and Host = ORIGIN_HOST and
#     validate the CT's own certificate for ORIGIN_HOST.
#
# Requiring PUBLIC_HOST on the CT's certificate was the old bug: right name,
# wrong box. Nothing on the CT can satisfy a public-name TLS check, and it
# should not have to.
#
#   TIKBOX_PUBLIC_HOST  name served to browsers today      (default tikbox.vaninollc.com)
#   TIKBOX_LEGACY_HOST  old public name, 301s to PUBLIC_HOST (default tikbox.therealalexv.com)
#   TIKBOX_ORIGIN_HOST  server_name + SAN on the CT        (default tikbox.therealalexv.com)
#   TIKBOX_ORIGIN_ADDR  CT address for origin checks       (default 127.0.0.1 = run on the CT;
#                       from a workstation: TIKBOX_ORIGIN_ADDR=10.100.0.46)
#   TIKBOX_EDGE_ADDR    pin the public checks to the edge  (default: let DNS answer)
#                       Needed ON the CT: PVE writes the container's own FQDN into
#                       /etc/hosts, so there PUBLIC_HOST resolves to the container
#                       itself and never reaches the edge. Set it to web01, e.g.
#                       TIKBOX_EDGE_ADDR=10.200.4.12. The certificate is still
#                       validated against PUBLIC_HOST, so nothing is loosened.
#   TIKBOX_ENV_FILE     file holding TIKBOX_ADMIN_TOKEN    (default /home/alex/TikBox/.env)
#
# Checks 5, 7 and 8 read state that exists only on the CT itself: the .env file,
# the loopback-bound backend port, and the checkout's ownership. They run when
# ORIGIN_ADDR is loopback and are reported as not asserted otherwise. A check
# that cannot see its subject must say so, never pass silently.
set -uo pipefail

PUBLIC_HOST=${TIKBOX_PUBLIC_HOST:-tikbox.vaninollc.com}
LEGACY_HOST=${TIKBOX_LEGACY_HOST:-tikbox.therealalexv.com}
ORIGIN_HOST=${TIKBOX_ORIGIN_HOST:-tikbox.therealalexv.com}
ORIGIN_ADDR=${TIKBOX_ORIGIN_ADDR:-127.0.0.1}
EDGE_ADDR=${TIKBOX_EDGE_ADDR:-}
ENVF=${TIKBOX_ENV_FILE:-/home/alex/TikBox/.env}
CACERT=/etc/ssl/certs
CURL_ERR=$(mktemp)
trap 'rm -f "$CURL_ERR"' EXIT

PUBLIC_URL="https://$PUBLIC_HOST"
RES=(--resolve "$ORIGIN_HOST:443:$ORIGIN_ADDR")
BASE="https://$ORIGIN_HOST"
# Public requests carry no --resolve unless the edge is pinned: DNS is the
# subject of that check. The pin exists for hosts whose own resolver lies about
# the public name (the CT's /etc/hosts), not to make a failure go away: curl
# still verifies the certificate against PUBLIC_HOST by name.
# Both names are pinned, not just the entry point: -L follows the legacy name's
# 301 to PUBLIC_HOST, and the redirect target has to be reachable too.
PIN=()
if [ -n "$EDGE_ADDR" ]; then
  PIN=(--resolve "$PUBLIC_HOST:443:$EDGE_ADDR" --resolve "$LEGACY_HOST:443:$EDGE_ADDR")
fi
case "$ORIGIN_ADDR" in
  127.0.0.1|localhost|::1) ON_ORIGIN=1 ;;
  *) ON_ORIGIN=0 ;;
esac

FAILS=0
fail() { echo "   FAIL: $*" >&2; FAILS=$((FAILS + 1)); }
skip() { echo "   skip $*"; }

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
  echo "   openssl s_client $ORIGIN_ADDR:443 ->" >&2
  tls_report "$ORIGIN_ADDR" "$ORIGIN_HOST"
  echo "FAIL: request to $2 did not complete (curl exit $1);
      a DNS, connection or certificate problem stops the run here" >&2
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

# A route that redirects has two halves worth asserting: where the redirect
# points (the contract) and that the target still answers 200 (the page). The
# 301 is not a failure, it is nginx normalising the path.
expect_redirect() { # want_location label url
  local want_loc=$1 label=$2 url=$3 out got loc
  out=$(curl -sS "${RES[@]}" -o /dev/null -w '%{http_code} %{redirect_url}' "$url" \
        2>"$CURL_ERR") || tls_fail $? "$url"
  got=${out%% *}; loc=${out#* }
  case "$got" in
    301|308)
      if [ "$loc" = "$want_loc" ]; then
        echo "   ok   $label ($got -> $loc)"
      else
        fail "$label: redirected to ${loc:-<none>}, want $want_loc"
      fi ;;
    *)
      fail "$label: expected 301 to $want_loc, got ${got:-<none>}" ;;
  esac
}

if [ "$ON_ORIGIN" = 1 ] && [ -z "$EDGE_ADDR" ]; then
  echo "   note on this host $PUBLIC_HOST resolves via /etc/hosts to the container itself:" >&2
  echo "        set TIKBOX_EDGE_ADDR=<web01 ip> to check the public path from here" >&2
fi
echo "0a. public entry point: $PUBLIC_HOST serves the app over a certificate valid for that name"
# One request to an SSO-exempt route proves DNS, the edge's TLS, the edge's
# proxy_pass to the CT, and the app in one shot. /healthz sits behind the
# forward-auth gate, so it cannot prove app liveness without a browser session;
# its gate is asserted separately in 0b.
PUB_RC=0
PUB_OUT=$(curl -sS "${PIN[@]}" --connect-timeout 5 --max-time 20 \
          -w $'\n%{http_code} %{ssl_verify_result}' \
          "$PUBLIC_URL/overlays/" 2>"$CURL_ERR") || PUB_RC=$?
if [ "$PUB_RC" -ne 0 ]; then
  cat "$CURL_ERR" >&2
  echo "   openssl s_client ${EDGE_ADDR:-$PUBLIC_HOST}:443 ->" >&2
  tls_report "${EDGE_ADDR:-$PUBLIC_HOST}" "$PUBLIC_HOST"
  fail "$PUBLIC_URL/overlays/ did not complete (curl exit $PUB_RC); DNS or the edge certificate is broken"
  PUB_CODE="" PUB_VERIFY=""
else
  PUB_BODY=${PUB_OUT%$'\n'*}
  read -r PUB_CODE PUB_VERIFY <<<"${PUB_OUT##*$'\n'}"
  if [ "$PUB_VERIFY" != 0 ]; then
    fail "certificate for $PUBLIC_HOST at the edge did not verify (ssl_verify_result=$PUB_VERIFY, want 0)"
    tls_report "${EDGE_ADDR:-$PUBLIC_HOST}" "$PUBLIC_HOST"
  fi
  if [ "$PUB_CODE" = 200 ]; then
    echo "   ok   $PUBLIC_HOST/overlays/ over the edge's certificate (200, verify 0)"
    # A 200 from something in the middle is not a deploy: require the app's page.
    case "$PUB_BODY" in
      *"<title>TikBox"*) echo "   ok   the body is the app's, not an edge error page" ;;
      *) fail "the 200 body is not a TikBox page: a middlebox 200 is not a deploy" ;;
    esac
  else
    fail "$PUBLIC_URL/overlays/ returned ${PUB_CODE:-<none>} through the edge, want 200"
  fi
fi

echo "0b. the public gate and the rename: $LEGACY_HOST moves to $PUBLIC_HOST, and /healthz is behind SSO"
# A 301 is the correct answer to a permanent move, not an outage: follow the
# chain and assert where it lands instead of failing on the redirect.
LEG_RC=0
LEG=$(curl -sS "${PIN[@]}" -L --max-redirs 5 --connect-timeout 5 --max-time 20 -o /dev/null \
      -w '%{http_code} %{num_redirects} %{url_effective}' \
      "https://$LEGACY_HOST/overlays/" 2>"$CURL_ERR") || LEG_RC=$?
if [ "$LEG_RC" -ne 0 ]; then
  cat "$CURL_ERR" >&2
  fail "$LEGACY_HOST/overlays/ did not complete (curl exit $LEG_RC)"
else
  read -r LEG_CODE LEG_HOPS LEG_URL <<<"$LEG"
  case "$LEG_URL" in
    "$PUBLIC_URL/"*)
      if [ "$LEG_CODE" = 200 ]; then
        echo "   ok   $LEGACY_HOST -> $PUBLIC_HOST in $LEG_HOPS hop(s), 200"
      else
        fail "$LEGACY_HOST moved to $LEG_URL but answered $LEG_CODE, want 200"
      fi ;;
    *)
      fail "$LEGACY_HOST/overlays/ ended at $LEG_URL ($LEG_CODE), want it served by $PUBLIC_HOST" ;;
  esac
fi

# Unauthenticated /healthz must be refused by the gate in front, not answered by
# the app: a 200 here would mean the edge vhost lost its forward-auth. This is
# what a public liveness check can honestly assert while SSO is in place.
GATE_RC=0
GATE=$(curl -sS "${PIN[@]}" --connect-timeout 5 --max-time 20 -o /dev/null \
       -w '%{http_code} %{redirect_url}' "$PUBLIC_URL/healthz" 2>"$CURL_ERR") || GATE_RC=$?
if [ "$GATE_RC" -ne 0 ]; then
  cat "$CURL_ERR" >&2
  fail "$PUBLIC_URL/healthz did not complete (curl exit $GATE_RC)"
else
  read -r GATE_CODE GATE_LOC <<<"$GATE"
  case "$GATE_CODE:$GATE_LOC" in
    302:*"/oauth2/start?rd="*)
      echo "   ok   /healthz is gated ($GATE_CODE -> ${GATE_LOC%%\?*})" ;;
    *)
      fail "/healthz answered $GATE_CODE (${GATE_LOC:-no redirect}), want 302 to the oauth2 gate" ;;
  esac
fi

# Origin checks send --resolve to ORIGIN_ADDR, so the CT's own certificate is
# the one they verify against: prove it chains to a trusted CA and names the
# CT's server_name before trusting a single status code below.
echo "0c. origin $ORIGIN_ADDR:443: certificate chains and names $ORIGIN_HOST (the CT's own name)"
ORIG_VERIFY=$(echo | openssl s_client -connect "$ORIGIN_ADDR:443" -servername "$ORIGIN_HOST" \
    -verify_return_error -CApath "$CACERT" 2>&1 \
  | grep -E 'Verify return code' | sed 's/^ *//')
case "$ORIG_VERIFY" in
  *"Verify return code: 0 (ok)"*)
    echo "   ok   chain verifies (Verify return code: 0 (ok))" ;;
  *)
    fail "origin certificate did not verify: ${ORIG_VERIFY:-<no handshake>}" ;;
esac
ORIG_SANS=$(echo | openssl s_client -connect "$ORIGIN_ADDR:443" -servername "$ORIGIN_HOST" \
    2>/dev/null | openssl x509 -noout -ext subjectAltName 2>/dev/null \
  | tail -n +2 | tr -d ' ')
case "$ORIG_SANS" in
  *"DNS:$ORIGIN_HOST"*)
    echo "   ok   names $ORIGIN_HOST (SANs: $ORIG_SANS)" ;;
  *)
    fail "origin certificate has no SAN for $ORIGIN_HOST (SANs: ${ORIG_SANS:-<none>})" ;;
esac
# The CT is not the terminator for the public name, so it must not be required
# to carry a SAN for it. That SAN lives on the edge's certificate, checked in 0a.
case "$ORIG_SANS" in
  *"DNS:$PUBLIC_HOST"*) echo "   note certificate also names $PUBLIC_HOST" ;;
  *) echo "   note $PUBLIC_HOST is absent from this cert by design: the edge terminates it" ;;
esac

echo "0d. repository deploy guard (deploy/preflight.sh --static)"
# The rule that the box is never overwritten must hold in the shipped tree, not
# only in the operator's memory: a hard reset discards the port-80 vhost, the
# in-place /etc/nftables.conf edits and any uncommitted work, with no warning.
PREFLIGHT="$(dirname "${BASH_SOURCE[0]}")/preflight.sh"
if [ ! -f "$PREFLIGHT" ]; then
  fail "deploy/preflight.sh is missing: the deploy guard cannot be skipped by deleting it"
elif PF_OUT=$(bash "$PREFLIGHT" --static 2>&1); then
  echo "   ok   no reset --hard deploy step in deploy/ or the deployment doc"
else
  printf '%s\n' "$PF_OUT" | sed 's/^/   /' >&2
  fail "deploy/ still advertises a hard reset as a deploy step; use git merge --ff-only"
fi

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
# /overlays without the slash is nginx's 301 to /overlays/. Assert both halves:
# the redirect is a contract (where it points) and the page behind it is 200.
expect_redirect "$BASE/overlays/" "overlays no-slash" "$BASE/overlays"
expect 200 "overlays index after redirect" -L "$BASE/overlays"

echo "3. overlay page"
expect 200 "overlay page" "$BASE/overlays/alerts"

echo "4. POST /api/alerts/test unauthenticated"
expect 401 "unauthenticated alerts/test" -X POST \
  -H 'Content-Type: application/json' -d '{}' "$BASE/api/alerts/test"

echo "5. POST /api/alerts/test authenticated (token read from .env, never printed)"
TOKEN=${TIKBOX_ADMIN_TOKEN:-}
[ -n "$TOKEN" ] || TOKEN=$(grep -m1 '^TIKBOX_ADMIN_TOKEN=' "$ENVF" 2>/dev/null | cut -d= -f2-)
if [ -z "$TOKEN" ]; then
  if [ "$ON_ORIGIN" = 1 ]; then
    fail "TIKBOX_ADMIN_TOKEN is empty or missing in $ENVF"
  else
    skip "authenticated alerts/test: no token in ${ENVF} here; set TIKBOX_ADMIN_TOKEN or run on the CT"
  fi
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

echo "7. direct forged-identity header rejection"
# web01 (10.200.4.12) is the only hop trusted to assert X-Auth-Request-Email.
# Direct requests to origin (such as from VLAN 53 or any non-web01 host) asserting
# the header must have it stripped by nginx. Without a valid operator cookie or
# trusted header, /settings must refuse with 403 Forbidden, never 200 OK.
expect 403 "forged owner identity header rejected" \
  -H "X-Auth-Request-Email: alex@vaninollc.com" \
  "$BASE/settings"

echo "8. listeners"
if [ "$ON_ORIGIN" = 1 ]; then
  for port in 443 8980; do
    if ss -tln 2>/dev/null | grep -q ":$port "; then
      echo "   ok   listening on :$port"
    else
      fail "nothing listening on :$port"
    fi
  done
else
  skip "listeners :443/:8980: needs ss on the CT; the API binds 127.0.0.1, so 8980 is unreachable from here by design"
fi

echo "9. deploy tree ownership"
# A root-owned path inside the checkout breaks the next deploy: `git reset --hard`
# rewrites tracked files in place and needs write access to every directory
# holding one, so it dies with "Permission denied" on a path nobody touched.
# This happens when a deploy extracts files as root (pct push + tar), which
# creates new directories as root even when the files inside land as alex.
# node_modules/ and .venv/ are ignored by git, so their ownership cannot break a
# reset; they are skipped to keep this check fast.
TREE=${VERIFY_ROOT:-/home/alex/TikBox}
if [ "$ON_ORIGIN" = 1 ]; then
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
else
  skip "deploy tree ownership: needs the CT's checkout at $TREE, not this machine's"
fi

echo "10. ingress firewall (443 only from web01 and the OBS host, no SSH)"
# nginx binds 0.0.0.0:443. With an empty ruleset every host on 10.100.0.0/22
# reaches the origin directly and skips web01's SSO, so this asserts the input
# chain is installed, scoped to the two callers that must work, matches the
# ruleset the deploy ships, and survives reboot. Read-only: nft list and grep.
FWCONF=${TIKBOX_FW_CONF:-/etc/nftables.conf}
FWFILE=$TREE/deploy/nftables-tikbox.conf
if [ "$ON_ORIGIN" != 1 ]; then
  skip "ingress firewall: needs nft on the CT itself"
elif ! command -v nft >/dev/null 2>&1; then
  fail "nft is not installed: nginx is listening on 443 with no ingress filter"
else
  # The boot-time file and the file the deploys ship must be the same ruleset,
  # or a reboot closes 443 differently from the running box. Readable by alex
  # (0644), so this half is honest even when nft below cannot be read.
  if [ -r "$FWFILE" ] && cmp -s "$FWCONF" "$FWFILE"; then
    echo "   ok   $FWCONF matches $FWFILE (a reboot loads the same ruleset)"
  else
    fail "$FWCONF is missing or differs from $FWFILE: a reboot would load a different ruleset"
  fi
  NFT_RC=0
  RULES=$(nft list chain inet filter input 2>&1) || NFT_RC=$?
  if [ "$NFT_RC" -ne 0 ]; then
    # nft needs CAP_NET_ADMIN. The operator runs this as alex, where nft cannot
    # read the chain at all; the old code fed the resulting error text to seven
    # regex assertions and reported a broken firewall. Distinguish the two
    # cases: cannot look (skip, with the reason) versus looked and empty (fail).
    if printf '%s\n' "$RULES" | grep -Eqi 'operation not permitted|permission denied|must be root'; then
      skip "ingress firewall: cannot read the ruleset as $(id -un) (nft: ${RULES%%$'\n'*}); re-run with sudo to assert it"
    else
      # Root, yet no chain: the ruleset is not loaded. This is the failure the
      # check exists to catch, so it is a failure, never a skip and never a pass.
      fail "ingress firewall: the ruleset is not loaded (nft: ${RULES%%$'\n'*})"
    fi
  else
    # Regex, not substring: nft prints a live rule's counters between "counter"
    # and "drop" ("counter packets 1 bytes 60 drop"), so "counter drop" never matches.
    fw_want() { # label regex
      if printf '%s\n' "$RULES" | grep -Eq -- "$2"; then
        echo "   ok   $1"
      else
        fail "$1: 'nft list chain inet filter input' does not match /$2/"
      fi
    }
    fw_want "input drops by default" 'policy drop'
    fw_want "loopback is accepted first" 'iifname "lo" accept'
    fw_want "443 accepts web01" 'tcp dport 443 ip saddr \{.*10\.200\.4\.12.*\} accept'
    fw_want "443 accepts the OBS host" 'tcp dport 443 ip saddr \{.*10\.100\.0\.200.*\} accept'
    fw_want "443 from every other source is dropped" 'tcp dport 443 counter.*drop'
    fw_want "80 accepts web01" 'tcp dport 80 ip saddr \{.*10\.200\.4\.12.*\} accept'
    fw_want "80 accepts the OBS rig" 'tcp dport 80 ip saddr \{.*10\.100\.0\.200.*\} accept'
    fw_want "80 from every other source is dropped" 'tcp dport 80 counter.*drop'
    fw_want "SSH 22 is dropped" 'tcp dport 22 counter.*drop'

    # Drift between the loaded chain and the shipped file: the assertions above
    # catch a missing rule, not an extra or altered one. nft reprints rules in its
    # own form (set members sorted, icmpv6 -> ipv6-icmp, live counters between
    # counter and drop), so normalise those and compare statements. A literal text
    # diff would fail forever on a correct ruleset, which is the bug this script
    # just stopped doing.
    fw_norm() {
      local l pre rest mid post out
      local -a mems
      while IFS= read -r l; do
        l=${l#"${l%%[![:space:]]*}"}
        l=${l%"${l##*[![:space:]]}"}
        l=${l%% comment \"*}
        l=$(printf '%s' "$l" | sed -E \
          's/counter packets [0-9]+ bytes [0-9]+/counter/g; s/ipv6-icmp/icmpv6/g; s/[[:space:]]+/ /g')
        [ -n "$l" ] || continue
        if [[ $l == *"{"*"}"* ]]; then
          pre=${l%%\{*}
          rest=${l#*\{}
          mid=${rest%%\}*}
          post=${rest#*\}}
          IFS=',' read -r -a mems <<< "$mid"
          out=$(for m in "${mems[@]}"; do
                  m=${m#"${m%%[![:space:]]*}"}
                  printf '%s\n' "${m%"${m##*[![:space:]]}"}"
                done | LC_ALL=C sort | paste -sd, - | sed 's/,/, /g')
          l="$pre{ $out }$post"
        fi
        printf '%s\n' "$l"
      done
    }
    fw_from_file() {
      awk '/^[[:space:]]*chain input \{/ { f = 1; next }
           f && /^[[:space:]]*\}/ { exit }
           f && !/^[[:space:]]*type filter hook/ { print }' "$FWFILE"
    }
    fw_from_live() {
      printf '%s\n' "$RULES" | awk '/type filter hook/ { f = 1; next }
           f && /^[[:space:]]*\}/ { exit }
           f { print }'
    }
    if [ ! -r "$FWFILE" ]; then
      fail "$FWFILE is missing: the ruleset tikbox.service loads on start is gone"
    else
      FWDRIFT=$(diff <(fw_from_file | fw_norm) <(fw_from_live | fw_norm))
      if [ -z "$FWDRIFT" ]; then
        echo "   ok   the loaded input chain matches $FWFILE"
      else
        fail "the loaded input chain differs from $FWFILE:"
        printf '%s\n' "$FWDRIFT" | sed 's/^/        /' >&2
      fi
    fi
  fi
fi

echo "11. plaintext overlay origin (port 80: overlays and read-only API only)"
# The :80 listener is firewalled to two sources, so assert it only from a host
# that can reach it: the CT itself (loopback is accepted by the ruleset) or the
# rig (10.100.0.200). The decision is about where this script *runs from*, not
# about ORIGIN_ADDR: from the rig the target is the CT (10.100.0.46), which is
# not itself in the allow-list, so testing the target would skip the check on
# the one host that can exercise it. Anywhere else a timeout is the firewall
# doing its job and says nothing about the config, so skip rather than fail.
HOST_IPS=" $( { ip -4 -o addr show scope global 2>/dev/null |
                awk '{print $4}' | cut -d/ -f1; hostname -I 2>/dev/null; } |
              tr '\n' ' ') "
case "$ORIGIN_ADDR" in
  127.0.0.1|localhost|::1) HTTP_CHECK=1 ;;
  *)
    case "$HOST_IPS" in
      *" 10.100.0.200 "*|*" 10.200.4.12 "*) HTTP_CHECK=1 ;;
      *) HTTP_CHECK=0 ;;
    esac ;;
esac
if [ "$HTTP_CHECK" != 1 ]; then
  skip "plaintext overlay origin: $HOST_IPS is outside the firewall scope (run on the CT or the rig)"
else
  HTTP_BASE="http://$ORIGIN_ADDR"
  # No --resolve and no TLS here on purpose: the subject is the plain listener.
  hcode() {
    local out rc=0
    out=$(curl -sS --max-time 10 -o /dev/null -w '%{http_code}' "$@" 2>"$CURL_ERR") || rc=$?
    if [ "$rc" -ne 0 ]; then
      cat "$CURL_ERR" >&2
      fail "plain-HTTP request did not complete (curl exit $rc): $*"
      return 1
    fi
    printf '%s' "$out"
  }
  hexpect() { # want label curl args...
    local want=$1 label=$2 got
    shift 2
    got=$(hcode "$@") || return 0
    if [ "$got" = "$want" ]; then
      echo "   ok   $label ($got)"
    else
      fail "$label: expected $want, got ${got:-<none>}"
    fi
  }
  hexpect 200 "plaintext healthz" "$HTTP_BASE/healthz"
  hexpect 200 "plaintext overlay page" "$HTTP_BASE/overlays/mostlikes?stream=default"
  hexpect 200 "plaintext leaderboard" \
    "$HTTP_BASE/api/overlay/leaderboard?metric=likes&stream=default"
  hexpect 200 "plaintext visibility" "$HTTP_BASE/api/overlay/visibility"
  # The operator event log and its read-only data call. The page is a diagnostic
  # view of stored events; /api/events only reads. Both are exact matches, so
  # the POST refusals and the subpath 404s below are the point of this block:
  # the allow-list must not widen into a prefix.
  hexpect 200 "plaintext event log page" "$HTTP_BASE/events"
  hjson() { # label url
    local label=$1 url=$2 body rc=0 code
    body=$(curl -sS --max-time 10 -w '\n%{http_code}' "$url" 2>"$CURL_ERR") || rc=$?
    if [ "$rc" -ne 0 ]; then
      cat "$CURL_ERR" >&2
      fail "$label: request did not complete (curl exit $rc)"
      return 0
    fi
    code=${body##*$'\n'}
    body=${body%$'\n'*}
    if [ "$code" != 200 ]; then
      fail "$label: expected 200, got $code"
    elif ! printf '%s' "$body" | python3 -c 'import json,sys; json.load(sys.stdin)' 2>/dev/null; then
      fail "$label: 200 but the body is not JSON"
    else
      echo "   ok   $label (200 JSON)"
    fi
  }
  # The admin nav manifest: one JSON body on both listeners, but the scheme the
  # proxy reports selects the link set. On :80 that must be the short one --
  # /settings 404s here, so a nav that offered it would be a dead link.
  hjson "plaintext admin nav is JSON" "$HTTP_BASE/admin-nav"
  if curl -fsS --max-time 10 "$HTTP_BASE/admin-nav" 2>/dev/null | grep -q '"/settings"'; then
    fail "plaintext admin nav offers /settings, which this listener answers 404"
  else
    echo "   ok   plaintext admin nav keeps to the lan set"
  fi
  hslist() { # label url -- JSON array whose rows carry exactly id+enabled
    local label=$1 url=$2 body rc=0
    body=$(curl -sS --max-time 10 "$url" 2>"$CURL_ERR") || rc=$?
    if [ "$rc" -ne 0 ]; then
      cat "$CURL_ERR" >&2
      fail "$label: request did not complete (curl exit $rc)"
      return 0
    fi
    if printf '%s' "$body" | python3 -c '
import json, sys
data = json.load(sys.stdin)
assert isinstance(data, list), "body is not a JSON array"
for row in data:
    assert isinstance(row, dict), "row is not an object"
    assert set(row) == {"id", "enabled"}, "fields %r, want id+enabled" % sorted(row)
    assert isinstance(row["id"], str) and row["id"], "id is not a non-empty string"
    assert isinstance(row["enabled"], bool), "enabled is not a boolean"
' 2>/dev/null; then
      echo "   ok   $label"
    else
      fail "$label: body is not a list of {id, enabled} rows"
    fi
  }
  hws() { # label url -- expect the HTTP upgrade to be answered, never 404
    local label=$1 url=$2 hdr rc=0 code
    hdr=$(mktemp) || { fail "$label: mktemp failed"; return 0; }
    curl -sS --max-time 5 -D "$hdr" \
      -H 'Connection: Upgrade' -H 'Upgrade: websocket' \
      -H 'Sec-WebSocket-Version: 13' \
      -H "Sec-WebSocket-Key: $(head -c 16 /dev/urandom | base64)" \
      "$url" >/dev/null 2>"$CURL_ERR" || rc=$?
    # A 101 leaves the socket open, so curl exits non-zero; the status line in
    # the header dump is the evidence, not the exit code.
    code=$(awk 'NR==1 {print $2; exit}' "$hdr" 2>/dev/null)
    rm -f "$hdr"
    if [ "$code" = 101 ]; then
      echo "   ok   $label (101 Switching Protocols)"
    elif [ -z "$code" ]; then
      cat "$CURL_ERR" >&2
      fail "$label: no HTTP status line (curl exit $rc)"
    else
      fail "$label: expected 101, got $code"
    fi
  }
  hjson "plaintext events API" "$HTTP_BASE/api/events?limit=1"
  # The event log's stream picker. Public and read-only: id + enabled only, so
  # the second check is the contract -- a handle or a setting appearing here
  # would mean the list left its read-only audience.
  hjson "plaintext overlay stream list" "$HTTP_BASE/api/overlay/streams"
  hslist "plaintext stream list carries only id+enabled" "$HTTP_BASE/api/overlay/streams"
  # Totals for the event log header. The body is a JSON object; 200 + valid
  # JSON is the contract, and the POST refusal below proves the method gate.
  hjson "plaintext event summary" "$HTTP_BASE/api/overlay/event-summary?window=day"
  # Live push for the log. Without this route the page renders history and then
  # stays disconnected; 101 is the pass, and any other code is named in the
  # failure so a 404 (route missing) is distinguishable from a 400/502 (headers
  # missing in the proxy).
  hws "plaintext /ws upgrades" "$HTTP_BASE/ws"
  hexpect 403 "plaintext refuses POST /events" -X POST "$HTTP_BASE/events"
  hexpect 403 "plaintext refuses POST /api/events" -X POST "$HTTP_BASE/api/events"
  hexpect 404 "plaintext refuses /events/log (exact match only)" "$HTTP_BASE/events/log"
  hexpect 404 "plaintext refuses /api/events/foo (exact match only)" "$HTTP_BASE/api/events/foo"
  # Admin and mutating surfaces must not exist on 80 at all. 404 (no route) or
  # 403 (method denied inside an allowed location) are both refusals; anything
  # 2xx/3xx would be a leak.
  for p in /settings /api/streams /api/points /ingest /api/alerts/test /api/overlay/settings; do
    hexpect 404 "plaintext refuses $p" "$HTTP_BASE$p"
  done
  hexpect 404 "plaintext refuses POST /api/overlay/leaderboard/reset" \
    -X POST "$HTTP_BASE/api/overlay/leaderboard/reset"
  hexpect 403 "plaintext refuses POST /api/overlay/visibility" \
    -X POST "$HTTP_BASE/api/overlay/visibility"
  hexpect 403 "plaintext refuses POST /api/overlay/streams" \
    -X POST "$HTTP_BASE/api/overlay/streams"
  hexpect 403 "plaintext refuses POST /api/overlay/event-summary" \
    -X POST "$HTTP_BASE/api/overlay/event-summary"
  hexpect 403 "plaintext refuses POST /ws" -X POST "$HTTP_BASE/ws"
  hexpect 403 "plaintext refuses POST to an overlay page" \
    -X POST "$HTTP_BASE/overlays/mostlikes"
  hexpect 403 "plaintext refuses POST /admin-nav" -X POST "$HTTP_BASE/admin-nav"
fi

if [ "$FAILS" -ne 0 ]; then
  echo "FAILED: $FAILS check(s)" >&2
  exit 1
fi
echo "all checks passed"
