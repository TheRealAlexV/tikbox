#!/usr/bin/env bash
# =============================================================================
# TikBox — Proxmox LXC provisioning
# -----------------------------------------------------------------------------
# Plans by default: prints every command it would run and changes nothing.
#
#   sudo ./provision-ct.sh \
#     --ctid 147 --ip 10.100.0.47/22 --gateway 10.100.0.1 \
#     --template local:vztmpl/ubuntu-24.04-standard_24.04-2_amd64.tar.zst
#   # read the plan, then repeat with --apply
#
# Identity is input, never a default. --ctid, --ip, --gateway and --template have
# no fallback on purpose. An earlier revision defaulted to CT 112 at 10.100.0.12
# on a Debian 12 template, and that build is wrong three ways over:
#   * 112 is mcp-gateway on pve04
#   * 10.100.0.12 is intweb01 (CT 301)
#   * Debian 12 ships Python 3.11, the units run a 3.12 venv, so the API cannot start
# The host that actually shipped is CT 146, 10.100.0.46/22, on Ubuntu 24.04.
#
# Source transport: this checkout is pushed into the CT as a tar stream. There is
# no git remote on this repo and the container gets no SSH key, so a clone could
# only ever fail on "Host key verification failed" with no TTY to accept a
# fingerprint. --src names the checkout; it defaults to the one this script lives
# in. Preflight proves the tree is present and complete before the id is spent.
#
# Preflight runs in both modes and aborts on: an allocated CT id (`pct list` plus
# the cluster resource view), an address already present in any /etc/pve lxc or
# qemu config or answering ping, a gateway outside the address's subnet, a bridge
# or storage this node does not have, a resolver that is not IPv4, a template that
# is not Ubuntu 24.04 or is not present on its storage, and a source tree that is
# missing or incomplete.
#
# Template: the only Ubuntu 24.04 template on this cluster (confirmed 2026-11-24)
# is local:vztmpl/ubuntu-24.04-standard_24.04-2_amd64.tar.zst on pve01's `local`
# storage. `local` is per-node, so run this on the node that holds it. Confirm:
#   pveam list local | grep ubuntu-24.04
#
# Non-interactive throughout: DEBIAN_FRONTEND=noninteractive, apt-get -y, no prompt.
# =============================================================================
set -euo pipefail
export DEBIAN_FRONTEND=noninteractive

section() { printf '\n== %s ==\n' "$*"; }
log()     { printf '%s\n' "$*"; }
die()     { printf 'FATAL: %s\n' "$*" >&2; exit 1; }

# >>> testable — one block, no side effects at definition time. The assertion
# harness in the repair report extracts this block by its markers and sources it,
# so every check below can be shown failing on a bad value and passing on a good
# one without touching a container.
is_ipv4() {
  local o
  [[ "${1-}" =~ ^([0-9]{1,3})\.([0-9]{1,3})\.([0-9]{1,3})\.([0-9]{1,3})$ ]] || return 1
  for o in "${BASH_REMATCH[@]:1}"; do (( o <= 255 )) || return 1; done
}

ipv4_to_int() { # a.b.c.d -> unsigned integer
  local a b c d
  IFS=. read -r a b c d <<<"$1"
  printf '%s' "$(( (a << 24) | (b << 16) | (c << 8) | d ))"
}

ipv4_network() { # addr prefix -> dotted network address
  local ip mask net
  ip=$(ipv4_to_int "$1") || return 1
  (( $2 == 0 )) && { printf '0.0.0.0'; return 0; }
  mask=$(( (0xFFFFFFFF << (32 - $2)) & 0xFFFFFFFF ))
  net=$(( ip & mask ))
  printf '%d.%d.%d.%d' $(( (net >> 24) & 255 )) $(( (net >> 16) & 255 )) \
                      $(( (net >> 8) & 255 ))  $(( net & 255 ))
}

# A gateway outside the address's subnet passes every other check and then dies at
# apt with no route, after the id is spent. Masked compare, not string prefix.
ipv4_same_subnet() { # addr gateway prefix
  local ip gw mask
  ip=$(ipv4_to_int "$1") || return 1
  gw=$(ipv4_to_int "$2") || return 1
  (( $3 >= 1 && $3 <= 32 )) || return 1
  mask=$(( (0xFFFFFFFF << (32 - $3)) & 0xFFFFFFFF ))
  (( (ip & mask) == (gw & mask) ))
}

bridge_exists() { # bridge name
  ip link show "$1" >/dev/null 2>&1
}

