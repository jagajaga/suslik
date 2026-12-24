#!/usr/bin/env bash
# SPDX-License-Identifier: AGPL-3.0-only
# Daily WhatsApp import — INCREMENTAL (keeps the local media cache so each run only downloads the
# changed DB + new media, and copies only new media to S3). Scheduled 16:30 (config/jobs.toml), after a phone's
# daily backup upload. Single-instance; logs to whatsapp-importer/data/daily-<date>.log.
set -uo pipefail
ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$ROOT" || exit 1
. config/instance_settings.sh || exit 1
# The importer's container writes to WHATSAPP_DATA_DIR; every script here reads whatsapp-importer/data, a link to it
# (scripts/stack-init.py). A checkout set up in a new place had no link: the import read an empty folder of its own.
if [ -n "${WHATSAPP_DATA_DIR:-}" ]; then
  [ -e whatsapp-importer/data ] || ln -sfn "$WHATSAPP_DATA_DIR" whatsapp-importer/data
  if [ "$(readlink -f whatsapp-importer/data)" != "$(readlink -f "$WHATSAPP_DATA_DIR")" ]; then
    echo "WhatsApp was not imported: whatsapp-importer/data is not a link to WHATSAPP_DATA_DIR" >&2; exit 1
  fi
fi
mkdir -p whatsapp-importer/data
exec 9>"whatsapp-importer/data/.daily.lock"
flock -n 9 || { echo "another WhatsApp import is already running — skipping this tick"; exit 0; }
LOG="whatsapp-importer/data/daily-$(date +%F).log"
exec 3>&1                     # the scheduler's own log: where the run's RESULT line goes
exec >>"$LOG" 2>&1
MSGS="whatsapp-importer/data/whatsapp-messages.jsonl"
count_messages() { if [ -f "$MSGS" ]; then wc -l < "$MSGS"; else echo 0; fi; }
echo "===== $(date '+%F %T') daily WhatsApp import (incremental, keep-local) ====="
# paused by the owner in the apps (Memory ▸ WhatsApp ▸ Backup; scripts/sources.py): nothing new is taken
if why=$(python3 scripts/sources.py allowed backup whatsapp 2>/dev/null); [ $? = 1 ]; then
  echo "skipped: $why"; echo "===== $(date '+%F %T') done (rc=0) ====="; exit 0
fi
before=$(count_messages)
began=$(date +%s)
WHATSAPP_KEEP_LOCAL=1 scripts/whatsapp-import.sh
rc=$?
# what this run saved, for the apps' "Back up now" line (scripts/action_outcome.py): the messages it added
[ "$rc" = 0 ] && after=$(count_messages) && echo "RESULT $(( after > before ? after - before : 0 )) message" >&3
# a phone still without its own key, or whose backup is still uploading: "partial: Imported 2 of 3 phones; +0303 needs
# its own backup key." (not a failure: the apps, ./install doctor and the health monitor all say it so;
# scripts/whatsapp_summary.py)
[ "$rc" = 0 ] && python3 scripts/whatsapp_summary.py --since "$began" whatsapp-importer/data >&3
echo "===== $(date '+%F %T') done (rc=$rc) ====="
exit $rc   # F-030: propagate the import's exit code so systemd OnFailure alerts actually fire
