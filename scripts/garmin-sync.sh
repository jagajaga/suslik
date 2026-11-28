#!/usr/bin/env bash
# SPDX-License-Identifier: AGPL-3.0-only
# garmin-sync, the stackless installation's user timer (garmin-sync/garmin-sync.timer; under the stack the connectors tick runs
# Garmin): the owner's Garmin Connect data into the store the assistant's garmin skill reads (OPENCLAW_CONFIG_DIR/garmin),
# through the connector framework: from the session the apps saved (Settings ▸ Connections ▸ Garmin), with Garmin's
# password, sealed in the connector vault, opened only when the session has expired. With no sandbox on this host
# the adapter runs in this process (scripts/garmin_run.py). Nothing here holds a plain-text password; a login the old layout
# left in MYBOT_STATE_DIR/garmin/credentials.json is moved into the vault, in place, on the first run (scripts/garmin_migrate.py).
set -euo pipefail
cd "$(dirname "$(readlink -f "${BASH_SOURCE[0]}")")/.."
. config/instance_settings.sh
export GARMIN_STATE_DIR="${MYBOT_STATE_DIR:-$HOME/.local/state/suslik}/garmin"
export GARMIN_DATA_DIR="${OPENCLAW_CONFIG_DIR:-$PWD/openclaw}/garmin"
if [ ! -e "${MYBOT_STATE_DIR:-$HOME/.local/state/suslik}/connectors/garmin/on" ] && [ ! -e "$GARMIN_STATE_DIR/credentials.json" ] \
   && [ ! -e "$GARMIN_STATE_DIR/credentials.json.pre-vault" ]; then
  echo "garmin-sync: not signed in (Settings ▸ Connections ▸ Garmin in the apps); nothing to do"
  exit 0
fi
# the venv the old unit used (garminconnect, plus cryptography for the vault) when this host has one
py=python3
[ -x garmin-sync/.venv/bin/python ] && py=garmin-sync/.venv/bin/python
exec "$py" scripts/garmin_run.py "$@"