# Storage must exist on this node, be active and have room for $2 GB. Prints why
# it refused; the caller turns that into a fatal message.
storage_has_room() { # storage name, gigabytes
  local name=$1 gb=$2 want line status avail out
  out=$(pvesm status 2>/dev/null) || { printf 'pvesm status failed — cannot read storage status'; return 1; }
  line=$(awk -v n="$name" 'NR > 1 && $1 == n { print; exit }' <<<"$out")
  if [[ -z "$line" ]]; then
    printf "storage '%s' is not on this node (have: %s)" "$name" \
      "$(awk 'NR > 1 { printf "%s ", $1 }' <<<"$out")"
    return 1
  fi
  status=$(awk '{ print $3 }' <<<"$line")
  avail=$(awk '{ print $6 }' <<<"$line")
  [[ "$status" == active ]] || { printf "storage '%s' is %s, not active" "$name" "$status"; return 1; }
  # pvesm's Available column is KiB, not bytes: convert the request to KiB so the
  # two sides compare in the same unit.
  want=$(( gb * 1024 * 1024 ))
  (( ${avail:-0} >= want )) \
    || { printf "storage '%s' has %s KiB free, %s GB needs %s KiB" "$name" "${avail:-0}" "$gb" "$want"; return 1; }
}

# --apply only: once `pct create` has succeeded, any later failure strands a real
# container holding the id and the address. The next run's own preflight then
# rejects that id as already allocated, which burns it permanently. Print the exact
# recovery command once, and nothing at all on success.
CT_CREATED=0
APPLY_DONE=0
on_apply_abort() {
  local rc=$?
  trap - ERR EXIT
  (( APPLY )) || return 0
  (( CT_CREATED )) || return 0
  (( APPLY_DONE )) && return 0
  printf '\n' >&2
  printf 'FATAL: provisioning aborted (status %s) after CT %s was created.\n' "$rc" "$CTID" >&2
  printf 'The id %s and the address %s are still held by that container.\n' "$CTID" "$CT_IP" >&2
  printf 'Nothing else frees them, and the next run preflight will reject both.\n\n' >&2
  printf 'Recover with:\n\n    pct destroy %s\n\n' "$CTID" >&2
  printf 'Then re-run this script with the same arguments.\n' >&2
  return 0
}
# <<< testable

