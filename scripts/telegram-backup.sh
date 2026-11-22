#!/usr/bin/env bash
# SPDX-License-Identifier: AGPL-3.0-only
# The daily Telegram backup, wherever the tools are.
#   inside the scheduler container: run the pipeline in its own image (tdl, 7-Zip, rclone)
#   on a host with the tools built into telegram-backup/bin: run it directly
set -euo pipefail
cd "$(dirname "$(readlink -f "${BASH_SOURCE[0]}")")/.."
if [ "${SCHEDULER:-}" = container ]; then
  exec docker-compose run --rm -T telegram-backup bash bin/daily.sh "$@"
fi
exec telegram-backup/bin/daily.sh "$@"
