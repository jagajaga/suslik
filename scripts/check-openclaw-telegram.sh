#!/usr/bin/env bash
# SPDX-License-Identifier: AGPL-3.0-only
# OpenClaw Telegram channel watchdog — run by openclaw-watch.timer every ~10 min.
# NOT a pure observer: this one RESTARTS the gateway container when the channel is wedged.
#
# THE FAILURE IT CATCHES (observed 2026-07-29 01:11 UTC -> 2026-08-03, 5 days of silence):
#   The Telegram ingress worker dies (429 "Too Many Requests" + a network flap during the
#   daily channel restart). OpenClaw's internal health-monitor then logs
#       [telegram:default] health-monitor: restarting (reason: stopped)
#   every 10-15 min FOREVER but never actually respawns the provider — not one
#   "starting provider" line follows it (570 no-op attempts were logged over 5 days).
#   Docker's healthcheck only probes /healthz, which is pure liveness and knows nothing
#   about channels, so the container reports "healthy" the whole time the bot is deaf.
#
# DETECTION: >= RESTART_MIN "health-monitor: restarting" lines inside WINDOW_MIN, with
#   ZERO recovery markers ("starting provider" / "isolated polling ingress started").
#   A channel that is genuinely restarting ALWAYS logs a recovery marker within seconds,
#   so a transient blip cannot trip this — only the no-op loop can.
#
# Usage:
#   check-openclaw-telegram.sh                 # normal run (detect + recover)
#   check-openclaw-telegram.sh --dry-run       # report verdict, never touch the container
#   SINCE=2026-07-30T00:00:00 UNTIL=2026-07-30T01:00:00 \
#     check-openclaw-telegram.sh --dry-run     # backtest against a historical window
set -uo pipefail

ROOT="$(cd "$(dirname "$(readlink -f "${BASH_SOURCE[0]}")")/.." && pwd)"
. "$ROOT/config/instance_settings.sh" || exit 1
MON="$ROOT/.monitor"
NOTIFY="$ROOT/scripts/notify-telegram.sh"
CONTAINER="${COMPOSE_PROJECT_NAME:-suslik}-openclaw-gateway-1"
COMPOSE_SVC=openclaw-gateway
PATH=/usr/local/bin:/usr/bin:/bin

WINDOW_MIN="${WINDOW_MIN:-45}"      # how far back to look
RESTART_MIN="${RESTART_MIN:-3}"     # no-op restarts needed before we act
COOLDOWN="${COOLDOWN:-7200}"        # never bounce the container more than once per 2h
SINCE="${SINCE:-${WINDOW_MIN}m}"
UNTIL="${UNTIL:-}"

DRY=0
[ "${1:-}" = "--dry-run" ] && DRY=1

mkdir -p "$MON"
now=$(date +%s)
say() { echo "[openclaw-watch] $*"; }

logs() {
  # shellcheck disable=SC2086
  docker logs --since "$SINCE" ${UNTIL:+--until "$UNTIL"} "$CONTAINER" 2>&1 |
    sed -e 's/\x1b\[[0-9;]*m//g'
}

# --- container must actually be up; if it is not, that is a different problem ---------
state=$(docker inspect -f '{{.State.Status}}' "$CONTAINER" 2>/dev/null || echo missing)
if [ "$state" != "running" ]; then
  say "container state=$state — not the wedged-channel case, leaving it alone"
  [ "$DRY" = 1 ] || "$NOTIFY" "🛑 openclaw-gateway container is '$state' (not running). The Telegram bot is down and the watchdog will not auto-start it. Check: docker ps -a | grep openclaw" || true
  exit 0
fi

LOG="$(logs)"
restarts=$(grep -c 'health-monitor: restarting' <<<"$LOG" || true)
recovery=$(grep -cE 'starting provider|isolated polling ingress started' <<<"$LOG" || true)
traffic=$(grep -cE 'Inbound message|outbound send ok' <<<"$LOG" || true)

say "window=${SINCE}${UNTIL:+..$UNTIL} restarts=$restarts recovery=$recovery traffic=$traffic"

if [ "$restarts" -lt "$RESTART_MIN" ] || [ "$recovery" -gt 0 ]; then
  say "VERDICT: healthy (no wedged-channel signature)"
  exit 0
fi

say "VERDICT: WEDGED — ${restarts} no-op health-monitor restarts, zero provider starts"
if [ "$DRY" = 1 ]; then
  say "dry-run: would restart $COMPOSE_SVC"
  exit 0
fi

# --- cooldown: if we already bounced it recently, escalate instead of looping ---------
last=$(cat "$MON/openclaw-last-restart" 2>/dev/null || echo 0)
if [ $((now - last)) -lt "$COOLDOWN" ]; then
  say "cooldown active ($(( (now - last) / 60 ))m since last restart) — escalating instead"
  "$NOTIFY" "🛑 OpenClaw Telegram channel is wedged AGAIN $(( (now - last) / 60 ))m after a watchdog restart. Restarting is not fixing it — needs a look. journalctl --user -u openclaw-watch -n 50" || true
  exit 1
fi

say "restarting $COMPOSE_SVC"
echo "$now" > "$MON/openclaw-last-restart"
if ! (cd "$ROOT" && docker-compose restart "$COMPOSE_SVC"); then
  "$NOTIFY" "🛑 OpenClaw Telegram channel wedged and 'docker-compose restart $COMPOSE_SVC' FAILED. Manual fix needed." || true
  exit 1
fi

# --- verify the channel actually came back, do not just assume ------------------------
sleep 45
verify=$(docker logs --since 3m "$CONTAINER" 2>&1 | sed -e 's/\x1b\[[0-9;]*m//g' |
  grep -cE 'starting provider|isolated polling ingress started' || true)
if [ "${verify:-0}" -gt 0 ]; then
  say "recovered (provider restarted)"
  "$NOTIFY" "✅ OpenClaw Telegram channel was wedged (${restarts} no-op health-monitor restarts) — watchdog restarted the gateway and the channel is polling again." || true
  exit 0
fi

say "restart did NOT bring the provider back"
"$NOTIFY" "🛑 OpenClaw Telegram channel was wedged; watchdog restarted the gateway but the provider did NOT come back within 45s. Manual fix needed: docker logs --tail 50 $CONTAINER" || true
exit 1
