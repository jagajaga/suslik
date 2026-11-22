#!/bin/bash
# SPDX-License-Identifier: AGPL-3.0-only
# The livesync-bridge does NOT reconnect when CouchDB restarts: its internal DB
# handle goes undefined and it then silently fails EVERY write with
# "Cannot read properties of undefined (reading 'getDBEntryMeta')" while still
# reporting the container as "Up". The watchdog below streams the bridge's own
# output and, on a sustained burst of that error (BRIDGE_ERR_THRESHOLD matches
# within BRIDGE_ERR_WINDOW seconds), lets the entrypoint exit non-zero so
# Docker's `restart: unless-stopped` recreates the container and it reconnects.
# This self-heals any cause of the disconnect, not just a CouchDB restart.
set -uo pipefail

mkdir -p /app/dat

# compose cannot express "unset": it passes this marker when BRIDGE_IGNORE is not configured,
# and the patched PeerStorage.ts then uses its built-in default (audio and video stay here).
if [ "${BRIDGE_IGNORE-}" = "__default__" ]; then unset BRIDGE_IGNORE; fi

# A fresh CouchDB has no LiveSync database yet. PUT is idempotent (412 when it exists).
if [ "${BRIDGE_CREATE_DB:-0}" = "1" ]; then
  printf 'user = "%s:%s"\n' "${COUCHDB_USER:-admin}" "${COUCHDB_PASSWORD}" |
    curl -sS -o /dev/null --max-time 20 --config - -X PUT \
      "${COUCHDB_URL:-http://couchdb:5984}/${LIVESYNC_DB:-obsidian}" || true
fi

cat > /app/dat/config.json <<CONF
{
  "peers": [
    {
      "type": "couchdb",
      "name": "server",
      "group": "vault",
      "url": "${COUCHDB_URL:-http://couchdb:5984}",
      "database": "${LIVESYNC_DB:-obsidian}",
      "username": "${COUCHDB_USER:-admin}",
      "password": "${COUCHDB_PASSWORD}",
      "passphrase": "${LIVESYNC_PASSPHRASE:-}",
      "obfuscatePassphrase": "",
      "customChunkSize": 55,
      "chunkSplitterVersion": "v3-rabin-karp",
      "enableCompression": false,
      "baseDir": ""
    },
    {
      "type": "storage",
      "name": "filesystem",
      "group": "vault",
      "baseDir": "/vault/",
      "scanOfflineChanges": true,
      "useChokidar": ${BRIDGE_USE_CHOKIDAR:-false}
    }
  ]
}
CONF

# Native deletion-reconcile loop. The Deno fs watcher misses bulk/offline vault
# deletions (and the offline scan can't notice deletions at all), so CouchDB can
# keep a deleted folder forever (a Gmail export once bloated it this way). This
# periodically deletes CouchDB file-docs whose file is gone from /vault. It runs
# only at STEADY STATE (after a settle delay) so it never races a device-add
# that's still being materialised to disk, and reconcile-deletions.py aborts on
# an empty vault or a >10% mass-delete. Tunable/off via the BRIDGE_RECONCILE_* env.
if [ "${BRIDGE_RECONCILE:-on}" = "on" ]; then
  (
    sleep "${BRIDGE_RECONCILE_FIRST_DELAY:-300}"
    while true; do
      RECONCILE_VAULT=/vault python3 /app/reconcile-deletions.py --apply 2>&1 | sed 's/^/[reconcile] /'
      sleep "${BRIDGE_RECONCILE_INTERVAL:-1800}"
    done
  ) &
fi

ERR_THRESHOLD="${BRIDGE_ERR_THRESHOLD:-5}"
ERR_WINDOW="${BRIDGE_ERR_WINDOW:-120}"

# Run the bridge and pipe its combined output through the watchdog. The watchdog
# re-emits every line (so logs are unchanged) and counts disconnect errors in a
# sliding time window. When the bridge is broken it spews these continuously, so
# the read end closing on exit sends SIGPIPE to deno and the container goes down.
deno task run 2>&1 | {
  errs=0
  win_start=$SECONDS
  while IFS= read -r line; do
    printf '%s\n' "$line"
    if [[ "$line" == *getDBEntryMeta* || "$line" == *"dispatch failed after retries"* ]]; then
      if (( SECONDS - win_start > ERR_WINDOW )); then
        errs=0
        win_start=$SECONDS
      fi
      errs=$(( errs + 1 ))
      if (( errs >= ERR_THRESHOLD )); then
        printf '%s\n' "[watchdog] ${errs} CouchDB-disconnect errors within ${ERR_WINDOW}s — exiting so Docker restarts the bridge to reconnect." >&2
        exit 1
      fi
    fi
  done
}

# Reached if the bridge stream ends for any reason (clean exit, crash, or
# watchdog trip). Always exit non-zero so the container is restarted.
echo "[entrypoint] bridge stream ended — exiting so Docker restarts the bridge." >&2
exit 1
