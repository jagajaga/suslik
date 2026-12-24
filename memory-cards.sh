#!/usr/bin/env bash
# SPDX-License-Identifier: AGPL-3.0-only
# Daily: the cards about the owner's life, brought up to date with what is new in his messages
# (scripts/memory_cards_daily.py; docs/MEMORY.md "Cards"). On his Claude subscription only, inside the feeders' weekly
# share. No cards yet: nothing to do. MEMORY_CARDS=0: off. flock = no overlap. Last line: `RESULT <n> cards`.
#
#   ./memory-cards.sh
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
log "memory-cards START"
umask 077
out=$(python3 scripts/memory_cards_daily.py 2>>"$LOG") || { log "memory-cards: stopped; the same messages are read next time"; exit 1; }
echo "$out" >> "$LOG"
log "memory-cards END"
echo "$out" | grep '^RESULT ' | tail -1