usage() {
  cat <<'USAGE'
TikBox Proxmox LXC provisioning. Plans by default; --apply to act.

Usage:
  provision-ct.sh --ctid <id> --ip <addr/prefix> --gateway <gw> \
                  --template <volid> [options]

Required, no defaults (the script will not guess identity):
  --ctid <id>             CT id, 100-999999999, must be free cluster-wide
  --ip <a.b.c.d/prefix>   CT address with prefix; must not be in use
  --gateway <a.b.c.d>     default gateway in the same subnet
  --template <volid>      Ubuntu 24.04 template present on its storage, e.g.
                          local:vztmpl/ubuntu-24.04-standard_24.04-2_amd64.tar.zst
                          (only Ubuntu 24.04 is accepted: the systemd units run a
                          Python 3.12 venv and no older base has 3.12)

Options (default in parentheses):
  --node <node>           node that hosts the CT (the node you run on)
  --hostname <name>       CT hostname (tikbox)
  --disk <gb>             rootfs size (8)
  --cores <n>             cores (4)
  --memory <mb>           RAM (4096)
  --storage <name>        rootfs storage (ceph-ssd)
  --bridge <name>         bridge (vmbr0)
  --dns <addr>            resolver pinned in the CT (10.100.0.2), IPv4 only
  --search <domain>       search domain (vaninollc.com)
  --src <dir>             host checkout pushed into the CT (the checkout this
                          script lives in)
  --apply                 create and configure the CT
  --dry-run               print the plan and change nothing (default)
  -h, --help              this text

The four required values can also come from the environment: CTID, CT_IP,
CT_GATEWAY, TEMPLATE. Unset means abort; there is no fallback value.

Source transport: the tree at --src is tarred and pushed with `pct push --user 1000
--group 1000 --perms 644`; there is no clone, no remote and no deploy key. The CT's
$REPO_DIR is a plain file copy, not a git checkout. --src must be a complete TikBox
checkout (backend/, ingest/, deploy/, .env.example) or preflight aborts before the
CT is created. The lockfile lives at the repo root (package.json is a workspace root),
so the install is a single `npm ci --omit=dev` at the root when the tree carries
`package-lock.json` and `npm install --omit=dev` at the root when it does not.

Preflight checks run with or without --apply:
  * CT id against `pct list` and `pvesh get /cluster/resources`
  * address against every /etc/pve/lxc/*.conf and /etc/pve/qemu-server/*.conf,
    plus a ping probe for hosts Proxmox does not manage
  * template against `pveam list <storage>`, and it must be Ubuntu 24.04

Examples:
  sudo ./provision-ct.sh --ctid 147 --ip 10.100.0.47/22 --gateway 10.100.0.1 \
      --template local:vztmpl/ubuntu-24.04-standard_24.04-2_amd64.tar.zst
  sudo ./provision-ct.sh --ctid 147 --ip 10.100.0.47/22 --gateway 10.100.0.1 \
      --template local:vztmpl/ubuntu-24.04-standard_24.04-2_amd64.tar.zst --apply
USAGE
}

# --- Mode and flags ---------------------------------------------------------
APPLY=0
CTID="${CTID:-}"
CT_IP="${CT_IP:-}"
CT_GATEWAY="${CT_GATEWAY:-}"
TEMPLATE="${TEMPLATE:-}"

set_opt() { # flag value
  case "$1" in
    --ctid)     CTID="$2" ;;
    --ip)       CT_IP="$2" ;;
    --gateway)  CT_GATEWAY="$2" ;;
    --template) TEMPLATE="$2" ;;
    --node)     PVE_NODE="$2" ;;
    --hostname) CT_HOSTNAME="$2" ;;
    --disk)     DISK_GB="$2" ;;
    --cores)    CORES="$2" ;;
    --memory)   MEMORY_MB="$2" ;;
    --storage)  STORAGE="$2" ;;
    --bridge)   BRIDGE="$2" ;;
    --dns)      CT_DNS="$2" ;;
    --src)      SRC_DIR="$2" ;;
    --search)   CT_SEARCH="$2" ;;
    *) die "internal: unhandled option $1" ;;
  esac
}

while (( $# )); do
  case "$1" in
    -h|--help) usage; exit 0 ;;
    --apply)   APPLY=1; shift ;;
    --dry-run) APPLY=0; shift ;;
    --*=*)     set_opt "${1%%=*}" "${1#*=}"; shift ;;
    --ctid|--ip|--gateway|--template|--node|--hostname|--disk|--cores|--memory|--storage|--bridge|--dns|--src|--search)
      (( $# >= 2 )) || die "$1 needs a value"
      set_opt "$1" "$2"; shift 2 ;;
    *) die "unknown argument: $1 (try --help)" ;;
  esac
done

# --- Tunables (environment or flag; none of these is identity) --------------
PVE_NODE="${PVE_NODE:-$(hostname -s)}"       # node that hosts the CT
CT_HOSTNAME="${CT_HOSTNAME:-tikbox}"
STORAGE="${STORAGE:-ceph-ssd}"
DISK_GB="${DISK_GB:-8}"
CORES="${CORES:-4}"
MEMORY_MB="${MEMORY_MB:-4096}"
SWAP_MB="${SWAP_MB:-512}"
BRIDGE="${BRIDGE:-vmbr0}"
CT_DNS="${CT_DNS:-10.100.0.2}"
CT_SEARCH="${CT_SEARCH:-vaninollc.com}"
REPO_DIR="${REPO_DIR:-/home/alex/TikBox}"    # path inside the CT
# The source is pushed from this checkout: this repo has no remote and the CT gets
# no SSH key, so `git clone` cannot work here and would only fail late.
_script_dir="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
SRC_DIR="${SRC_DIR:-$(cd "${_script_dir}/.." && pwd)}"
CT_USER="${CT_USER:-alex}"

# --- 1. Required identity, then shape validation ----------------------------
section "1. Inputs"

[[ -n "$CTID" ]]       || die "CT id missing. Pass --ctid <id> or set CTID=<id>; there is no default because a stale default is what built the wrong machine."
[[ -n "$CT_IP" ]]      || die "address missing. Pass --ip <a.b.c.d/prefix> or set CT_IP=<a.b.c.d/prefix>; there is no default."
[[ -n "$CT_GATEWAY" ]] || die "gateway missing. Pass --gateway <a.b.c.d> or set CT_GATEWAY=<a.b.c.d>; there is no default."
[[ -n "$TEMPLATE" ]]   || die "template missing. Pass --template <storage>:vztmpl/<file> or set TEMPLATE=...; there is no default."

[[ "$CTID" =~ ^[1-9][0-9]{2,8}$ ]] \
  || die "CT id '$CTID' is not a valid id (digits, 100-999999999)."

[[ "$CT_IP" == */* ]] || die "address '$CT_IP' must carry its prefix, e.g. 10.100.0.46/22."
IP_ADDR="${CT_IP%/*}"
IP_PREFIX="${CT_IP#*/}"
is_ipv4 "$IP_ADDR" || die "address '$CT_IP' is not a valid IPv4 address."
[[ "$IP_PREFIX" =~ ^[0-9]{1,2}$ ]] || die "prefix '/$IP_PREFIX' in '$CT_IP' is not a number."
(( IP_PREFIX >= 8 && IP_PREFIX <= 32 )) || die "prefix '/$IP_PREFIX' in '$CT_IP' is out of range (8-32)."

