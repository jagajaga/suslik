#!/usr/bin/env bash
# SPDX-License-Identifier: AGPL-3.0-only
# A warm virtualenv of the locked test requirements for a CI unit job, kept on the runner's machine: making one
# and installing into it took 15 s of each gate shard's 2.5 minutes (18 Dec). One per interpreter and requirement
# files (their bytes), made once under a lock and only read after: no job installs into another's, and a new lock
# or a new interpreter makes a new one. One untouched for PRUNE_DAYS is removed, when no job holds its lock.
#
#   scripts/ci-venv.sh REQUIREMENTS...   makes or finds it; VIRTUAL_ENV=DIR into $GITHUB_ENV, DIR/bin into $GITHUB_PATH
set -euo pipefail
PRUNE_DAYS=3
root="${SUSLIK_CI_VENVS:-$HOME/.cache/suslik-ci-venvs}"
python="${PYTHON:-python}"
[ "$#" -gt 0 ] || { echo "usage: ci-venv.sh REQUIREMENTS..." >&2; exit 2; }
key="$({ "$python" -c 'import sys; print(sys.version, sys.base_prefix)'; cat "$@"; } | sha256sum | cut -c1-16)"
dir="$root/$key"
mkdir -p "$root"
exec 9>"$root/$key.lock"
flock 9
if [ ! -f "$dir/.complete" ]; then
  rm -rf "$dir"
  "$python" -m venv "$dir"
  reqs=()
  for r in "$@"; do reqs+=(-r "$r"); done
  "$dir/bin/python" -m pip install -q --require-hashes "${reqs[@]}" >&2
  touch "$dir/.complete"
fi
touch "$dir/.complete"            # in use: not pruned
exec 9>&-
for old in "$root"/*/.complete; do
  [ -e "$old" ] || continue
  d="${old%/.complete}"
  if [ "$d" != "$dir" ] && [ -n "$(find "$old" -mtime +"$PRUNE_DAYS")" ]; then
    (flock -n 8 && rm -rf "$d") 8>"$d.lock" || true
  fi
done
echo "VIRTUAL_ENV=$dir" >> "${GITHUB_ENV:-/dev/stdout}"
echo "$dir/bin" >> "${GITHUB_PATH:-/dev/stdout}"
