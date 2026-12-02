#!/usr/bin/env bash
# SPDX-License-Identifier: AGPL-3.0-only
# The server's half of scripts/ship-release (docs/UPDATES.md). Sent over ssh as `bash -s` with
# its arguments set in front of it, so the remote login shell (zsh or anything else) never parses
# it. Never builds an image and never runs `down`.
#
#   ship-target.sh settings DIR             the settings that decide which images the stack builds
#   ship-target.sh preflight DIR SHA        clean tree, fetch tags, rehearse the rebase in a throwaway worktree
#   ship-target.sh rotate IMAGE=ID...       tag each IMAGE (name:latest) that differs from ID as name:prev
#   ship-target.sh tag VERSION IMAGE...     tag each IMAGE (name:latest) as name:VERSION as well
#   ship-target.sh update DIR SHA           rebase the local commits onto SHA, write what's new, then `scripts/stack up -d --no-build`
#   ship-target.sh health DIR SECONDS       wait until every running service is up and healthy; print them
#   ship-target.sh rollback DIR             :prev back to :latest, the checkout back to before the update, up
set -euo pipefail

# The settings that change which of the stack's own images are built, or how (scripts/stack,
# stack/compose.yml). Paths of this host and secrets are not among them.
BUILD_SETTINGS=(STACK_LAYOUT MODULES AUTH_MODE MEETINGS_SERVER SUSLIK_PUBLIC_NAME GRAPH_STATE
                OPENCLAW_IMAGE MEETING_SYNC_IMAGE OPENCLAW_BASE_IMAGE GATEWAY_BROWSER
                LIVESYNC_BRIDGE_REPO LIVESYNC_BRIDGE_REF)
# Where the commit an update replaced is kept, for --rollback.
PREV_HEAD=ship-release-prev-head

die() { echo "ship-target: $*" >&2; exit "${2:-1}"; }

checkout() {
  cd "${1:?checkout directory}" 2>/dev/null || die "no checkout at $1"
  [ -x scripts/stack ] || die "$1 is not a Suslik checkout (no scripts/stack)"
}

# The commits of this checkout that are on no branch of origin and in no tag: the server's own.
local_commits() { git rev-list --reverse HEAD --not --remotes=origin --tags; }

# The commit those local commits sit on (HEAD itself when there are none).
local_base() {
  local first
  first="$(local_commits | head -n 1)"
  if [ -n "$first" ]; then git rev-parse "$first^"; else git rev-parse HEAD; fi
}

cmd_settings() {
  checkout "$1"
  . config/instance_settings.sh
  [ "${STACK_LAYOUT:-legacy}" = hardened ] \
    || die "STACK_LAYOUT is ${STACK_LAYOUT:-legacy} here; ship-release updates the hardened layout only" 3
  local key
  for key in "${BUILD_SETTINGS[@]}"; do
    [ -n "${!key:-}" ] && printf '%s=%s\n' "$key" "${!key}"
  done
  # The service extensions that are on bring compose fragments (and images) of their own.
  local list="${STATE_DIR:-$PWD/state}/extensions.compose.yml" line
  if [ -f "$list" ]; then
    while IFS= read -r line || [ -n "$line" ]; do
      case "$line" in "- "*) printf 'EXT=%s\n' "${line#- }" ;; esac
    done < "$list"
  fi
}

cmd_preflight() {
  checkout "$1"; local sha="${2:?commit}"
  git symbolic-ref -q HEAD >/dev/null || die "the checkout is not on a branch"
  [ -z "$(git status --porcelain --untracked-files=no)" ] \
    || die "the checkout has uncommitted changes; commit or put them away first:
$(git status --short --untracked-files=no)"
  git fetch -q --tags origin
  git cat-file -e "$sha^{commit}" 2>/dev/null || die "$sha is not on origin (push it first)"
  local base head tmp
  base="$(local_base)"; head="$(git rev-parse HEAD)"
  echo "branch: $(git symbolic-ref --short HEAD) at $(git log -1 --format='%h %s' HEAD)"
  if [ -n "$(local_commits)" ]; then
    echo "local commits to keep on top:"; local_commits | while read -r c; do git log -1 --format='  %h %s' "$c"; done
  else
    echo "local commits to keep on top: none"
  fi
  # The rebase, rehearsed where it cannot touch the live checkout.
  tmp="$(mktemp -d)"
  git worktree add -q --detach "$tmp/tree" "$head"
  if ! git -C "$tmp/tree" -c user.name=ship-release -c user.email=ship-release@localhost \
         rebase -q --onto "$sha" "$base" >"$tmp/log" 2>&1; then
    local files
    files="$(git -C "$tmp/tree" diff --name-only --diff-filter=U)"
    git -C "$tmp/tree" rebase --abort >/dev/null 2>&1 || true
    git worktree remove --force "$tmp/tree"; rm -rf "$tmp"
    die "the local commits do not rebase cleanly onto $sha; nothing was changed. Conflicts in:
${files:-$(cat "$tmp/log" 2>/dev/null)}" 4
  fi
  git worktree remove --force "$tmp/tree"; rm -rf "$tmp"
  echo "rebase onto $(git log -1 --format='%h %s' "$sha"): clean"
}

