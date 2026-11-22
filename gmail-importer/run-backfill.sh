#!/usr/bin/env bash
# SPDX-License-Identifier: AGPL-3.0-only
# Supervised Gmail backfill for all accounts (smallest first so threads appear sooner). Resumable:
# each account checkpoints processed thread-ids, so a restart picks up where it left off.
set -uo pipefail
cd "$(dirname "${BASH_SOURCE[0]}")/.." || exit 1
. config/instance_settings.sh || exit 1
LOG="${DATA_DIR:?set DATA_DIR in config/instance.env}/gmail/backfill.log"
mkdir -p "$(dirname "$LOG")"
mapfile -t ACCOUNTS < <(instance_list GMAIL_ACCOUNTS | cut -d= -f1)
for acct in "${ACCOUNTS[@]}"; do
  echo "=== $acct START $(date -u +%FT%TZ) ===" >> "$LOG"
  python3 gmail-importer/gmail_backup.py --account "$acct" >> "$LOG" 2>&1 \
    || echo "  $acct exited non-zero (will resume on restart)" >> "$LOG"
done
echo "ALL GMAIL ACCOUNTS DONE $(date -u +%FT%TZ)" >> "$LOG"
