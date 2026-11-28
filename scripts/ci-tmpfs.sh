#!/usr/bin/env bash
# SPDX-License-Identifier: AGPL-3.0-only
# A temporary directory and a home in memory (/dev/shm) for one CI job on the build server, whose disk is
# shared with every other job there: a test that writes and closes an SQLite file waited seconds for each
# sync (the gateway's restart tests took 15 to 26 s there and under a second in memory; the unit tests
# the same). The tests and what they check are unchanged; only where their scratch files live.
#
#   scripts/ci-tmpfs.sh make NAME >> "$GITHUB_ENV"   prints TMPDIR=, CI_HOME= (for a step's HOME) and CI_TMPFS=
#   scripts/ci-tmpfs.sh remove                        removes $CI_TMPFS (an `if: always()` step)
#
# NAME is unique to the job (run, attempt, job and matrix index). A job killed before its remove step
# leaves its directory: `make` removes this user's suslik-ci-* directories older than STALE_MIN first
# (longer than any job may run). Memory used here counts against the runners' own memory cap.
set -euo pipefail
ROOT_DIR=/dev/shm
STALE_MIN=240

case "${1:-}" in
  make)
    name="${2:?usage: ci-tmpfs.sh make NAME}"
    [[ "$name" =~ ^[A-Za-z0-9._-]+$ ]] || { echo "ci-tmpfs: bad name $name" >&2; exit 2; }
    find "$ROOT_DIR" -maxdepth 1 -name 'suslik-ci-*' -user "$(id -u)" -mmin +"$STALE_MIN" -exec rm -rf {} + 2>/dev/null || true
    dir="$ROOT_DIR/suslik-ci-$name"
    rm -rf "$dir"
    mkdir -m 700 "$dir" "$dir/tmp" "$dir/home"
    echo "CI_TMPFS=$dir"
    echo "TMPDIR=$dir/tmp"
    echo "CI_HOME=$dir/home"
    ;;
  remove)
    dir="${CI_TMPFS:-}"
    [ -n "$dir" ] || exit 0
    case "$dir" in "$ROOT_DIR"/suslik-ci-*) rm -rf "$dir" ;; *) echo "ci-tmpfs: not ours: $dir" >&2; exit 1 ;; esac
    ;;
  *) echo "usage: $0 make NAME | remove" >&2; exit 2 ;;
esac
