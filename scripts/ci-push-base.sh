#!/usr/bin/env bash
# SPDX-License-Identifier: AGPL-3.0-only
# The commit a push's run of test.yml checks its changes from:
#
#   scripts/ci-push-base.sh BEFORE      prints a commit (or BEFORE)
#
# A newer push to main or experimental cancels the run of the one before (test.yml's concurrency), so "the
# push's own before" would leave a cancelled run's commits unchecked: the setup page pictured only for the
# newest diff, the shrink-only tables and gitleaks only over the newest commits. This prints the head of the
# branch's newest push run of test.yml that passed, when it is an ancestor of HEAD; else BEFORE (no such run,
# GitHub not answering, or history rewritten). Reads GITHUB_REPOSITORY and GITHUB_REF_NAME; GH_TOKEN needs
# actions: read.
set -euo pipefail
before=${1:-}
sha="$(timeout 30 gh api \
  "repos/$GITHUB_REPOSITORY/actions/workflows/test.yml/runs?branch=$GITHUB_REF_NAME&event=push&status=success&per_page=1" \
  --jq '.workflow_runs[0].head_sha // empty' 2>/dev/null || true)"
if [[ "$sha" =~ ^[0-9a-f]{40}$ ]] && git cat-file -e "$sha^{commit}" 2>/dev/null \
    && git merge-base --is-ancestor "$sha" HEAD 2>/dev/null; then
  echo "$sha"
else
  echo "$before"
fi
