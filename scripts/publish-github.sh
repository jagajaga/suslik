#!/usr/bin/env bash
# SPDX-License-Identifier: AGPL-3.0-only
# Publish the public tree to its own repository, one export at a time: build and scan the
# export of HEAD (scripts/publish-export.sh), lay it over the public repository's branch as
# one new commit, and push that commit. Never a force-push, and never this repository's history.
#
#   PUBLISH_REMOTE=git@github.com:OWNER/REPO.git scripts/publish-github.sh [-m MESSAGE] [--dry-run]
#
#   PUBLISH_REMOTE        the public repository (required)
#   PUBLISH_BRANCH        its branch (default main)
#   PUBLISH_AUTHOR_NAME   the author of the public commits (required; docs/PUBLISH_CHECKLIST.md)
#   PUBLISH_AUTHOR_EMAIL
#   -m MESSAGE            the commit's message (default: "chore: update the public tree")
#   --dry-run             build, scan and commit, show what would change, push nothing
#
# An empty public repository gets the export's own single commit. A tree identical to the
# published one pushes nothing. Run it on the installation itself: the scans need its settings
# and its people registry, and gitleaks is required (the pinned one from scripts/dev).
set -euo pipefail
ROOT="$(cd "$(dirname "$(readlink -f "${BASH_SOURCE[0]}")")/.." && pwd)"
usage() { sed -n '3,18p' "$0"; exit 2; }

message="chore: update the public tree"; dry=0
while [ $# -gt 0 ]; do
  case "$1" in
    -m) [ $# -ge 2 ] || usage; message="$2"; shift 2 ;;
    --dry-run) dry=1; shift ;;
    *) usage ;;
  esac
done
remote="${PUBLISH_REMOTE:-}"; branch="${PUBLISH_BRANCH:-main}"
[ -n "$remote" ] || { echo "publish-github: set PUBLISH_REMOTE" >&2; usage; }
[ -n "${PUBLISH_AUTHOR_NAME:-}" ] && [ -n "${PUBLISH_AUTHOR_EMAIL:-}" ] \
  || { echo "publish-github: set PUBLISH_AUTHOR_NAME and PUBLISH_AUTHOR_EMAIL" >&2; exit 2; }
# The public repository must never see this one: refuse a remote that is one of ours.
if git -C "$ROOT" remote -v | awk '{print $2}' | grep -qxF -- "$remote"; then
  echo "publish-github: $remote is a remote of this repository" >&2; exit 1
fi
if [ -n "$(git -C "$ROOT" status --porcelain --untracked-files=no)" ]; then
  echo "publish-github: uncommitted changes are not published (the export reads HEAD)" >&2
fi

tmp="$(mktemp -d)"; trap 'rm -rf "$tmp"' EXIT
GITLEAKS="${GITLEAKS:-$("$ROOT/scripts/dev" gitleaks)}" PUBLISH_REQUIRE_GITLEAKS=1 \
  "$ROOT/scripts/publish-export.sh" "$tmp/export"

pub="$tmp/public"
git init -q "$pub"
git -C "$pub" remote add origin "$remote"
id=(-c user.name="$PUBLISH_AUTHOR_NAME" -c user.email="$PUBLISH_AUTHOR_EMAIL")
if git -C "$pub" ls-remote --exit-code --heads origin "$branch" >/dev/null; then
  git -C "$pub" fetch -q --depth 1 origin "$branch"
  git -C "$pub" checkout -q -b "$branch" FETCH_HEAD
  # Exactly the export's files: drop everything, then add the export back.
  git -C "$pub" rm -rq --cached .
  find "$pub" -mindepth 1 -maxdepth 1 ! -name .git -exec rm -rf {} +
  (cd "$tmp/export" && tar --exclude=./.git -cf - .) | tar -x -C "$pub"
  git -C "$pub" add -A
  if git -C "$pub" diff --cached --quiet; then
    echo "publish-github: the published tree is already this one; nothing to push" >&2; exit 0
  fi
  git -C "$pub" "${id[@]}" commit -q -m "$message"
else
  echo "publish-github: $branch does not exist yet; publishing the export's first commit" >&2
  git -C "$pub" fetch -q "$tmp/export" main
  git -C "$pub" checkout -q -b "$branch" FETCH_HEAD
fi

git -C "$pub" --no-pager log -1 --format='publish-github: %h %an <%ae> %s' >&2
git -C "$pub" --no-pager show --stat --format= HEAD | tail -n 1 >&2
if [ "$dry" = 1 ]; then
  echo "publish-github: --dry-run, nothing pushed" >&2; exit 0
fi
git -C "$pub" push -q origin "HEAD:refs/heads/$branch"     # fast-forward only: a moved branch fails here
echo "publish-github: pushed to $remote $branch" >&2