cmd_rotate() {
  local pair image id now
  for pair in "$@"; do
    image="${pair%%=*}"; id="${pair#*=}"
    [[ $image == mybot/*:latest ]] || die "refusing to rotate $image (only mybot/NAME:latest)"
    now="$(docker image inspect -f '{{.Id}}' "$image" 2>/dev/null || true)"
    if [ -z "$now" ]; then
      echo "rotate: $image is new here (no :prev)"
    elif [ "$now" = "$id" ]; then
      echo "rotate: $image is already this build (its :prev is kept)"
    else
      docker tag "$image" "${image%:latest}:prev"
      echo "rotate: ${image%:latest}:prev = the running $image"
    fi
  done
}

cmd_tag() {
  local version="${1:?version}" image; shift
  [[ $version =~ ^v[0-9]+\.[0-9]+\.[0-9]+$ ]] || die "bad version $version"
  for image in "$@"; do
    [[ $image == mybot/*:latest ]] || die "refusing to tag $image"
    docker tag "$image" "${image%:latest}:$version"
    echo "tag: ${image%:latest}:$version"
  done
}

cmd_update() {
  checkout "$1"; local sha="${2:?commit}" base head
  base="$(local_base)"; head="$(git rev-parse HEAD)"
  git rev-parse "$head" > "$(git rev-parse --git-dir)/$PREV_HEAD"
  if ! git rebase -q --onto "$sha" "$base"; then
    git rebase --abort >/dev/null 2>&1 || true
    die "the rebase onto $sha conflicted and was undone; the new images are loaded but nothing was restarted.
Run scripts/ship-release --rollback to put the old images back as :latest" 4
  fi
  echo "checkout: $(git symbolic-ref --short HEAD) now $(git log -1 --format='%h %s' HEAD) (was ${head:0:12})"
  # Settings > Updates "What's new in this build": the Changelog lines of what was just deployed, from local git
  # (scripts/updates_view.py reads it; without it the connector reads the same from the checkout itself).
  python3 scripts/changelog.py --whats-new HEAD --out "$(git rev-parse --absolute-git-dir)/suslik-whats-new.json" \
    || echo "ship-target: what's new not written (the Updates screen reads it from git instead)" >&2
  scripts/stack up -d --no-build
}

cmd_health() {
  checkout "$1"; local timeout="${2:-600}" start rows bad waiting
  start="$(date +%s)"
  while :; do
    rows="$(scripts/stack ps --format '{{.Service}}\t{{.State}}\t{{.Health}}\t{{.Image}}')"
    bad="$(printf '%s\n' "$rows" | awk -F'\t' 'NF && ($2 != "running" || $3 == "unhealthy")')"
    waiting="$(printf '%s\n' "$rows" | awk -F'\t' 'NF && $3 == "starting"')"
    if [ -z "$bad" ] && [ -z "$waiting" ]; then
      printf '%s\n' "$rows" | awk -F'\t' 'NF {printf "  %-22s %-9s %-9s %s\n", $1, $2, ($3 == "" ? "-" : $3), $4}'
      echo "health: every service is up ($(( $(date +%s) - start ))s)"
      return 0
    fi
    if [ $(( $(date +%s) - start )) -ge "$timeout" ]; then
      printf '%s\n' "$rows" | awk -F'\t' 'NF {printf "  %-22s %-9s %-9s %s\n", $1, $2, ($3 == "" ? "-" : $3), $4}'
      die "not healthy after ${timeout}s:
${bad}${bad:+
}${waiting}" 5
    fi
    sleep 5
  done
}

cmd_rollback() {
  checkout "$1"; local image n=0 prev
  for image in $(docker image ls --format '{{.Repository}}:{{.Tag}}' --filter 'reference=mybot/*:prev'); do
    docker tag "$image" "${image%:prev}:latest"
    echo "rollback: ${image%:prev}:latest = $image"; n=$((n + 1))
  done
  [ "$n" -gt 0 ] || die "no mybot/*:prev images here; nothing to roll back to"
  prev="$(cat "$(git rev-parse --git-dir)/$PREV_HEAD" 2>/dev/null || true)"
  if [ -n "$prev" ] && [ "$prev" != "$(git rev-parse HEAD)" ]; then
    git reset -q --keep "$prev" || die "could not put the checkout back at ${prev:0:12} (local changes?)"
    echo "checkout: back at $(git log -1 --format='%h %s' HEAD)"
  fi
  scripts/stack up -d --no-build
}

main() {
  local step="${1:-}"; shift || true
  case "$step" in
    settings|preflight|rotate|tag|update|health|rollback) "cmd_$step" "$@" ;;
    *) die "unknown step '${step}'" 2 ;;
  esac
}
main "$@" </dev/null
