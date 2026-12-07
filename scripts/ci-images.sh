#!/usr/bin/env bash
# SPDX-License-Identifier: AGPL-3.0-only
# An image a CI job built on the build server's shared Docker daemon, removed by its exact name (the
# run's own tag), however the job ended. Built under a fixed tag (suslik-gateway:ci, scan/NAME:ci), every
# build left the one before it behind without a name: hundreds of them filled the box's disk (Dec 2026).
#
#   scripts/ci-images.sh remove NAME...   remove each NAME (repository:tag of this run) and so its layers
#                                         no other image uses; a name that is gone already is fine. Never
#                                         fails the job: what cannot be removed is said, and the box's
#                                         janitor (scripts/ci-janitor.sh) removes it later by its label.
set -uo pipefail
[ "${1:-}" = remove ] || { echo "usage: $0 remove NAME..." >&2; exit 2; }
shift
for name in "$@"; do
  [[ "$name" =~ ^[a-z0-9][a-z0-9._/-]*:ci-[0-9]+-[0-9]+$ ]] || { echo "::warning::ci-images: refusing '$name' (not a name of this run)"; continue; }
  if out="$(timeout --kill-after=5 60 docker image rm "$name" 2>&1)"; then
    echo "ci-images: removed $name"
  elif grep -qi 'no such image' <<<"$out"; then
    echo "ci-images: $name is gone already"
  else
    echo "::warning::ci-images: $name not removed: $out"
  fi
done
exit 0
