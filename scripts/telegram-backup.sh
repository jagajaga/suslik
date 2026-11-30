#!/usr/bin/env bash
# SPDX-License-Identifier: AGPL-3.0-only
# The daily Telegram backup, wherever the tools are.
#   inside the scheduler container: run the pipeline in its own image (tdl, 7-Zip, rclone)
#   on a host with the tools built into telegram-backup/bin: run it directly
# Every account in turn: the default one, then each of TELEGRAM_ACCOUNTS (scripts/telegram_accounts.py;
# docs/modules/telegram.md, "Several accounts"). An account that fails does not stop the next one; the run
# fails when any did.
set -uo pipefail
cd "$(dirname "$(readlink -f "${BASH_SOURCE[0]}")")/.." || exit 1
# paused by the owner in the apps (Memory ▸ Telegram ▸ Backup; scripts/sources.py)
if why=$(python3 scripts/sources.py allowed backup telegram 2>/dev/null); [ $? = 1 ]; then
  echo "skipped: $why"; exit 0
fi
accounts=$(python3 scripts/telegram_accounts.py); rc=$?
[ -n "$accounts" ] || accounts=main
failed=()
while read -r account; do
  [ -n "$account" ] || continue
  if [ "${SCHEDULER:-}" = container ]; then
    docker-compose run --rm -T -e TELEGRAM_ACCOUNT="$account" telegram-backup bash bin/daily.sh "$@" </dev/null
  else
    TELEGRAM_ACCOUNT="$account" telegram-backup/bin/daily.sh "$@" </dev/null
  fi
  r=$?
  if [ "$r" != 0 ]; then failed+=("$account (exit $r)"); fi
done <<<"$accounts"
if [ "${#failed[@]}" -gt 0 ]; then
  echo "telegram-backup: failed for ${failed[*]}" >&2
  exit 1
fi
exit "$rc"
