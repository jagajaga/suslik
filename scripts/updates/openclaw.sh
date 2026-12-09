#!/usr/bin/env bash
# SPDX-License-Identifier: AGPL-3.0-only
# Upgrade the assistant's gateway (OpenClaw) the way docs/UPDATES.md describes, in steps the
# self-administration service calls one at a time:
#
#   openclaw.sh plan     VERSION   print what would be done; changes nothing
#   openclaw.sh backup   VERSION   state archive + copies of the two files that change
#   openclaw.sh apply    VERSION   pull, build the derived image, switch, recreate the gateway
#   openclaw.sh verify   VERSION   version, health, Telegram channel
#   openclaw.sh rollback VERSION   put the copies back and recreate the gateway
#
# Only for the older layout (docker-compose.yml + openclaw-browser/). It does not run
# `openclaw doctor --fix`: a release that needs a state migration is for a human, and verify
# fails on it so the service rolls back. Never executed against a real upgrade yet - it is off
# unless SELFADMIN_UPDATES=on. Secret values are never printed: .env is edited by key.
set -euo pipefail
ROOT="$(cd "$(dirname "$(readlink -f "${BASH_SOURCE[0]}")")/../.." && pwd)"
cd "$ROOT"
. config/instance_settings.sh
STEP="${1:?step}"; VERSION="${2:?version}"
[[ "$VERSION" =~ ^[0-9]{4}\.[0-9]{1,2}\.[0-9]{1,3}$ ]] || { echo "bad version" >&2; exit 2; }
[ "${STACK_LAYOUT:-legacy}" = legacy ] || { echo "not automated on this layout; see docs/UPDATES.md" >&2; exit 3; }

SERVICE=openclaw-gateway
CONTAINER="${COMPOSE_PROJECT_NAME:?}-${SERVICE}-1"
NEW_IMAGE="mybot/openclaw-browser:${VERSION}"
TAG="selfadmin-${VERSION}"
DOCKERFILE=openclaw-browser/Dockerfile
BACKUPS="${HOME}/backups"

env_get() { grep -E "^$1=" .env | head -1 | cut -d= -f2-; }
env_set() {   # replace or append KEY=value in .env without showing the file
  local tmp; tmp="$(mktemp .env.XXXXXX)"; chmod 600 "$tmp"
  awk -v k="$1" -v v="$2" 'BEGIN{d=0} $0 ~ "^"k"=" {print k"="v; d=1; next} {print} END{if(!d) print k"="v}' .env >"$tmp"
  mv "$tmp" .env
}
wait_healthy() {
  for _ in $(seq 1 150); do
    curl -fsS --max-time 3 http://127.0.0.1:18789/healthz >/dev/null 2>&1 && return 0
    sleep 2
  done
  return 1
}

case "$STEP" in
  plan)
    echo "1. archive openclaw/ (without the workspace) to $BACKUPS, copy .env and openclaw.json to *.bak-$TAG"
    echo "2. docker pull ghcr.io/openclaw/openclaw:$VERSION; build $NEW_IMAGE with the current Chromium"
    echo "3. OPENCLAW_IMAGE=$NEW_IMAGE in .env; docker-compose up -d --no-deps $SERVICE; wait for health"
    echo "4. verify: version, health, Telegram channel (scripts/check-openclaw-telegram.sh --dry-run)"
    echo "5. on any failure: restore both copies, recreate the gateway on the old image"
    ;;
  backup)
    mkdir -p "$BACKUPS"
    tar --exclude=openclaw/workspace -czf "$BACKUPS/openclaw-pre-${VERSION}-$(date +%Y%m%d).tgz" openclaw
    chmod 600 "$BACKUPS"/openclaw-pre-"${VERSION}"-*.tgz
    cp -p .env ".env.bak-$TAG"
    cp -p openclaw/openclaw.json "openclaw/openclaw.json.bak-$TAG"
    cp -p "$DOCKERFILE" "$DOCKERFILE.bak-$TAG"
    echo "backup done"
    ;;
  apply)
    OLD_IMAGE="$(env_get OPENCLAW_IMAGE)"
    [ -n "$OLD_IMAGE" ] || { echo "OPENCLAW_IMAGE is not set in .env" >&2; exit 1; }
    docker pull -q "ghcr.io/openclaw/openclaw:${VERSION}" >/dev/null
    sed -i -E "s|^FROM ghcr.io/openclaw/openclaw:.*$|FROM ghcr.io/openclaw/openclaw:${VERSION}|" "$DOCKERFILE"
    CHROMIUM_FROM_IMAGE="$OLD_IMAGE" OPENCLAW_IMAGE="$NEW_IMAGE" openclaw-browser/build.sh >/dev/null
    # the image must hold $VERSION and no older OpenClaw than the state was written by (scripts/openclaw_version.py)
    python3 scripts/openclaw_version.py check "$NEW_IMAGE" || { docker rmi "$NEW_IMAGE" >/dev/null 2>&1 || true; exit 1; }
    env_set OPENCLAW_IMAGE "$NEW_IMAGE"
    docker-compose up -d --no-deps "$SERVICE" >/dev/null
    wait_healthy || { echo "the gateway did not become healthy on $VERSION" >&2; exit 1; }
    echo "gateway recreated on $VERSION"
    ;;
  verify)
    docker exec "$CONTAINER" node dist/index.js --version 2>/dev/null | grep -qF "$VERSION" \
      || { echo "the running gateway does not report $VERSION" >&2; exit 1; }
    wait_healthy || { echo "health check failed" >&2; exit 1; }
    scripts/check-openclaw-telegram.sh --dry-run >/dev/null 2>&1 || { echo "the Telegram channel is not healthy" >&2; exit 1; }
    # No commit: the version is the setting OPENCLAW_IMAGE in .env (the checkout stays a public commit). Recorded
    # where the installer and every build read it, so none puts an older OpenClaw under the gateway.
    python3 scripts/openclaw_version.py record "$VERSION" "mybot/openclaw-browser:${VERSION}" || true
    echo "verified; run 'openclaw doctor' by hand to see whether it suggests a migration"
    ;;
  rollback)
    [ -f ".env.bak-$TAG" ] || { echo "no backup of .env for this upgrade" >&2; exit 1; }
    cp -p ".env.bak-$TAG" .env
    [ -f "openclaw/openclaw.json.bak-$TAG" ] && cp -p "openclaw/openclaw.json.bak-$TAG" openclaw/openclaw.json
    [ -f "$DOCKERFILE.bak-$TAG" ] && cp -p "$DOCKERFILE.bak-$TAG" "$DOCKERFILE"
    docker-compose up -d --no-deps "$SERVICE" >/dev/null
    wait_healthy || { echo "the gateway did not become healthy after the rollback" >&2; exit 1; }
    echo "rolled back; if the old version refuses migrated state, restore $BACKUPS/openclaw-pre-${VERSION}-*.tgz (docs/UPDATES.md)"
    ;;
  *) echo "unknown step" >&2; exit 2 ;;
esac
