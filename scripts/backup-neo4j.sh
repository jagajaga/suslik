#!/usr/bin/env bash
# SPDX-License-Identifier: AGPL-3.0-only
# Offline dump of the Graphiti Neo4j database (community edition => DB must be stopped).
# *** POST-BACKFILL ONLY *** — refuses to run while the backfill service or any feeder
# container is active. ~1-2 min of Neo4j downtime; graphiti-mcp reconnects on its own.
#
# Usage: scripts/backup-neo4j.sh [out-dir]     (default: ~/backups/neo4j/<date>)
set -euo pipefail
cd "$(dirname "$(readlink -f "${BASH_SOURCE[0]}")")/.." || exit 1
. config/instance_settings.sh || exit 1
# Bot data lives on the SECOND DISK (the volume, ~170G free), never root — see HANDOFF / memory.
OUT_DIR="${1:-${DATA_DIR:?set DATA_DIR in config/instance.env}/backups/neo4j/$(date +%F)}"

for svc in telegram-backfill.service telegram-backfill-shards.service; do
  if systemctl --user is-active --quiet "$svc"; then
    echo "REFUSING: $svc is active — dump only after the backfill completes." >&2
    exit 1
  fi
done
if docker ps --format '{{.Names}}' | grep -q graphiti-feeder; then
  echo "REFUSING: a feeder container is still running." >&2
  exit 1
fi

mkdir -p "$OUT_DIR"
# The neo4j image entrypoint drops privileges to the 'neo4j' user (uid 7474) for admin
# commands, so --user root is ignored; the host out-dir must be writable by that uid.
# Make this local backup dir world-writable (the user owns it).
chmod 777 "$OUT_DIR"
echo "stopping neo4j for an offline dump (graphiti-mcp will reconnect when it returns)..."
docker-compose stop neo4j
trap 'docker-compose start neo4j' EXIT    # ALWAYS bring the DB back, even if the dump fails

docker run --rm \
  -v "${COMPOSE_PROJECT_NAME:-suslik}_neo4j_data":/data \
  -v "$OUT_DIR":/backups \
  neo4j:5.26.0 \
  neo4j-admin database dump neo4j --to-path=/backups --overwrite-destination=true

echo "dump complete:"
ls -lh "$OUT_DIR"
