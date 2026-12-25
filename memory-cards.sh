#!/usr/bin/env bash
# SPDX-License-Identifier: AGPL-3.0-only
# Daily: the cards about the owner's life, brought up to date with what is new in his messages
# (scripts/memory_cards_daily.py; docs/MEMORY.md "Cards"). On his Claude subscription only, inside the feeders' weekly
# share. MEMORY_CARDS=0: off. flock = no overlap. Last line: `RESULT <n> cards`.
#
#   ./memory-cards.sh          daily
#   ./memory-cards.sh first    hourly: makes the first cards once the imports have ended, and all of them again when
#                              far more messages have come (scripts/memory_subjects.py --due); else nothing
set -u
export PATH=/usr/local/bin:/usr/bin:/bin:$PATH
cd "$(dirname "$(readlink -f "${BASH_SOURCE[0]}")")" || exit 1
. config/instance_settings.sh || exit 1
LOG=memory-cards.log
log() { echo "[$(date '+%F %T')] $*" >> "$LOG"; }
. scripts/feeder-guard.sh || exit 1
[ "${MEMORY_CARDS:-1}" != 0 ] || { log "memory-cards: off (MEMORY_CARDS=0)"; exit 0; }
[ "${GRAPH_LLM_PROVIDER:-openai}" = claude-subscription ] || { log "memory-cards: needs the Claude subscription"; exit 0; }
exec 9>./.memory-cards.lock
flock -n 9 || { log "previous memory-cards still running; skipping"; exit 0; }
if feeder_cap_paused "$GRAPH_LLM_PROVIDER"; then log "memory-cards paused: $FEEDER_CAP_WHY"; exit 0; fi
[ "${1:-}" != first ] || python3 scripts/memory_subjects.py --due 2>>"$LOG" || exit 0
log "memory-cards START ${1:-}"
umask 077
stopped() {
  if feeder_cap_paused "$GRAPH_LLM_PROVIDER"; then log "memory-cards paused, and goes on later: $FEEDER_CAP_WHY"; exit 0; fi
  log "memory-cards: stopped; it goes on the next time"
  exit 1
}
if [ "${1:-}" = first ]; then python3 scripts/memory_subjects.py --first >>"$LOG" 2>&1 || stopped; fi
out=$(python3 scripts/memory_cards_daily.py 2>>"$LOG") || stopped
echo "$out" >> "$LOG"
log "memory-cards END"
echo "$out" | grep '^RESULT ' | tail -1