is_ipv4 "$CT_GATEWAY" || die "gateway '$CT_GATEWAY' is not a valid IPv4 address."

# The resolver goes straight into `pct create --nameserver`, which takes one IPv4
# literal. Validated with the same predicate as everything else, not by trust.
is_ipv4 "$CT_DNS" \
  || die "resolver '$CT_DNS' is not an IPv4 address. --nameserver takes one address, e.g. 10.100.0.2."

# 10.100.0.47/22 with gateway 10.100.10.1 passes every other check today and then
# dies at apt with no route. Compare masked, not by string prefix.
ipv4_same_subnet "$IP_ADDR" "$CT_GATEWAY" "$IP_PREFIX" \
  || die "gateway $CT_GATEWAY is outside $CT_IP's subnet $(ipv4_network "$IP_ADDR" "$IP_PREFIX")/$IP_PREFIX. The CT would come up with no route and apt would fail after the id was spent."

tpl_re='^[A-Za-z0-9._-]+:vztmpl/[^[:space:]]+\.tar\.(zst|xz|gz)$'
[[ "$TEMPLATE" =~ $tpl_re ]] \
  || die "template '$TEMPLATE' is not a storage volume id, e.g. local:vztmpl/ubuntu-24.04-standard_24.04-2_amd64.tar.zst."
[[ "${TEMPLATE##*/}" == ubuntu-24.04* ]] \
  || die "template '$TEMPLATE' is not Ubuntu 24.04. Debian 12 ships Python 3.11 and the systemd units run a 3.12 venv, so a non-24.04 base cannot start the API."

[[ "$DISK_GB"   =~ ^[0-9]+$ ]] || die "--disk '$DISK_GB' is not a number."
[[ "$CORES"     =~ ^[0-9]+$ ]] || die "--cores '$CORES' is not a number."
[[ "$MEMORY_MB" =~ ^[0-9]+$ ]] || die "--memory '$MEMORY_MB' is not a number."
(( DISK_GB > 0 && CORES > 0 && MEMORY_MB >= 512 )) \
  || die "resources out of range: disk=${DISK_GB}GB cores=${CORES} memory=${MEMORY_MB}MB."

log "  CT id      : $CTID"
log "  address    : $CT_IP  gateway $CT_GATEWAY"
log "  template   : $TEMPLATE"
log "  node       : $PVE_NODE"

# --- 2. Preflight: nothing may collide --------------------------------------
section "2. Preflight"

command -v pct   >/dev/null || die "pct not found — run this on a Proxmox node."
command -v pvesh >/dev/null || die "pvesh not found — run this on a Proxmox node."
command -v pveam >/dev/null || die "pveam not found — run this on a Proxmox node."

# 2a. CT id: local view first, then the cluster-wide resource view.
if pct list 2>/dev/null | awk 'NR > 1 { print $1 }' | grep -qx "$CTID"; then
  local_owner=$(pct list 2>/dev/null | awk -v id="$CTID" '$1 == id { print $3 }' || true)
  die "CT id $CTID is already allocated on $PVE_NODE: ${local_owner:-unknown}. Pick a free id."
fi

cluster_json=$(pvesh get /cluster/resources --type vm --output-format json) \
  || die "cannot read the cluster resource view (pvesh get /cluster/resources); refusing to guess whether $CTID is free."

# The whole resource list comes back as one JSON line; split it so one object,
# and with it the owner of a colliding id, can be read out.
# shellcheck disable=SC2001  # a nested ${//} here would be unreadable
cluster_objs=$(sed 's/},{/}\n{/g' <<<"$cluster_json")
conflict=$(grep -E "\"vmid\":${CTID}(,|\})" <<<"$cluster_objs" | head -1 || true)
if [[ -n "$conflict" ]]; then
  c_name=$(grep -oE '"name":"[^"]*"' <<<"$conflict" | head -1 | cut -d'"' -f4 || true)
  c_node=$(grep -oE '"node":"[^"]*"' <<<"$conflict" | head -1 | cut -d'"' -f4 || true)
  die "CT id $CTID is already allocated: ${c_name:-unnamed} on ${c_node:-unknown node}. Pick a free id."
fi
log "  ok: CT id $CTID is free cluster-wide"

