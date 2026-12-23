#!/usr/bin/env bash
# SPDX-License-Identifier: AGPL-3.0-only
# Hourly vault snapshot (safety net for bot writes + LiveSync mishaps).
#
# Bare-repo + explicit --work-tree (the classic dotfiles pattern): the git dir lives OUTSIDE
# the vault (~/.vault-snapshots.git), so Obsidian/LiveSync never see a .git folder and never
# sync repo internals to devices. Workspace churn and Obsidian trash are excluded.
#
# Rollback examples:
#   vgit log --oneline                                  # find the good snapshot
#   vgit checkout <rev> -- "Diary/2023-05-12.md"      # restore one file
#   vgit checkout <rev> -- .                            # restore everything
# where: alias vgit='git --git-dir=$HOME/.vault-snapshots.git --work-tree=$VAULT_HOST_DIR'
set -euo pipefail
# The snapshots' own store, whatever git's environment says: an installation that points git at another object store for
# its read-only checkout must not make this repository unreadable, or keep a snapshot's files outside it.
unset GIT_OBJECT_DIRECTORY GIT_ALTERNATE_OBJECT_DIRECTORIES GIT_INDEX_FILE GIT_WORK_TREE GIT_COMMON_DIR
GIT_DIR="$HOME/.vault-snapshots.git"
. "$(dirname "$(readlink -f "${BASH_SOURCE[0]}")")/../config/instance_settings.sh"
WORK_TREE="${VAULT_HOST_DIR:?set VAULT_HOST_DIR in config/instance.env}"

# single-instance: a timer tick and a manual run must never race on the git index
exec 9>"$HOME/.vault-snapshot.lock"
if ! flock -n 9; then
  echo "snapshot already in progress — skipping" >&2
  exit 0
fi

g() { git --git-dir="$GIT_DIR" --work-tree="$WORK_TREE" "$@"; }

# Under the flock nothing else uses this repo, so a leftover index.lock is from a crashed run
# (one sat there from 2026-08-01 to 2026-10-10 and silently blocked every snapshot).
rm -f "$GIT_DIR/index.lock"

if [ ! -d "$GIT_DIR" ]; then
  git init --bare -q "$GIT_DIR"
  printf '%s\n' '.obsidian/workspace*' '.trash/' '.smart-env/' > "$GIT_DIR/info/exclude"
  g config user.name "vault-snapshot"
  g config user.email "vault-snapshot@localhost"
fi

g add -A
if ! g diff --cached --quiet 2>/dev/null; then
  g commit -q -m "vault snapshot $(date '+%F %T')"
fi
