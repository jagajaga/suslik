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
said=$(mktemp "${TMPDIR:-/tmp}/tg-said.XXXXXX")     # each account's `RESULT <n> chat`; the run says their sum last
trap 'rm -f "$said"' EXIT
while read -r account; do
  [ -n "$account" ] || continue
  if [ "${SCHEDULER:-}" = container ]; then
    name="${COMPOSE_PROJECT_NAME:-$(basename "$PWD")}-telegram-backup-daily-$account-$$"
    docker-compose run --rm -T --name "$name" -e TELEGRAM_ACCOUNT="$account" telegram-backup bash bin/daily.sh "$@" </dev/null \
      | tee -a "$said"
    r=${PIPESTATUS[0]}
    # 125 with the container still there: Docker (the stack's docker-proxy) went away under the client, a server
    # update restarting it ("error waiting for container: unexpected EOF"), while the backup itself goes on. Wait for
    # it instead of failing: 2026-12-02 the run was reported failed at 12:21 and finished fine at 15:03.
    if [ "$r" = 125 ]; then
      for _ in $(seq 1 60); do docker inspect "$name" >/dev/null 2>&1 && break; sleep 10; done
      if docker inspect "$name" >/dev/null 2>&1; then
        echo "telegram-backup: lost Docker under the run (a server update?); waiting for it to finish"
        r=$(docker wait "$name" 2>/dev/null | tail -1)
        case "$r" in ''|*[!0-9]*) r=125 ;; esac
        docker rm -f "$name" >/dev/null 2>&1 || true
      fi
    fi
  else
    TELEGRAM_ACCOUNT="$account" telegram-backup/bin/daily.sh "$@" </dev/null | tee -a "$said"
    r=${PIPESTATUS[0]}
  fi
  if [ "$r" != 0 ]; then failed+=("$account (exit $r)"); fi
done <<<"$accounts"
# every account's chats with new messages, as the run's last line (scripts/action_outcome.py); none said: no line
grep -qE '^RESULT [0-9]+ chat$' "$said" && echo "RESULT $(awk '/^RESULT [0-9]+ chat$/ { s += $2 } END { print s + 0 }' "$said") chat"
if [ "${#failed[@]}" -gt 0 ]; then
  echo "telegram-backup: failed for ${failed[*]}" >&2
  exit 1
fi
exit "$rc"
