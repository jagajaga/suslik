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
#
# A merge queue batch (.mergify.yml, merge_method merge-batch) lands as a merge commit of its tested branch, with that
# branch's tree: then this prints the branch's head when its pull request run of test.yml passed with a "CI verdict"
# (the full tier), and the push checks nothing again. The queue runs the full tier once per batch, not twice.
set -euo pipefail
before=${1:-}
QUEUE_PREFIX=mergify/merge-queue/     # .mergify.yml's queue_branch_prefix (tests/test_workflows.py holds them equal)
tested="$(git rev-parse -q --verify 'HEAD^2' 2>/dev/null || true)"
if [ -n "$tested" ] && [ "$(git rev-parse 'HEAD^{tree}')" = "$(git rev-parse "$tested^{tree}")" ]; then
  for run in $(timeout 30 gh api \
      "repos/$GITHUB_REPOSITORY/actions/workflows/test.yml/runs?head_sha=$tested&event=pull_request&status=success&per_page=20" \
      --jq ".workflow_runs[] | select(.head_branch | startswith(\"$QUEUE_PREFIX\")) | .id" 2>/dev/null || true); do
    [[ "$run" =~ ^[0-9]+$ ]] || continue
    if timeout 30 gh api --paginate "repos/$GITHUB_REPOSITORY/actions/runs/$run/jobs?per_page=100" \
        --jq '.jobs[] | select(.name == "CI verdict" and .conclusion == "success") | .id' 2>/dev/null | grep -q .; then
      echo "$tested"
      exit 0
    fi
  done
fi
sha="$(timeout 30 gh api \
  "repos/$GITHUB_REPOSITORY/actions/workflows/test.yml/runs?branch=$GITHUB_REF_NAME&event=push&status=success&per_page=1" \
  --jq '.workflow_runs[0].head_sha // empty' 2>/dev/null || true)"
if [[ "$sha" =~ ^[0-9a-f]{40}$ ]] && git cat-file -e "$sha^{commit}" 2>/dev/null \
    && git merge-base --is-ancestor "$sha" HEAD 2>/dev/null; then
  echo "$sha"
else
  echo "$before"
fi
