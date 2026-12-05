#!/usr/bin/env bash
# SPDX-License-Identifier: AGPL-3.0-only
# Daily: the owner's life timeline and profiles of the people he deals with most, written from his records with every
# line's sources (scripts/memory_consolidate.py; docs/MEMORY.md "Timeline and profiles"). Two steps:
#   1. graph-tools/memory_evidence.py in the graph-tools image (the graph and the raw-text index; no AI): for each
#      unit (one subject, one year) whose facts changed, its facts and the records they came from;
#   2. scripts/memory_consolidate.py here: the graph's model (GRAPH_LLM_*) writes dated statements citing that
#      evidence, checked against it, saved per unit, and the notes in the vault's MEMORY_SUMMARY_DIR are rewritten.
# At most MEMORY_CONSOLIDATE_PASS_UNITS units (8) a run; with the Claude subscription, inside the feeders' weekly share
# (it stops, keeping what it wrote, when the cap pauses them). MEMORY_CONSOLIDATE=0: off. flock = no overlap.
# The evidence is private data: a 0600 temporary file, removed at the end. Last line: `RESULT <n> unit`.
#
#   ./memory-consolidate.sh
set -u
export PATH=/usr/local/bin:/usr/bin:/bin:$PATH
cd "$(dirname "$(readlink -f "${BASH_SOURCE[0]}")")" || exit 1
. config/instance_settings.sh || exit 1
LOG=memory-consolidate.log
log() { echo "[$(date '+%F %T')] $*" >> "$LOG"; }
. scripts/feeder-guard.sh || exit 1
[ "${MEMORY_CONSOLIDATE:-1}" != 0 ] || { log "memory-consolidate: off (MEMORY_CONSOLIDATE=0)"; exit 0; }
exec 9>./.memory-consolidate.lock
flock -n 9 || { log "previous memory-consolidate still running; skipping"; exit 0; }
if feeder_cap_paused "${GRAPH_LLM_PROVIDER:-openai}"; then log "memory-consolidate paused: $FEEDER_CAP_WHY"; exit 0; fi
log "memory-consolidate START"
umask 077
req=$(mktemp "${TMPDIR:-/tmp}/consolidate-req.XXXXXX") && ev=$(mktemp "${TMPDIR:-/tmp}/consolidate-ev.XXXXXX") \
  || { log "memory-consolidate: no temporary file"; exit 0; }
trap 'rm -f "$req" "$ev"' EXIT
python3 scripts/memory_consolidate.py request > "$req" 2>>"$LOG" || { log "memory-consolidate: the state cannot be read"; exit 0; }
if ! timeout 3600 docker-compose run --rm --no-deps -T \
    -e MEMORY_CONSOLIDATE_PEOPLE="${MEMORY_CONSOLIDATE_PEOPLE:-30}" -e MEMORY_SUMMARY_DIR="${MEMORY_SUMMARY_DIR:-Memory Summaries}" \
    graph-tools python memory_evidence.py < "$req" > "$ev" 2>>"$LOG"; then
  log "memory-consolidate: the evidence step failed (the graph or the index is not ready); resumes next run"
  exit 0
fi
out=$(python3 scripts/memory_consolidate.py write --evidence "$ev" 2>>"$LOG")
echo "$out" | grep -v '^RESULT ' >> "$LOG"
log "memory-consolidate END"
echo "$out" | grep '^RESULT ' | tail -1
exit 0
