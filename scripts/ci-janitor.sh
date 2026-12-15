#!/usr/bin/env bash
# SPDX-License-Identifier: AGPL-3.0-only
# The build server's janitor for what this repository's CI leaves on its shared Docker daemon
# (.github/workflows/janitor.yml, every two hours, as the runners' user in their slice). Every
# container, volume and image a CI job makes carries the label suslik.ci=<run id>
# (tests/test_ci_containers.py); a job removes its own when it ends, and this removes what a killed or
# cancelled job could not: anything with that label older than MAX_AGE_HOURS (default 6, longer than any
# job may run), by its exact ID. Never a prune, never anything without our label, never a builder
# (suslik.ci=builder, buildx_buildkit_*, suslik-ci-buildkit-*, suslik-ship-*) but one: a job's own buildx builder
# (images.yml, test.yml: buildx_buildkit_suslik-ci-<run>-<attempt>-<image>0, named by the job, which cannot carry a
# label), with its state volume, once it is older than MAX_AGE_HOURS: a killed job leaves it running (24 of them, 6 to
# 11 days old, on 14 Dec). Then it fails, so the run shows red, when the daemon's disk has less than MIN_FREE_GB
# (default 100) free.
#
#   scripts/ci-janitor.sh [--dry-run]
set -uo pipefail
DRY=""; [ "${1:-}" = --dry-run ] && DRY=1
MAX_AGE_HOURS="${MAX_AGE_HOURS:-6}" MIN_FREE_GB="${MIN_FREE_GB:-100}"
cutoff=$(( $(date +%s) - MAX_AGE_HOURS * 3600 ))
dk() { timeout --kill-after=5 120 docker "$@"; }
older() { local t; t="$(date -d "$1" +%s 2>/dev/null)" || return 1; [ "$t" -lt "$cutoff" ]; }
builder() { [[ "$1" =~ ^/?(buildx_buildkit_|suslik-ci-buildkit-|suslik-ship-) ]]; }
removed=0 failed=0
act() {   # what, then the docker command
  local what="$1"; shift
  if [ -n "$DRY" ]; then echo "would remove $what"; return; fi
  if out="$(dk "$@" 2>&1)"; then echo "removed $what"; removed=$((removed + 1)); else echo "::warning::$what: $out"; failed=$((failed + 1)); fi
}

while IFS=$'\t' read -r id label name; do
  [ -n "$id" ] || continue
  { [ "$label" = builder ] || builder "$name"; } && continue
  older "$(dk inspect -f '{{.Created}}' "$id" 2>/dev/null)" || continue
  act "container $name ($id, run $label)" rm -f -v "$id"
done < <(dk ps -a --filter label=suslik.ci --format $'{{.ID}}\t{{.Label "suslik.ci"}}\t{{.Names}}')

# A job's own builder, by its exact name (the pattern a job gives it), and its state volume.
while IFS=$'\t' read -r id name; do
  [[ "$name" =~ ^buildx_buildkit_suslik-ci-[0-9]+-[0-9]+-[a-z0-9-]+0$ ]] || continue
  older "$(dk inspect -f '{{.Created}}' "$id" 2>/dev/null)" || continue
  act "builder $name ($id)" rm -f -v "$id"
  dk volume inspect "${name}_state" >/dev/null 2>&1 && act "volume ${name}_state" volume rm "${name}_state"
done < <(dk ps -a --filter name=^buildx_buildkit_suslik-ci- --format $'{{.ID}}\t{{.Names}}')

while IFS=$'\t' read -r name label created; do
  [ -n "$name" ] || continue
  { [ "$label" = builder ] || builder "$name"; } && continue
  older "$created" || continue
  act "volume $name (run $label)" volume rm "$name"
done < <(for v in $(dk volume ls -q --filter label=suslik.ci --filter dangling=true); do
           dk volume inspect -f $'{{.Name}}\t{{index .Labels "suslik.ci"}}\t{{.CreatedAt}}' "$v"; done)

while IFS=$'\t' read -r id label created; do
  [ -n "$id" ] || continue
  [ "$label" = builder ] && continue
  older "$created" || continue
  act "image $id (run $label)" image rm "$id"
done < <(for i in $(dk images -q --no-trunc --filter label=suslik.ci | sort -u); do
           dk image inspect -f $'{{.Id}}\t{{index .Config.Labels "suslik.ci"}}\t{{.Created}}' "$i"; done)

root="$(dk info -f '{{.DockerRootDir}}' 2>/dev/null || echo /var/lib/docker)"
free_gb=$(df -P -BG "$root" 2>/dev/null | awk 'NR==2 {gsub("G","",$4); print $4}')
echo "janitor: removed $removed, could not remove $failed; $root has ${free_gb:-?} GB free (alarm under $MIN_FREE_GB)"
if [ -z "$free_gb" ] || [ "$free_gb" -lt "$MIN_FREE_GB" ]; then
  echo "::error::the build server's Docker disk has ${free_gb:-?} GB free, under $MIN_FREE_GB GB"
  exit 1
fi
