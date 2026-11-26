#!/usr/bin/env bash
# SPDX-License-Identifier: AGPL-3.0-only
# garmin-sync for module garmin (config/jobs.toml): the owner's Garmin Connect data into the store the assistant's
# garmin skill reads (OPENCLAW_CONFIG_DIR/garmin), with the login the apps saved (Settings ▸ Connections ▸ Garmin,
# scripts/connectors_more.py) under MYBOT_STATE_DIR/garmin. Neither the login nor its session reaches the assistant.
set -euo pipefail
cd "$(dirname "$(readlink -f "${BASH_SOURCE[0]}")")/.."
. config/instance_settings.sh
export GARMIN_STATE_DIR="${MYBOT_STATE_DIR:-$HOME/.local/state/suslik}/garmin"
export GARMIN_DATA_DIR="${OPENCLAW_CONFIG_DIR:-$PWD/openclaw}/garmin"
if [ ! -s "$GARMIN_STATE_DIR/credentials.json" ]; then
  echo "garmin-sync: not signed in (Settings ▸ Connections ▸ Garmin in the apps); nothing to do"
  exit 0
fi
exec python3 garmin-sync/sync.py "$@"
