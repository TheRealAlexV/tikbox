#!/usr/bin/env bash
# =============================================================================
# TikBox — Proxmox LXC provisioning skeleton
# -----------------------------------------------------------------------------
# DRY RUN BY DEFAULT. This script prints every command it would run and exits
# without changing anything. Pass --apply to actually execute.
#
#   ./provision-ct.sh              # show the plan
#   sudo ./provision-ct.sh --apply # create the CT and deploy
#
# Idempotent where possible: existing CT is not re-created; steps skip when
# already satisfied.
#
# Target: VaninoLLC Proxmox cluster, new Debian 12 LXC CT
#   CTID        112
#   Hostname    tikbox
#   IP          10.100.0.12/22  (INFRA VLAN 10.100.0.0/22)
#   Gateway     10.100.0.1
#   DNS         10.100.0.2
#   Search      vaninollc.com
#   Resources   4 cores, 4096 MB RAM, 8 GB ceph-ssd rootfs
#   Features    nesting=1,keyctl=1 (required for Docker)
# =============================================================================
set -euo pipefail

APPLY=false
for arg in "$@"; do
  case "$arg" in
    --apply) APPLY=true ;;
    -h|--help) sed -n '1,40p' "$0"; exit 0 ;;
    *) echo "Unknown argument: $arg" >&2; exit 2 ;;
  esac
done

# --- Tunables (override via environment) ------------------------------------
PVE_NODE="${PVE_NODE:-pve1}"                 # node that hosts the CT
CTID="${CTID:-112}"
CT_HOSTNAME="${CT_HOSTNAME:-tikbox}"
STORAGE="${CEPH_STORAGE:-ceph-ssd}"          # ceph-ssd pool
DISK_GB="${DISK_GB:-8}"
CORES="${CORES:-4}"
MEMORY_MB="${MEMORY_MB:-4096}"
SWAP_MB="${SWAP_MB:-512}"
BRIDGE="${BRIDGE:-vmbr0}"
# INFRA VLAN tag — set to the real tag for 10.100.0.0/22 if the bridge is a
# trunk. Leave empty if vmbr0 already places the CT on the INFRA VLAN untagged.
VLAN_TAG="${VLAN_TAG:-}"
CT_IP="${CT_IP:-10.100.0.12/22}"
CT_GW="${CT_GW:-10.100.0.1}"
CT_DNS="${CT_DNS:-10.100.0.2}"
CT_SEARCH="${CT_SEARCH:-vaninollc.com}"
TEMPLATE="${TEMPLATE:-local:vztmpl/debian-12-standard_12.7-1_amd64.tar.zst}"
REPO_DIR="${REPO_DIR:-/home/alex/TikBox}"
REPO_URL="${REPO_URL:-git@github.com:VaninoLLC/TikBox.git}"

# --- Execution helpers -------------------------------------------------------
run() {
  printf '  + %s\n' "$*"
  if $APPLY; then "$@"; fi
}
run_sh() {
  printf '  + (ct %s) %s\n' "${CTID}" "$*"
  if $APPLY; then pct exec "${CTID}" -- bash -lc "$*"; fi
}
section() { printf '\n== %s ==\n' "$*"; }

echo "TikBox provisioning plan (APPLY=$APPLY)"
echo "  node=$PVE_NODE ctid=$CTID host=$CT_HOSTNAME ip=$CT_IP gw=$CT_GW dns=$CT_DNS"

# --- 1. Preflight: IP is free in NetBox + ping sweep ------------------------
section "1. Preflight — confirm IP $CT_IP is unused"
echo "  Manual checks BEFORE --apply (see deploy/DEPLOYMENT.md):"
echo "    - NetBox: no record for 10.100.0.12 / name 'tikbox'"
echo "    - ping -c1 -W1 10.100.0.12  (must fail)"
echo "  Automated ping sweep (informational):"
run_sh_out() { printf '  + ping -c1 -W1 %s\n' "$1"; if $APPLY; then ping -c1 -W1 "$1" || true; fi; }
run_sh_out 10.100.0.12

# --- 2. Create the LXC container -------------------------------------------
section "2. Create CT $CTID on $PVE_NODE"
if $APPLY && pct status "$CTID" >/dev/null 2>&1; then
  echo "  CT $CTID already exists — skipping create."
else
  NET="name=eth0,bridge=${BRIDGE},ip=${CT_IP},gw=${CT_GW}"
  if [[ -n "$VLAN_TAG" ]]; then NET="${NET},tag=${VLAN_TAG}"; fi
  run pct create "$CTID" "$TEMPLATE" \
    --hostname "$CT_HOSTNAME" \
    --cores "$CORES" \
    --memory "$MEMORY_MB" \
    --swap "$SWAP_MB" \
    --rootfs "${STORAGE}:${DISK_GB}" \
    --net0 "$NET" \
    --nameserver "$CT_DNS" \
    --searchdomain "$CT_SEARCH" \
    --features nesting=1,keyctl=1 \
    --unprivileged 1 \
    --onboot 1 \
    --start 1
fi

# --- 3. Lock DNS: /etc/resolv.conf immutable -------------------------------
section "3. Pin DNS in the CT"
run_sh 'printf "nameserver 10.100.0.2\nsearch vaninollc.com\n" > /etc/resolv.conf'
run_sh 'chattr +i /etc/resolv.conf'

# --- 4. Base packages + Docker ---------------------------------------------
section "4. Install Docker Engine in the CT"
run_sh 'apt-get update'
run_sh 'apt-get install -y --no-install-recommends ca-certificates curl git gnupg'
run_sh 'install -m 0755 -d /etc/apt/keyrings'
run_sh 'curl -fsSL https://download.docker.com/linux/debian/gpg -o /etc/apt/keyrings/docker.asc'
run_sh 'chmod a+r /etc/apt/keyrings/docker.asc'
run_sh 'echo "deb [arch=$(dpkg --print-architecture) signed-by=/etc/apt/keyrings/docker.asc] https://download.docker.com/linux/debian $(. /etc/os-release && echo $VERSION_CODENAME) stable" > /etc/apt/sources.list.d/docker.list'
run_sh 'apt-get update'
run_sh 'apt-get install -y docker-ce docker-ce-cli containerd.io docker-buildx-plugin docker-compose-plugin'
run_sh 'systemctl enable --now docker'

# --- 5. Deploy TikBox -------------------------------------------------------
section "5. Check out the repo and bring the stack up"
run_sh "test -d ${REPO_DIR}/.git || git clone ${REPO_URL} ${REPO_DIR}"
run_sh "cd ${REPO_DIR} && test -f .env || cp .env.example .env"
echo "  !! Edit ${REPO_DIR}/.env in the CT and fill secrets before 'compose up'."
run_sh "cd ${REPO_DIR} && docker compose pull && docker compose up -d --build"

# --- 6. Post-checks ---------------------------------------------------------
section "6. Verify"
run_sh 'curl -fsS http://127.0.0.1:8980/healthz'
run_sh "docker compose -f ${REPO_DIR}/docker-compose.yml ps"

echo
if $APPLY; then
  echo "Done. Next: DNS in NetBox, Cloudflare CNAME, cert + nginx on web01."
else
  echo "DRY RUN complete. Re-run with --apply to execute."
fi
