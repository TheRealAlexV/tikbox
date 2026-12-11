#!/usr/bin/env bash
# preflight.sh — REQUIRED gate before a deploy touches the checkout on the box.
#
# WHY THIS FILE EXISTS
# --------------------
# /home/alex/TikBox on CT 146 is not a disposable checkout. It is a long-lived
# working tree that carries state which exists nowhere else:
#
#   * live config edited in place inside the tree — the port-80 plaintext
#     overlay vhost, /etc/nftables.conf sourced from deploy/nftables-tikbox.conf,
#     and any operator hotfix applied during an incident;
#   * whatever a lane left uncommitted or staged (a WIP edit, a scratch file);
#   * commits made on the box that never reached origin.
#
# `git fetch && git reset --hard origin/main` deletes all three classes at once,
# silently and with no backup: the reset rewrites every tracked file to the
# incoming tree and drops staged/index content. Nothing warns, nothing is kept.
# The deploy is then "clean" and the loss is invisible until the config or the
# WIP is needed again.
#
# So the deploy path is: fetch, prove the incoming commit is a descendant of
# what the box runs, then `git merge --ff-only`. A fast-forward cannot lose
# anything; when it would have to lose something it refuses instead.
#
# This script is the structural form of that rule. It refuses when:
#   1. a `reset --hard` deploy step exists in deploy/*.sh or a fenced code
#      block of deploy/DEPLOYMENT.md *in the incoming tree* `origin/main`
#      (the rule must not be re-advertised, and the check must judge the tree
#      about to be applied -- not the one the incoming commit deletes);
#   2. the checkout has uncommitted changes a reset would discard;
#   3. the box HEAD is not an ancestor of the incoming commit, i.e. a deploy
#      would need a reset (or would drop box-only commits).
#
# Usage:
#   bash deploy/preflight.sh                 # full check, target origin/main
#   bash deploy/preflight.sh origin/main     # explicit target ref
#   bash deploy/preflight.sh --static        # guard 1 only (no git state, CI-safe)
#   bash deploy/preflight.sh --static origin/main  # guard 1 against a ref
#   bash deploy/preflight.sh --selftest      # prove guard 1 still refuses
#
# Exit: 0 = safe to fast-forward (or already up to date). 1 = refused
# (guard 1 or 2). 2 = refused, HEAD is not an ancestor of the target.
set -euo pipefail

SELF_DIR=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
REPO_ROOT=$(cd "$SELF_DIR/.." && pwd)

BANNED_RE='git.*reset[[:space:]]+--hard'   # a git command, not an echo of the phrase

say()  { printf 'preflight: %s\n' "$*"; }
refuse() {
  printf 'preflight: REFUSED: %s\n' "$1" >&2
  exit "${2:-1}"
}

