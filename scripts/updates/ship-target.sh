#!/usr/bin/env bash
# SPDX-License-Identifier: AGPL-3.0-only
# The server's half of scripts/ship-release (docs/UPDATES.md). Sent over ssh as `bash -s` with
# its arguments set in front of it, so the remote login shell (zsh or anything else) never parses
# it. Never builds an image and never runs `down`.
#
#   ship-target.sh settings DIR             the settings that decide which images the stack builds
#   ship-target.sh preflight DIR SHA        the guard (public commit + the declared changes, nothing else), fetch
#                                           tags, re-apply the declared changes onto SHA and test them, in a
#                                           throwaway tree (scripts/patches.py plan): one that blocks stops here
#   ship-target.sh rotate IMAGE=ID...       tag each IMAGE (name:latest) that differs from ID as name:prev
#   ship-target.sh tag VERSION IMAGE...     tag each IMAGE (name:latest) as name:VERSION as well
#   ship-target.sh update DIR SHA           take the declared changes off, move the checkout to SHA, lay them again,
#                                           write what's new, then `scripts/stack up -d --no-build`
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

# Where the declared changes were before an update, for --rollback (a tar of scripts/patches.py's folder).
PREV_PATCHES=ship-release-prev-patches.tar

# The installation's own code changes (scripts/patches.py, docs/UPDATES.md "Your own changes"), always run from the
# checkout's own copy.
# A checkout from before the list existed has no scripts/patches.py (and nothing declared): then the copy in
# SHIP_SHA, the release being shipped (or, for a rollback, the code being left), is run against this checkout.
patches() {
  if [ -f scripts/patches.py ]; then python3 scripts/patches.py "$@"; return; fi
  local t rc=0
  t="$(mktemp -d)"
  git show "${SHIP_SHA:?}:scripts/patches.py" > "$t/patches.py" || { rm -rf "$t"; die "no scripts/patches.py here or in ${SHIP_SHA:0:12}"; }
  MYBOT_CONFIG_DIR="$PWD/config" python3 "$t/patches.py" --root "$PWD" "$@" || rc=$?
  rm -rf "$t"; return "$rc"
}
# Where the list is kept: patches.py says (`dir`), or, for a copy from before it could, the default it uses.
patches_dir() {
  patches dir 2>/dev/null && return
  ( . config/instance_settings.sh; printf '%s/patches\n' "${MYBOT_STATE_DIR:-${DATA_DIR:?}/home/.local/state/suslik}" )
}

cmd_settings() {
  checkout "$1"
  . config/instance_settings.sh
  [ "${STACK_LAYOUT:-legacy}" = hardened ] \
    || die "STACK_LAYOUT is ${STACK_LAYOUT:-legacy} here; ship-release updates the hardened layout only" 3
  # The OpenClaw update writes the gateway's image into .env, which scripts/stack hands to compose too: without it here
  # the build machine would build the gateway from the pin as mybot/openclaw:latest, an image the server never runs.
  if [ -z "${OPENCLAW_IMAGE:-}" ] && [ -f .env ]; then
    OPENCLAW_IMAGE="$(sed -n 's/^OPENCLAW_IMAGE=//p' .env | tail -n 1)"
  fi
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
  checkout "$1"; local sha="${2:?commit}" release rc=0
  SHIP_SHA="$sha"
  git symbolic-ref -q HEAD >/dev/null || die "the checkout is not on a branch"
  # Only the public code plus the declared changes: a local commit or an edit outside the list stops the update
  # (make it a declared change, or take it away, first). Fetched first: the release's own copy may be the one run.
  git fetch -q --tags origin
  git cat-file -e "$sha^{commit}" 2>/dev/null || die "$sha is not on origin (push it first)"
  patches check >&2 || die "the checkout is not the public code plus its declared changes; nothing was changed" 4
  [ -n "$(git for-each-ref --count=1 --contains "$sha" refs/remotes/origin/)" ] \
    || die "$sha is on no branch of origin: only public commits are deployed"
  echo "branch: $(git symbolic-ref --short HEAD) at $(git log -1 --format='%h %s' HEAD)"
  release="$(git describe --tags --always "$sha" 2>/dev/null || echo "${sha:0:12}")"
  patches plan "$sha" --test --release "$release" || rc=$?
  [ "$rc" -eq 0 ] || die "the update to $release waits: a declared change does not fit it (Settings > Updates shows
which; update without it or have it reworked there). Nothing was changed." 4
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
  checkout "$1"; local sha="${2:?commit}" head release dir gd
  SHIP_SHA="$sha"
  head="$(git rev-parse HEAD)"; gd="$(git rev-parse --git-dir)"; dir="$(patches_dir)"
  git rev-parse "$head" > "$gd/$PREV_HEAD"
  if [ -d "$dir" ]; then tar -C "$dir" -cf "$gd/$PREV_PATCHES" .; else rm -f "$gd/$PREV_PATCHES"; fi
  patches lift || die "the declared changes did not come off cleanly; the new images are loaded but nothing was restarted.
Run scripts/ship-release --rollback to put the old images back as :latest" 4
  if ! git merge -q --ff-only "$sha" 2>/dev/null && ! git reset -q --keep "$sha"; then
    patches lay >/dev/null 2>&1 || true
    die "the checkout could not move to $sha; nothing was restarted. Run scripts/ship-release --rollback" 4
  fi
  release="$(git describe --tags --always HEAD 2>/dev/null || echo "${sha:0:12}")"
  if ! patches lay --release "$release"; then
    die "a declared change conflicted with $release while it was laid again; nothing was restarted.
Run scripts/ship-release --rollback to put the old images and code back" 4
  fi
  echo "checkout: $(git symbolic-ref --short HEAD) now $(git log -1 --format='%h %s' HEAD) (was ${head:0:12})"
  # Settings > Updates "What's new in this build": the Changelog lines of what was just deployed, from local git
  # (scripts/updates_view.py reads it; without it the connector reads the same from the checkout itself).
  python3 scripts/changelog.py --whats-new HEAD --out "$(git rev-parse --absolute-git-dir)/suslik-whats-new.json" \
    || echo "ship-target: what's new not written (the Updates screen reads it from git instead)" >&2
  scripts/stack up -d --no-build
  # A declared change to graph-tools (an image the release built without it) is built here, as self-admin does
  # when it applies one (selfadmin/codeprop.py _deploy).
  if patches paths | grep -q '^graph-tools/'; then
    scripts/stack up -d --build --no-deps graph-tools
  fi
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
    local gd dir; gd="$(git rev-parse --git-dir)"; SHIP_SHA="$(git rev-parse HEAD)"; dir="$(patches_dir)"
    patches lift || die "the declared changes did not come off cleanly; the images are back, the code is not"
    git reset -q --keep "$prev" || die "could not put the checkout back at ${prev:0:12} (local changes?)"
    if [ -f "$gd/$PREV_PATCHES" ]; then rm -rf "$dir"; mkdir -p "$dir"; tar -C "$dir" -xf "$gd/$PREV_PATCHES"; fi
    patches lay || die "the declared changes from before the update did not apply again; see scripts/patches.py list"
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
