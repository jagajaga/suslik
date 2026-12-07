#!/usr/bin/env bash
# SPDX-License-Identifier: AGPL-3.0-only
# The build machine's half of scripts/ship-release (docs/UPDATES.md). Sent over ssh as `bash -s`
# with its arguments set in front of it.
#
#   ship-build.sh build TREE SETTING...   build the stack's own images from TREE (a scratch copy
#                                         of the release) for a server with these settings
#                                         (KEY=value lines of ship-target.sh settings); print
#                                         "IMAGE=ID" for each image built
#   ship-build.sh clean TREE IMAGE...     remove the scratch copy and the built images' names
#
# A build machine may do other work too, so the build runs in a BuildKit
# builder of its own capped at MEMORY and CPUS, at a lower CPU weight, and the client side runs
# under `nice` (in a systemd scope with the same caps when systemd-run is there).
set -euo pipefail

MEMORY=48g
CPUS=16
CPU_SHARES=256
# The builder's layer cache is what makes the next ship fast; BuildKit's garbage collection keeps it under
# KEEP_MB (it grew without bound before: 10 GB and more on the build server, whose disk filled on 7 Dec).
KEEP_MB=20000
BUILDKITD_CONFIG="[worker.oci]
  gc = true
  gckeepstorage = $KEEP_MB"
BUILDER="suslik-ship-$(printf '%s\n' "$MEMORY" "$CPUS" "$CPU_SHARES" "$BUILDKITD_CONFIG" | sha256sum | cut -c1-8)"

die() { echo "ship-build: $*" >&2; exit "${2:-1}"; }

scratch_tree() {
  local tree="${1:?tree}"
  [[ $tree =~ (^|/)trees/[A-Za-z0-9._-]+$ ]] || die "refusing $tree (not a scratch tree)"
  [ -d "$tree" ] || die "no scratch tree at $tree"
  (cd "$tree" && pwd)
}

capped() {
  if command -v systemd-run >/dev/null 2>&1 && [ "$(id -u)" = 0 ]; then
    systemd-run --quiet --scope --collect -p MemoryMax=50G -p "CPUQuota=$((CPUS * 100))%" \
      nice -n 10 "$@"
  else
    nice -n 10 "$@"
  fi
}

cmd_build() {
  local tree; tree="$(scratch_tree "$1")"; shift
  [ -x "$tree/scripts/stack" ] || die "$tree has no scripts/stack"
  local scratch="$tree/.ship" setting
  mkdir -p "$scratch/state" "$scratch/data" "$scratch/vault"
  # A settings file for this build only. The server's paths and secrets are not needed to build;
  # the required ones get placeholders here.
  {
    echo "COMPOSE_PROJECT_NAME=suslik-ship-build"
    echo "PROJECT_ROOT=$tree"
    echo "DATA_DIR=$scratch/data"
    echo "VAULT_HOST_DIR=$scratch/vault"
    echo "STATE_DIR=$scratch/state"
    echo "DOCKER_GID=0"
    for setting in "$@"; do
      case "$setting" in EXT=*) ;; [A-Z]*=*) printf '%s\n' "$setting" ;; esac
    done
  } > "$scratch/instance.env"
  : > "$scratch/state/extensions.compose.yml"
  for setting in "$@"; do
    case "$setting" in EXT=*) printf -- '- %s\n' "${setting#EXT=}" >> "$scratch/state/extensions.compose.yml" ;; esac
  done
  export MYBOT_INSTANCE_ENV="$scratch/instance.env" NEO4J_PASSWORD=unused-by-the-build IMAGE_SOURCE=build
  unset IMAGE_PREFIX IMAGE_TAG

  # The services the server builds itself: a build section and one of the stack's own
  # mybot/NAME:latest names, the job-only images of the `jobs` profile included (backup,
  # telegram-backup, whatsapp-importer: run by jobs, never up). The gateway, whose image the server
  # names itself (OPENCLAW_IMAGE), is not among them, and neither is anything pulled.
  local services
  services="$("$tree/scripts/stack" --profile jobs config --format json | python3 -c '
import json, re, sys
for name, svc in sorted(json.load(sys.stdin).get("services", {}).items()):
    if svc.get("build") and re.fullmatch(r"mybot/[a-z0-9][a-z0-9._-]*:latest", svc.get("image", "")):
        print(name, svc["image"])')"
  [ -n "$services" ] || die "no service to build"
  echo "build: $(printf '%s\n' "$services" | awk '{print $1}' | tr '\n' ' ')" >&2

  local config="$scratch/buildkitd.toml"
  printf '%s\n' "$BUILDKITD_CONFIG" > "$config"
  docker buildx inspect "$BUILDER" >/dev/null 2>&1 || docker buildx create --name "$BUILDER" \
    --driver docker-container --bootstrap --buildkitd-config "$config" \
    --driver-opt "memory=$MEMORY,memory-swap=$MEMORY,cpu-period=100000,cpu-quota=$((CPUS * 100000)),cpu-shares=$CPU_SHARES,default-load=true" \
    >/dev/null
  capped "$tree/scripts/stack" --profile jobs build --builder "$BUILDER" $(printf '%s\n' "$services" | awk '{print $1}') >&2

  local image
  for image in $(printf '%s\n' "$services" | awk '{print $2}' | sort -u); do
    printf '%s=%s\n' "$image" "$(docker image inspect -f '{{.Id}}' "$image")"
  done
}

cmd_clean() {
  local tree; tree="$(scratch_tree "$1" 2>/dev/null || true)"; shift
  [ -z "$tree" ] || rm -rf "$tree"
  [ "$#" -eq 0 ] || docker image rm "$@" >/dev/null 2>&1 || true
  echo "clean: removed $tree" >&2
}

main() {
  local step="${1:-}"; shift || true
  case "$step" in
    build|clean) "cmd_$step" "$@" ;;
    *) die "unknown step '${step}'" 2 ;;
  esac
}
main "$@" </dev/null