# Print the offending deploy steps. Two scanners share one rule each, so the
# working-tree scan (fallback) and the incoming-tree scan (the real check) can
# never drift apart: live commands in deploy/*.sh (a comment naming the ban is
# fine) and commands inside fenced code blocks of deploy/DEPLOYMENT.md (prose
# naming the ban is fine).
scan_sh() {  # $1 = display path; stdin = file body
  awk -v f="$1" -v re="$BANNED_RE" '
    {
      code = $0
      sub(/^[ \t]*#.*$/, "", code)     # whole-line comment
      sub(/[ \t]#.*$/, "", code)       # trailing comment
      if (code !~ /^[ \t]*$/ && code ~ re)
        printf "preflight: banned deploy step: %s:%d: %s\n", f, NR, $0
    }'
}

scan_doc() {  # $1 = display path; stdin = file body
  awk -v f="$1" -v re="$BANNED_RE" '
    /^[ \t]*```/ { fence = !fence; next }
    fence && $0 ~ re { printf "preflight: banned deploy step: %s:%d: %s\n", f, NR, $0 }'
}

scan_dir() {
  local dir=$1 file
  for file in "$dir"/*.sh; do
    [ -f "$file" ] || continue
    # This guard names the ban in its own refusals and self-test fixtures; it is
    # not a deploy path, so it must not flag itself.
    if [ "$file" -ef "${BASH_SOURCE[0]}" ]; then continue; fi
    scan_sh "${file#"$REPO_ROOT"/}" < "$file"
  done
  if [ -f "$dir/DEPLOYMENT.md" ]; then
    scan_doc "${dir#"$REPO_ROOT"/}/DEPLOYMENT.md" < "$dir/DEPLOYMENT.md"
  fi
}

# Scan the tree that is about to be applied, read straight out of the object
# database. Guard 1 must not read the checked-out copy: the commit that deletes
# a banned line is, by definition, the commit whose working tree still contains
# it, so a working-tree scan refuses that deploy and only that deploy -- the
# exact shape of check an operator learns to bypass.
scan_ref() {  # $1 = repo, $2 = ref
  local repo=$1 ref=$2 path
  while IFS= read -r path; do
    [ -n "$path" ] || continue
    case "$path" in
      deploy/*.sh)
        [ "${path##*/}" = preflight.sh ] && continue
        git -C "$repo" show "$ref:$path" | scan_sh "$path"
        ;;
      deploy/DEPLOYMENT.md)
        git -C "$repo" show "$ref:$path" | scan_doc "$path"
        ;;
    esac
  done < <(git -C "$repo" ls-tree -r --name-only "$ref" -- deploy 2>/dev/null)
}

# Guard 1: the rule may not be re-advertised as a deploy step.
static_guard() {
  local dir=${1:-$SELF_DIR} ref=${2:-} out where
  if [ -n "$ref" ] && \
     git -C "$REPO_ROOT" rev-parse --verify --quiet "${ref}^{commit}" >/dev/null; then
    out=$(scan_ref "$REPO_ROOT" "$ref") || true
    where="incoming tree $ref"
  else
    # No resolvable target -- a clone before the first fetch, or --static with
    # no ref. Fall back to the working tree and say so: it is the weaker check,
    # and the full run exists precisely to pass the target ref above.
    out=$(scan_dir "$dir") || true
    where="working tree (${dir#"$REPO_ROOT"/}); target ref unresolved"
  fi
  if [ -n "$out" ]; then
    printf '%s\n' "$out" >&2
    refuse "a hard reset is still a documented deploy step. The box at
/home/alex/TikBox holds live config (port-80 vhost, /etc/nftables.conf, in-place
hotfixes) and uncommitted work; \`git reset --hard\` discards both without a
warning. Replace the step with: git fetch origin && git merge --ff-only origin/main"
  fi
  say "ok   no reset --hard deploy step in $where"
}

selftest() {
  local tmp rc=0 out
  tmp=$(mktemp -d)
  SELFTEST_TMP=$tmp
  trap 'rm -rf "${SELFTEST_TMP:-}"' EXIT
  mkdir -p "$tmp/deploy"
  printf '#!/usr/bin/env bash\ngit fetch origin && git reset --hard origin/main\n' \
    > "$tmp/deploy/bad.sh"
  printf '# deploy doc\n\n```bash\ngit reset --hard origin/main\n```\n' \
    > "$tmp/deploy/DEPLOYMENT.md"
  if out=$(scan_dir "$tmp/deploy") && [ -n "$out" ]; then
    printf '%s\n' "$out"
    say "ok   selftest: guard 1 refuses a scripted and a documented reset --hard"
  else
    say "FAIL selftest: guard 1 did not flag a banned deploy step"
    rc=1
  fi
  printf '#!/usr/bin/env bash\n# never git reset --hard: the box holds live state\ngit merge --ff-only origin/main\n' \
    > "$tmp/deploy/good.sh"
  printf '# doc\n\nRun `git merge --ff-only origin/main`; never `git reset --hard`.\n' \
    > "$tmp/deploy/DEPLOYMENT.md"
  rm -f "$tmp/deploy/bad.sh"
  if out=$(scan_dir "$tmp/deploy") && [ -z "$out" ]; then
    say "ok   selftest: guard 1 accepts the ff-only form and prose that names the ban"
  else
    printf '%s\n' "$out" >&2
    say "FAIL selftest: guard 1 flagged a legal deploy path"
    rc=1
  fi

  # The guard must judge the incoming tree, not the checked-out copy: the commit
  # that deletes the banned step is the one whose working tree still has it.
  local repo=$tmp/repo
  git -C "$tmp" init -q repo
  git -C "$repo" config user.email preflight@example.invalid
  git -C "$repo" config user.name preflight
  mkdir -p "$repo/deploy"
  printf '#!/usr/bin/env bash\ngit merge --ff-only origin/main\n' \
    > "$repo/deploy/deploy.sh"
  printf '# doc\n\n```bash\ngit reset --hard origin/main\n```\n' \
    > "$repo/deploy/DEPLOYMENT.md"
  git -C "$repo" add -A && git -C "$repo" commit -qm 'old doc advertises the reset'
  printf '# doc\n\n```bash\ngit fetch origin && git merge --ff-only origin/main\n```\n' \
    > "$repo/deploy/DEPLOYMENT.md"
  git -C "$repo" add -A && git -C "$repo" commit -qm 'drop the reset step'
  git -C "$repo" branch incoming HEAD
  git -C "$repo" checkout -q HEAD~1   # old copy checked out, fix only on `incoming`
  if out=$(scan_ref "$repo" incoming) && [ -z "$out" ]; then
    say "ok   selftest: guard 1 passes when the fixed doc is only on the incoming ref"
  else
    printf '%s\n' "$out" >&2
    say "FAIL selftest: guard 1 refused the commit that deletes the banned step"
    rc=1
  fi
  if out=$(scan_dir "$repo/deploy") && [ -n "$out" ]; then
    say "ok   selftest: the checked-out copy would have refused (old behaviour)"
  else
    say "FAIL selftest: fixture broken; the old checked-out doc has no banned step"
    rc=1
  fi
  git -C "$repo" checkout -q incoming
  printf '# doc\n\n```bash\ngit reset --hard origin/main\n```\n' \
    > "$repo/deploy/DEPLOYMENT.md"
  git -C "$repo" add -A && git -C "$repo" commit -qm 'reintroduce the reset'
  if out=$(scan_ref "$repo" incoming) && [ -n "$out" ]; then
    printf '%s\n' "$out"
    say "ok   selftest: guard 1 still refuses a reset --hard on the incoming tree"
  else
    say "FAIL selftest: guard 1 missed a banned step on the incoming tree"
    rc=1
  fi
  exit "$rc"
}

case "${1:-}" in
  -h|--help) sed -n '2,45p' "${BASH_SOURCE[0]}" | sed 's/^# \{0,1\}//'; exit 0 ;;
  --selftest) selftest ;;
  --static) static_guard "$SELF_DIR" "${2:-}"; exit 0 ;;
esac

TARGET=${1:-origin/main}

cd "$REPO_ROOT"
git rev-parse --git-dir >/dev/null 2>&1 || refuse "$REPO_ROOT is not a git checkout"

static_guard "$SELF_DIR" "$TARGET"

# Guard 2: nothing uncommitted may be sitting in the tree a reset would rewrite.
DIRTY=$(git status --porcelain --untracked-files=no)
if [ -n "$DIRTY" ]; then
  printf '%s\n' "$DIRTY" | sed 's/^/preflight:   /' >&2
  refuse "the checkout has uncommitted changes. A hard reset would discard them
and nothing would warn. Commit them (git add -A && git commit -m 'box: pre-deploy wip')
or copy them out, then re-run this script."
fi
if [ -n "$(git status --porcelain --untracked-files=normal | grep '^??' || true)" ]; then
  say "warn untracked files present (survive a fast-forward, not a clean -x):"
  git status --porcelain --untracked-files=normal | grep '^??' | sed 's/^/preflight:   /' >&2
fi
if [ -n "$(git stash list)" ]; then
  say "warn the box holds stashes; they survive a fast-forward but are easy to forget:"
  git stash list | sed 's/^/preflight:   /' >&2
fi

# Guard 3: the deploy must be a fast-forward from what the box actually runs.
HEAD_SHA=$(git rev-parse HEAD)
if ! TIP_SHA=$(git rev-parse --verify --quiet "${TARGET}^{commit}"); then
  refuse "cannot resolve target ref '$TARGET' (run: git fetch origin)"
fi

if [ "$HEAD_SHA" = "$TIP_SHA" ]; then
  say "ok   box is already at $TARGET ($(git rev-parse --short HEAD))"
  exit 0
fi

if git merge-base --is-ancestor "$HEAD_SHA" "$TIP_SHA"; then
  say "ok   HEAD $(git rev-parse --short HEAD) is an ancestor of $TARGET ($(git rev-parse --short "$TIP_SHA"))"
  say "     $(git rev-list --count "$HEAD_SHA..$TIP_SHA") commit(s) to fast-forward:"
  git --no-pager log --oneline "$HEAD_SHA..$TIP_SHA" | sed 's/^/preflight:   /'
  say "deploy with: git merge --ff-only $TARGET"
  exit 0
fi

# Divergence: the box carries work the incoming commit does not have.
{
  printf 'preflight: HEAD %s is NOT an ancestor of %s (%s)\n' \
    "$(git rev-parse --short "$HEAD_SHA")" "$TARGET" "$(git rev-parse --short "$TIP_SHA")"
  printf 'preflight: divergence (ahead/behind): %s\n' \
    "$(git rev-list --left-right --count "$HEAD_SHA...$TIP_SHA")"
  printf 'preflight: commits only the box has:\n'
  git --no-pager log --oneline "$TIP_SHA..$HEAD_SHA" | sed 's/^/preflight:   /'
  printf 'preflight: files that differ between the box HEAD and %s:\n' "$TARGET"
  git --no-pager diff --stat "$HEAD_SHA" "$TIP_SHA" | sed 's/^/preflight:   /'
} >&2

refuse "a deploy would need to drop box-only history. \`git reset --hard\` would
delete it without a warning. Land the box-only commits upstream first
(git push from the box), then re-run this script and deploy with:
  git merge --ff-only $TARGET" 2