# 2b. Address: the address fields of every config the cluster manages, then a
# probe for hosts Proxmox does not manage. /etc/pve/lxc is a symlink to
# nodes/<this node>/lxc, so only the per-node trees see the whole cluster; the
# legacy dirs are the fallback for older layouts. Comments are ignored: a CT that
# merely mentions the address in a note is not holding it.
shopt -s nullglob
cluster_confs=(/etc/pve/nodes/*/lxc/*.conf /etc/pve/nodes/*/qemu-server/*.conf)
(( ${#cluster_confs[@]} > 0 )) || cluster_confs=(/etc/pve/lxc/*.conf /etc/pve/qemu-server/*.conf)
conf_hits=()
for f in "${cluster_confs[@]}"; do
  assigned=$(awk -v addr="$IP_ADDR" '
    /^(net[0-9]+|ipconfig[0-9]+):/ {
      line = $0
      while (match(line, /ip=[0-9]+\.[0-9]+\.[0-9]+\.[0-9]+(\/[0-9]+)?/)) {
        v = substr(line, RSTART + 3, RLENGTH - 3)
        sub(/\/.*/, "", v)
        if (v == addr) { print $0; exit }
        line = substr(line, RSTART + RLENGTH)
      }
    }' "$f" || true)
  if [[ -n "$assigned" ]]; then
    conf_host=$(awk -F': ' '/^hostname:/ { print $2; exit }' "$f" || true)
    conf_hits+=("${f%.conf}${conf_host:+ (${conf_host})} -> ${assigned}")
  fi
done
shopt -u nullglob

