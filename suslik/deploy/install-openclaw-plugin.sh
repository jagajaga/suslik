#!/usr/bin/env bash
# SPDX-License-Identifier: AGPL-3.0-only
# Copies the suslik-cards OpenClaw plugin into OpenClaw's extensions on the host that runs it (over ssh).
# It still has to be enabled in openclaw.json (plugins.allow + plugins.entries."suslik-cards") and OpenClaw
# restarted while idle. Usage: deploy/install-openclaw-plugin.sh <ssh-host>
# OPENCLAW_EXTENSIONS_DIR (required): the extensions directory on that host, e.g. /path/to/openclaw/extensions.
set -euo pipefail
HOST="${1:?usage: deploy/install-openclaw-plugin.sh <ssh-host>}"
DIR="$(cd "$(dirname "$0")/../openclaw-plugin/suslik-cards" && pwd)"
DEST="${OPENCLAW_EXTENSIONS_DIR:?set OPENCLAW_EXTENSIONS_DIR, e.g. /path/to/openclaw/extensions}/suslik-cards"
ssh "$HOST" "mkdir -p $DEST/node_modules && ln -sfn /app $DEST/node_modules/openclaw"
scp -q "$DIR/index.js" "$DIR/package.json" "$DIR/openclaw.plugin.json" "$HOST:$DEST/"
echo "installed into $HOST:$DEST"
