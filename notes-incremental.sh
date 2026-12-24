#!/usr/bin/env bash
# SPDX-License-Identifier: AGPL-3.0-only
# Every few hours: the owner's diary and notes (the own-writing folders of config/rules/notes_folders.json) ->
# Graphiti (graphiti-feeder/notes_feeder.py). Each pass sends at most NOTES_PASS_EPISODES notes (default 100) and
# resumes per file at the next run, so the first import of a large diary goes in over a few runs. Same extraction
# model as the other incrementals (GRAPH_LLM_*), under the same caps: the subscription's pause, the owner's
# memory-import cap (import_reserve / import_settle, source "notes") and a host-wide feeder slot. A folder another
# source feeds is never fed (scripts/sources.py other-folders, passed to the feeder as NOTES_OTHER_FOLDERS).
# flock = no overlap. The last line says what went in: `RESULT <n> note` (scripts/action_outcome.py).
# Its schedule is the vault's description (connectors/platform/vault/connector.json, runs: notes): every three hours
# but not at 03:45, since the 04:30 backup waits for the graph's writers (connectors/platform/graph, quiesce).
#
#   ./notes-incremental.sh [notes-feeder arguments, e.g. --dry-run]
set -u
export PATH=/usr/local/bin:/usr/bin:/bin:$PATH
cd "$(dirname "$(readlink -f "${BASH_SOURCE[0]}")")" || exit 1
. config/instance_settings.sh || exit 1
LOG=notes-incremental.log
log() { echo "[$(date '+%F %T')] $*" >> "$LOG"; }
. scripts/feeder-guard.sh || exit 1
source_on memory notes || { log "notes-incremental skipping: $SOURCE_OFF_WHY"; exit 0; }
exec 9>./.notes-incremental.lock
flock -n 9 || { log "previous notes-incremental still running; skipping"; exit 0; }
LLM_PROVIDER="${GRAPH_LLM_PROVIDER:?set GRAPH_LLM_PROVIDER in config/instance.env}"
PASS_EPISODES="${NOTES_PASS_EPISODES:-100}"
if feeder_cap_paused "$LLM_PROVIDER"; then log "notes-incremental paused: $FEEDER_CAP_WHY"; exit 0; fi
others=$(python3 scripts/sources.py other-folders notes 2>>"$LOG") \
  || { log "notes-incremental: the folders other sources feed cannot be read; nothing fed"; exit 0; }
import_reserve notes "$PASS_EPISODES"
[ "$IMPORT_GRANT" != 0 ] || { log "notes-incremental: the memory-import cap is reached (resumes when it allows)"; exit 0; }
eps=$PASS_EPISODES; [ "$IMPORT_GRANT" = all ] || eps=$IMPORT_GRANT
# book the pass with the import (its ledger and progress; scripts/memory_import.py): SENT notes, empty = unknown
settle() {
  python3 scripts/memory_import.py settle --source notes --reserved "$( [ "$IMPORT_GRANT" = all ] && echo 0 || echo "$IMPORT_GRANT")" \
    --episodes "$1" >/dev/null 2>>"$LOG" || true
}
dry=""; for a in "$@"; do [ "$a" != --dry-run ] || dry=1; done
if ! feeder_wait_resources "${NOTES_WAIT_S:-3600}" || ! feeder_slot_acquire "${NOTES_WAIT_S:-3600}"; then
  log "notes-incremental: host busy or no feeder slot (${FEEDER_RESOURCES_WHY:-slots}); resumes on the next run"
  settle 0
  exit 0
fi
log "notes-incremental START"
pass_out=$(mktemp "${TMPDIR:-/tmp}/notes-pass.XXXXXX")
timeout 10800 docker-compose --profile feeder run --rm --no-deps \
  -e FEEDER_LLM_PROVIDER="$LLM_PROVIDER" -e FEEDER_LLM_MODEL="${GRAPH_LLM_MODEL:-}" -e FEEDER_LLM_BASE_URL="${GRAPH_LLM_BASE_URL:-}" \
  -e NOTES_OTHER_FOLDERS="$others" \
  notes-feeder --max-episodes "$eps" "$@" > "$pass_out" 2>&1 </dev/null \
  || echo "[$(date '+%F %T')] notes-feeder exited non-zero (resumes next run)" >> "$pass_out"
feeder_slot_release
cat "$pass_out" >> "$LOG"
# what the pass put into memory: the import's ledger, and the apps' "Feed now" line; no DONE line: no count
sent=$(sed -nE 's/^DONE: ([0-9]+) ingested.*/\1/p' "$pass_out" | tail -1)
failed=""; ! feed_all_failed "$pass_out" || failed=1
rm -f "$pass_out"
if [ -n "$dry" ]; then settle 0; log "notes-incremental END (dry run: ${sent:-?} would go in)"; exit 0; fi
settle "${sent:-}"
log "notes-incremental END"
[ -n "$sent" ] && echo "RESULT $sent note"
[ -z "$failed" ] || { log "$FEED_ALL_FAILED"; echo "$FEED_ALL_FAILED"; exit 1; }
exit 0
