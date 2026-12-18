#!/usr/bin/env bash
# SPDX-License-Identifier: AGPL-3.0-only
# A test command that drives Chromium against servers of its own on localhost, run in CI in the pinned Playwright
# image with no network but its own loopback.
#
# Why: Chromium drops every request still waiting for a connection when an address of any network interface it sees
# comes or goes (net::ERR_NETWORK_CHANGED), localhost's too. On the CI box each container another job starts or stops
# adds or removes interfaces, so a page opened by a Chromium on the box itself sometimes never loaded: 3 of 48 tests
# of run 50034485586, as nine networks of other jobs went. In here nothing changes but what the tests do.
#
# The checkout and RUNNER_TEMP are mounted where they are, the runner's two tool caches (setup-node's and
# setup-python's) read-only with the job's PATH, so the command runs with the job's own node and Python. The browsers
# are the image's, of the version the tests' lockfile names (tests/test_workflows.py). /etc/passwd: the runner's uid
# has a name in here too (Playwright asks for its home directory when HOME is not set).
#
# /tmp is in memory: the tests' servers keep SQLite files there and wait for every sync, and the box's disk is shared
# with image builds. With it on the disk, 97% busy, one test file took 170 s against 94 s in memory, and the asker
# page's 5 minutes ran out with no test failed. A whole run leaves about 30 MB there; the limit is for a runaway.
#
#   scripts/ci-offline-browser.sh NAME COMMAND [ARGUMENT...]
#       NAME ends in -$GITHUB_RUN_ID-$GITHUB_RUN_ATTEMPT: the job removes the container by it however it ended
#       (scripts/ci-containers.sh remove-own). Variables set on the step reach the command when they are listed below.
set -euo pipefail
: "${PLAYWRIGHT_IMAGE:?the workflow pins it}" "${RUNNER_TEMP:?run by a CI job}" "${GITHUB_WORKSPACE:?run by a CI job}" \
  "${RUNNER_TOOL_CACHE:?run by a CI job}"
name="${1:?usage: ci-offline-browser.sh NAME COMMAND...}"
shift
[ "$#" -gt 0 ] || { echo "usage: ci-offline-browser.sh NAME COMMAND..." >&2; exit 2; }

exec docker run --rm --init --ipc=host --network none --label "suslik.ci=${GITHUB_RUN_ID:-}" --name "$name" \
  --cgroup-parent ghr-browsers.slice --cpus 4 -e LP_NUM_THREADS=2 --user "$(id -u):$(id -g)" -e HOME=/tmp \
  --tmpfs /tmp:exec,mode=1777,size=1g \
  -v "$GITHUB_WORKSPACE:$GITHUB_WORKSPACE" -v "$RUNNER_TEMP:$RUNNER_TEMP" \
  -v "$RUNNER_TOOL_CACHE:$RUNNER_TOOL_CACHE:ro" -v /opt/hostedtoolcache:/opt/hostedtoolcache:ro \
  -v /etc/passwd:/etc/passwd:ro \
  -w "$GITHUB_WORKSPACE" -e PATH -e LD_LIBRARY_PATH -e RUNNER_TEMP -e CI -e GITHUB_ACTIONS -e GITHUB_STEP_SUMMARY \
  -e E2E_REQUIRE_BROWSER=1 -e SUSLIK_TEST_RETRIES -e ASKER_PYTHON -e ASKER_SHOTS \
  "$PLAYWRIGHT_IMAGE" "$@"
