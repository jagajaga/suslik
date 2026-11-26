#!/usr/bin/env bash
# SPDX-License-Identifier: AGPL-3.0-only
# The daily Telegram backup, wherever the tools are.
#   inside the scheduler container: run the pipeline in its own image (tdl, 7-Zip, rclone)
#   on a host with the tools built into telegram-backup/bin: run it directly
set -euo pipefail
cd "$(dirname "$(readlink -f "${BASH_SOURCE[0]}")")/.."
# paused by the owner in the apps (Memory ▸ Telegram ▸ Backup; scripts/sources.py)
if why=$(python3 scripts/sources.py allowed backup telegram 2>/dev/null); [ $? = 1 ]; then
  echo "skipped: $why"; exit 0
fi
if [ "${SCHEDULER:-}" = container ]; then
  exec docker-compose run --rm -T telegram-backup bash bin/daily.sh "$@"
fi
exec telegram-backup/bin/daily.sh "$@"