if (( ${#conf_hits[@]} > 0 )); then
  die "address $IP_ADDR is already in use: ${conf_hits[*]}. Pick a free address."
fi

if command -v ping >/dev/null; then
  if ping -c 1 -W 1 -q "$IP_ADDR" >/dev/null 2>&1; then
    die "address $IP_ADDR answers ping — something outside this cluster's config files already holds it. Pick a free address."
  fi
  log "  ok: address $IP_ADDR is unused (no config hit, no ping reply)"
else
  log "  ok: address $IP_ADDR is unused (no config hit; ping unavailable, ICMP check skipped)"
fi

# 2c. Template: it must actually be on the storage its volid names.
tpl_store="${TEMPLATE%%:*}"
tpl_file="${TEMPLATE##*/}"
if ! pveam list "$tpl_store" 2>/dev/null | grep -qF "$TEMPLATE"; then
  die "template $TEMPLATE is not on storage '$tpl_store' of $PVE_NODE. Download it here: pveam download $tpl_store $tpl_file  (or point --template at a node that already holds it — 'local' is per-node)."
fi
log "  ok: template present on storage '$tpl_store'"

# 2d. Node resources. Both are node-local and both otherwise fail after the id is
# spent: `pct create` refuses an unknown bridge or storage, and a full storage
# refuses the rootfs. Checking here keeps a failed run cheap.
bridge_exists "$BRIDGE" \
  || die "bridge '$BRIDGE' does not exist on $PVE_NODE. Present: $(ip -o link show type bridge 2>/dev/null | awk -F': ' '{ print $2 }' | paste -sd', ' -)."

storage_reason=$(storage_has_room "$STORAGE" "$DISK_GB") \
  || die "storage '$STORAGE' cannot host a ${DISK_GB}GB rootfs: $storage_reason"
log "  ok: bridge $BRIDGE exists; storage $STORAGE is active with room for ${DISK_GB}GB"

# 2e. Source tree. Section 8 pushes this checkout into the CT; there is no remote
# and no deploy key, so a missing or partial tree is the one failure that would
# otherwise land at step 8 with the container already built.
[[ -d "$SRC_DIR" ]] \
  || die "source tree '$SRC_DIR' does not exist. Pass --src <dir> pointing at a TikBox checkout."
for _src_file in backend/requirements.txt ingest/package.json .env.example \
                 deploy/tikbox.service deploy/tikbox-ingest.service; do
  [[ -f "$SRC_DIR/$_src_file" ]] \
    || die "source tree '$SRC_DIR' is incomplete: $_src_file is missing. Pass --src <dir> at a full checkout."
done
unset _src_file
log "  ok: source tree $SRC_DIR is complete"
if [[ ! -f "$SRC_DIR/package-lock.json" ]]; then
  log "  note: package-lock.json is not in the source tree — section 8 falls back to 'npm install --omit=dev'. Commit the root lockfile to make 'npm ci' honest."
fi

# --- Plan -------------------------------------------------------------------
echo
if (( APPLY )); then
  section "Applying: CT $CTID ($CT_HOSTNAME) on $PVE_NODE"
else
  section "Dry run — the plan, nothing is changed"
fi
log "  Node      : $PVE_NODE"
log "  CT id     : $CTID"
log "  Hostname  : $CT_HOSTNAME"
log "  Address   : $CT_IP  gateway $CT_GATEWAY  dns $CT_DNS  search $CT_SEARCH"
log "  Template  : $TEMPLATE"
log "  Disk      : ${DISK_GB}G on $STORAGE (rootfs, unprivileged)"
log "  CPU / RAM : $CORES cores / ${MEMORY_MB}MB RAM / ${SWAP_MB}MB swap"
log "  Bridge    : $BRIDGE  features nesting=1,keyctl=1"
log "  Preflight : id free, address free, gateway in subnet, template present"
log "  Bridge/storage: $BRIDGE / $STORAGE (${DISK_GB}G)"
log "  Source    : $SRC_DIR -> pushed to $REPO_DIR (no clone, no remote)"

create_cmd=(pct create "$CTID" "$TEMPLATE"
  --hostname "$CT_HOSTNAME"
  --cores "$CORES"
  --memory "$MEMORY_MB"
  --swap "$SWAP_MB"
  --rootfs "${STORAGE}:${DISK_GB}"
  --net0 "name=eth0,bridge=${BRIDGE},ip=${CT_IP},gw=${CT_GATEWAY}"
  --nameserver "$CT_DNS"
  --searchdomain "$CT_SEARCH"
  --features "nesting=1,keyctl=1"
  --unprivileged 1
  --onboot 1
  --ostype ubuntu)

# Runs a shell string inside the CT, or prints it in dry-run.
step() { # description, command
  if (( APPLY )); then
    log "  -> $1"
    pct exec "$CTID" -- bash -c "$2"
  else
    log "  * $1"
    log "      pct exec $CTID -- bash -c '$2'"
  fi
}

# Asserts a command's output. In dry-run it states the assertion only.
assert_contains() { # description, command, expected substring
  local got
  if (( APPLY )); then
    got=$(pct exec "$CTID" -- bash -c "$2" 2>&1) \
      || die "$1: '$2' failed — $got"
    [[ "$got" == *"$3"* ]] || die "$1: got '$got', expected to contain '$3' — refusing to continue."
    log "  ok: $1 ($got)"
  else
    log "  ! assert $1: output must contain '$3', else the script aborts"
  fi
}

wait_for_ct() {
  local tries=0
  until pct exec "$CTID" -- true 2>/dev/null; do
    tries=$((tries + 1))
    (( tries < 30 )) || die "CT $CTID did not accept exec within 30s"
    sleep 1
  done
}

# The container has no remote and no SSH key, so the source travels as a tar
# stream from this checkout. .git and .venv are build noise, data/ is host state,
# and .env is excluded so no secret ever lands in the archive — the CT seeds its
# own .env from .env.example.
push_tree() { # host checkout -> $REPO_DIR in the CT
  local tarball="/tmp/tikbox-src-${CTID}.tar.gz"
  local -a exclude=(
    --exclude=./.git --exclude=./.venv --exclude=node_modules
    --exclude=__pycache__ --exclude=.pytest_cache --exclude=./data
    --exclude=./.env --exclude='*.log'
  )
  if (( APPLY )); then
    log "  -> push the source tree from $SRC_DIR"
    tar -C "$SRC_DIR" -czf "$tarball" "${exclude[@]}" . \
      || die "cannot archive the source tree at $SRC_DIR"
    # A leftover archive from an earlier run would satisfy the arrival guard
    # below, so clear the destination first: the postcondition must be this
    # run's archive, never merely "an archive exists".
    pct exec "$CTID" -- rm -f /tmp/tikbox-src.tar.gz \
      || { rm -f "$tarball"; die "cannot clear a stale archive from CT $CTID"; }
    pct push "$CTID" "$tarball" /tmp/tikbox-src.tar.gz \
      --user 1000 --group 1000 --perms 644 \
      || { rm -f "$tarball"; die "pct push of the source tree failed"; }
    # pct push exits 0 even when it cannot open the source, so the `|| die` above
    # proves nothing. The archive's presence in the CT is the real postcondition.
    pct exec "$CTID" -- test -f /tmp/tikbox-src.tar.gz \
      || { rm -f "$tarball"; die "source archive never arrived in CT $CTID"; }
    pct exec "$CTID" -- tar -C "$REPO_DIR" -xzf /tmp/tikbox-src.tar.gz \
      || { rm -f "$tarball"; die "extracting the source tree into $REPO_DIR failed"; }
    pct exec "$CTID" -- rm -f /tmp/tikbox-src.tar.gz
    rm -f "$tarball"
  else
    log "  * push the source tree from $SRC_DIR"
    log "      tar -C $SRC_DIR -czf $tarball ${exclude[*]} ."
    log "      pct exec $CTID -- rm -f /tmp/tikbox-src.tar.gz"
    log "      pct push $CTID $tarball /tmp/tikbox-src.tar.gz"
    log "      pct exec $CTID -- test -f /tmp/tikbox-src.tar.gz"
    log "      pct exec $CTID -- tar -C $REPO_DIR -xzf /tmp/tikbox-src.tar.gz"
    log "      rm -f $tarball"
  fi
}

# --- 3. Create --------------------------------------------------------------
section "3. Create and start the container"
if (( APPLY )); then
  log "  -> ${create_cmd[*]}"
  "${create_cmd[@]}"
  # From here the id and the address are spent. Arm the recovery notice before
  # anything else can fail: a bare set -e exit would otherwise strand a real
  # container, and the next run's preflight would reject that id for good.
  CT_CREATED=1
  trap on_apply_abort ERR EXIT
  pct start "$CTID"
  wait_for_ct
else
  log "  ${create_cmd[*]}"
  log "  pct start $CTID"
fi

# --- 4. Base system and Python 3.12 -----------------------------------------
section "4. Base system, Python 3.12"
step "apt-get update" 'apt-get update'
step "install base + Python packages" 'apt-get -y install --no-install-recommends ca-certificates curl git gnupg python3 python3-venv python3-pip'
assert_contains "python3 is 3.12" 'python3 -V' 'Python 3.12'

# --- 5. Node 22 from NodeSource (Ubuntu ships 18; the app needs >= 20) -------
section "5. Node 22 (NodeSource)"
step "trust the NodeSource signing key" 'install -d -m 0755 /etc/apt/keyrings && curl -fsSL https://deb.nodesource.com/gpgkey/nodesource-repo.gpg.key | gpg --dearmor -o /etc/apt/keyrings/nodesource.gpg && chmod a+r /etc/apt/keyrings/nodesource.gpg'
step "add the node_22.x apt source" 'printf "deb [signed-by=/etc/apt/keyrings/nodesource.gpg] https://deb.nodesource.com/node_22.x nodistro main\n" > /etc/apt/sources.list.d/nodesource.list'
step "apt-get update after adding node_22.x" 'apt-get update'
step "install nodejs from NodeSource" 'apt-get -y install nodejs'
assert_contains "node major version is 22" 'node -v' 'v22.'

# --- 6. nginx and certbot with the Cloudflare DNS plugin --------------------
section "6. nginx, certbot, Cloudflare DNS plugin"
step "install nginx, certbot, python3-certbot-dns-cloudflare" 'apt-get -y install --no-install-recommends nginx certbot python3-certbot-dns-cloudflare'
assert_contains "nginx is installed" 'nginx -v 2>&1' 'nginx version'
assert_contains "certbot is installed" 'certbot --version 2>&1' 'certbot'

# --- 7. Pin DNS --------------------------------------------------------------
# `pct create --nameserver` already wrote this exact value into resolv.conf from
# the same variable, so this rewrite only makes the search domain match. It is not
# made immutable: chattr +i pins nothing here and cannot be undone by a later
# `pct set --nameserver`, which then fails silently.
section "7. Pin DNS in the CT"
step "write resolv.conf" "printf \"nameserver ${CT_DNS}\\nsearch ${CT_SEARCH}\\n\" > /etc/resolv.conf"

# --- 8. Deploy TikBox -------------------------------------------------------
# The shipped host (CT 146) runs the systemd units against a 3.12 venv; it is not
# a Docker host, so this section installs the venv, the node deps and the units.
# Everything below is created by root, but both units run as $CT_USER
# (deploy/tikbox.service:13, deploy/tikbox-ingest.service:13), so the tree is
# handed over before the units start: reads would succeed while the first write
# got EACCES, and `systemctl is-active` would still say "active".
section "8. Deploy TikBox into $REPO_DIR from $SRC_DIR"
step "ensure user $CT_USER exists" "id -u ${CT_USER} >/dev/null 2>&1 || useradd -m -s /bin/bash ${CT_USER}"
step "create $REPO_DIR owned by $CT_USER" "install -d -o ${CT_USER} -g ${CT_USER} -m 0755 ${REPO_DIR}"
push_tree
# systemd refuses to start a unit whose ReadWritePaths directory does not exist,
# and tikbox.service binds ReadWritePaths=${REPO_DIR}/data. data/ holds the live
# DB and is untracked, so push_tree excludes it and never creates it: on a fresh
# CT the unit would start against a directory that is not there. Create it here,
# owned by the service user, before the units are enabled below.
step "create the data directory the unit requires" "install -d -o ${CT_USER} -g ${CT_USER} -m 0755 ${REPO_DIR}/data"
step "venv on Python 3.12 and backend requirements" "cd ${REPO_DIR} && test -x .venv/bin/python || python3 -m venv .venv; cd ${REPO_DIR} && .venv/bin/pip install --upgrade pip wheel && .venv/bin/pip install -r backend/requirements.txt"
# The lockfile lives at the repo root: package.json there is a workspace root and npm
# resolves every member's install against it, so `npm ci` runs once at the root and
# hoists the ingest dependencies into the shared node_modules.
step "node dependencies" "cd ${REPO_DIR} && if [ -f package-lock.json ]; then npm ci --omit=dev --no-audit --no-fund; else npm install --omit=dev --no-audit --no-fund; fi"
step "seed .env if absent" "cd ${REPO_DIR} && test -f .env || cp .env.example .env"
step "hand the tree to $CT_USER" "chown -R ${CT_USER}:${CT_USER} ${REPO_DIR}"
step "install and enable the units" "install -m 0644 ${REPO_DIR}/deploy/tikbox.service ${REPO_DIR}/deploy/tikbox-ingest.service /etc/systemd/system/ && systemctl daemon-reload && systemctl enable --now tikbox tikbox-ingest"
if (( APPLY )); then
  log "  !! Fill ${REPO_DIR}/.env in the CT with the admin and ingest tokens before serving."
else
  log "  !! After --apply: fill ${REPO_DIR}/.env in the CT with the admin and ingest tokens."
fi

# --- 9. Firewall ------------------------------------------------------------
section "9. Firewall: close direct origin access"
# nginx binds 0.0.0.0:443, so with an empty ruleset every host on 10.100.0.0/22
# reaches the origin directly and skips web01's SSO. The ruleset is kept in the
# repo (deploy/nftables-tikbox.conf; push_tree already copied it into $REPO_DIR),
# installed as /etc/nftables.conf, and nftables.service reloads it on every boot.
# Only 443 from web01 (10.200.4.12) and the OBS host (10.100.0.200) is accepted,
# plus loopback (health checks, nginx -> uvicorn) and conntracked return traffic
# so DNS and package updates keep working. SSH 22 is dropped: admin is pct exec.
step "install the ingress ruleset as /etc/nftables.conf" "install -m 0644 ${REPO_DIR}/deploy/nftables-tikbox.conf /etc/nftables.conf"
step "validate the ruleset before it is loaded" "nft -c -f /etc/nftables.conf"
step "load it now and on every boot" "systemctl enable nftables && systemctl restart nftables"
assert_contains "the file is the repo's ruleset, byte for byte" "cmp -s /etc/nftables.conf ${REPO_DIR}/deploy/nftables-tikbox.conf && echo fw-file-matches" "fw-file-matches"
assert_contains "input drops by default" "nft list chain inet filter input" "policy drop"
assert_contains "loopback is accepted first" "nft list chain inet filter input" 'iifname "lo" accept'
assert_contains "443 is open to web01" "nft list chain inet filter input" "10.200.4.12"
assert_contains "443 is open to the OBS host" "nft list chain inet filter input" "10.100.0.200"
# nft prints live counters between "counter" and "drop", so match the head only.
assert_contains "SSH 22 is dropped on every interface" "nft list chain inet filter input" "tcp dport 22 counter"

# --- 10. Verify -------------------------------------------------------------
section "10. Verify"
# Asserts on a substring the body actually carries. The real body is
# {"app":"TikBox","version":"1.0.0","protocol":1,"state":"running","uptime_s":12.3}
# (backend/app/routers/health.py, models.py:120-125); there is no "ok" in it, so
# the old 'ok' assertion rejected a perfectly healthy API.
assert_contains "API healthz answers" 'curl -fsS --max-time 5 http://127.0.0.1:8980/healthz' '"state":"running"'
assert_contains "tikbox.service is active" 'systemctl is-active tikbox' 'active'
assert_contains "tikbox-ingest.service is active" 'systemctl is-active tikbox-ingest' 'active'

echo
if (( APPLY )); then
  APPLY_DONE=1
  log "Done: CT $CTID at $CT_IP on Ubuntu 24.04 with Python 3.12, Node 22, nginx."
  log "Next: DNS in NetBox, Cloudflare, and the web01 nginx proxy_pass to $IP_ADDR."
else
  log "Dry run only: nothing was created or changed."
  log "Re-run with the same arguments plus --apply to provision CT $CTID."
fi
