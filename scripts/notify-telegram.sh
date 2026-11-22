#!/usr/bin/env bash
# SPDX-License-Identifier: AGPL-3.0-only
# Send a Telegram DM to the owner via the bot. Usage: notify-telegram.sh "message"
#
# The bot token is read from secrets.env and handed to curl via `--config -` on stdin,
# so it NEVER appears in argv (ps-safe) and is never echoed. Message text is not secret.
set -euo pipefail
ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
MSG="${1:?usage: notify-telegram.sh \"message\"}"
. "$ROOT/config/instance_settings.sh"
OWNER_ID="${TELEGRAM_OWNER_ID:?set TELEGRAM_OWNER_ID in config/instance.env}"

TOKEN="$(grep -E '^TELEGRAM_BOT_TOKEN=' "$ROOT/secrets.env" | head -1 | cut -d= -f2-)"
if [ -z "$TOKEN" ]; then
  echo "notify: TELEGRAM_BOT_TOKEN not set in secrets.env" >&2
  exit 1
fi

API="${TELEGRAM_API_ROOT:-https://api.telegram.org}"
printf 'url = "%s/bot%s/sendMessage"\n' "${API%/}" "$TOKEN" |
  curl -sS --fail --max-time 20 --config - \
    --data-urlencode "chat_id=${OWNER_ID}" \
    --data-urlencode "text=${MSG}" \
    -o /dev/null

echo "notify: sent to ${OWNER_ID}" >&2
