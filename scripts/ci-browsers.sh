#!/usr/bin/env bash
# SPDX-License-Identifier: AGPL-3.0-only
# The setup page's Playwright suite, run INSIDE the pinned Playwright image (setup.yml, job
# browsers) with the repository mounted at the current directory and `npm ci` already done on the
# host. The image has Chromium, Firefox and WebKit and their system libraries, which the runner
# (no sudo) does not. The container starts as root only to add packages to the container's own
# file system (zbar-tools: the tests scan the done screen's QR code); it then hands over to the
# runner's uid and gid, so everything written to the mounted checkout belongs to the runner and
# no git call runs as root. The page is built from SETUP_COMMIT: git is not asked.
#
#   HOST_UID=... HOST_GID=... SETUP_COMMIT=<sha> scripts/ci-browsers.sh [playwright test arguments]
set -euo pipefail
: "${HOST_UID:?set HOST_UID to the uid of the runner user}" "${HOST_GID:?set HOST_GID to the gid of the runner user}"
: "${SETUP_COMMIT:?set SETUP_COMMIT to the commit the page is built from}"

if [ "$(id -u)" = 0 ]; then
  command -v node >/dev/null && [ "$(node -p 'process.versions.node.split(".")[0]')" -ge 24 ] \
    || { echo "::error::the Playwright image has node $(node --version 2>&1), the page needs 24 or newer" >&2; exit 1; }
  missing=()
  command -v python3 >/dev/null || missing+=(python3)
  command -v zbarimg >/dev/null || missing+=(zbar-tools)
  if [ "${#missing[@]}" -gt 0 ]; then
    apt-get update -qq && apt-get install -y -qq --no-install-recommends "${missing[@]}"
  fi
  zbarimg --version >/dev/null
  # npm and Playwright keep their caches under $HOME: a fresh one, outside the checkout.
  install -d -o "$HOST_UID" -g "$HOST_GID" /tmp/home
  exec setpriv --reuid="$HOST_UID" --regid="$HOST_GID" --clear-groups \
    env HOME=/tmp/home "$0" "$@"
fi

[ "$(id -u)" = "$HOST_UID" ] || { echo "::error::running as uid $(id -u), not the runner's $HOST_UID" >&2; exit 1; }
cd setup/e2e
npx playwright test "$@"
