#!/usr/bin/env bash
# SPDX-License-Identifier: AGPL-3.0-only
# Thinking-block replay watchdog — run by openclaw-watch.timer every ~10 min.
# PURE OBSERVER: alerts only, never touches the container (a restart cannot fix
# this — the remedy is a config change, and only a human should decide that).
#
# WHY THIS EXISTS
#   agents.defaults.thinkingDefault was "off" from 2026-07-14 to work around
#   Anthropic 400s — "Invalid signature in thinking block" — where thinking-block
#   signatures corrupted on replay across long tool-use turns. On 2026-08-03 it
#   was set back to "adaptive", because the evidence did not support a standing
#   workaround: the fault fired in exactly ONE session (70ca8a82, 2026-06-22, 28
#   retries inside it) and never again across the following 21 days and ~33
#   thinking-enabled sessions — on OpenClaw v2026.4.11, two majors behind the
#   current 2026.7.1, which ships replay guards (validateReplayTurns,
#   dropThinkingBlocks, stripThinkingBlocksFromMessage).
#
#   That re-enable is a bet on the evidence. This script is the tripwire: if the
#   bet is wrong, it says so within ~10 minutes instead of going unnoticed for
#   six weeks, and it names the exact one-line revert.
#
# Usage:
#   check-openclaw-thinking.sh              # normal run
#   check-openclaw-thinking.sh --dry-run    # report only, never notify
#   SINCE=2026-06-22T15:00:00Z UNTIL=2026-06-22T16:00:00Z \
#     check-openclaw-thinking.sh --dry-run  # backtest a historical window
set -uo pipefail

ROOT="$(cd "$(dirname "$(readlink -f "${BASH_SOURCE[0]}")")/.." && pwd)"
. "$ROOT/config/instance_settings.sh" || exit 1
MON="$ROOT/.monitor"
NOTIFY="$ROOT/scripts/notify-telegram.sh"
CONTAINER="${COMPOSE_PROJECT_NAME:-suslik}-openclaw-gateway-1"
PATH=/usr/local/bin:/usr/bin:/bin

WINDOW_MIN="${WINDOW_MIN:-15}"     # timer fires every 10 min; overlap on purpose
COOLDOWN="${COOLDOWN:-21600}"      # 6h between alerts — it is a config decision
SINCE="${SINCE:-${WINDOW_MIN}m}"
UNTIL="${UNTIL:-}"

DRY=0
[ "${1:-}" = "--dry-run" ] && DRY=1

mkdir -p "$MON"
now=$(date +%s)
say() { echo "[openclaw-thinking] $*"; }

state=$(docker inspect -f '{{.State.Status}}' "$CONTAINER" 2>/dev/null || echo missing)
if [ "$state" != "running" ]; then
  say "container state=$state — nothing to inspect"
  exit 0
fi

# shellcheck disable=SC2086
LOG=$(docker logs --since "$SINCE" ${UNTIL:+--until "$UNTIL"} "$CONTAINER" 2>&1 |
  sed -e 's/\x1b\[[0-9;]*m//g')

hits=$(grep -ciE 'invalid signature in thinking block' <<<"$LOG" || true)
say "window=${SINCE}${UNTIL:+..$UNTIL} signature_400s=$hits"

if [ "${hits:-0}" -eq 0 ]; then
  say "VERDICT: clean"
  exit 0
fi

say "VERDICT: thinking-block signature 400s are back ($hits in window)"
if [ "$DRY" = 1 ]; then
  say "dry-run: would alert"
  exit 0
fi

last=$(cat "$MON/thinking-last-alert" 2>/dev/null || echo 0)
if [ $((now - last)) -lt "$COOLDOWN" ]; then
  say "cooldown active — not re-alerting"
  exit 0
fi
echo "$now" > "$MON/thinking-last-alert"

"$NOTIFY" "⚠️ OpenClaw: \"Invalid signature in thinking block\" 400s are back (${hits}× in the last ${WINDOW_MIN}m). This is the fault that made thinking \"off\" before 2026-08-03. Revert with: sed -i 's/thinkingDefault: \"adaptive\"/thinkingDefault: \"off\"/' ~/suslik/openclaw/openclaw.json (hot-reloads, no restart). Then tell Claude the re-enable bet was wrong." || true
exit 0
