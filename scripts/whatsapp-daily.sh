#!/usr/bin/env bash
# SPDX-License-Identifier: AGPL-3.0-only
# Daily WhatsApp import — INCREMENTAL (keeps the local media cache so each run only downloads the
# changed DB + new media, and copies only new media to S3). Scheduled 16:30 (config/jobs.toml), after a phone's
# daily backup upload. Single-instance; logs to whatsapp-importer/data/daily-<date>.log.
set -uo pipefail
ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$ROOT" || exit 1
mkdir -p whatsapp-importer/data
exec 9>"whatsapp-importer/data/.daily.lock"
flock -n 9 || { echo "another WhatsApp import is already running — skipping this tick"; exit 0; }
LOG="whatsapp-importer/data/daily-$(date +%F).log"
exec >>"$LOG" 2>&1
echo "===== $(date '+%F %T') daily WhatsApp import (incremental, keep-local) ====="
# paused by the owner in the apps (Memory ▸ WhatsApp ▸ Backup; scripts/sources.py): nothing new is taken
if why=$(python3 scripts/sources.py allowed backup whatsapp 2>/dev/null); [ $? = 1 ]; then
  echo "skipped: $why"; echo "===== $(date '+%F %T') done (rc=0) ====="; exit 0
fi
WHATSAPP_KEEP_LOCAL=1 scripts/whatsapp-import.sh
rc=$?
echo "===== $(date '+%F %T') done (rc=$rc) ====="
exit $rc   # F-030: propagate the import's exit code so systemd OnFailure alerts actually fire
