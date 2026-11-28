#!/usr/bin/env bash
# SPDX-License-Identifier: AGPL-3.0-only
# Every 30 minutes: the episodes of each connector whose memory the owner turned on (the connectors' out/episodes,
# written by their sandboxes) -> Graphiti, via the connectors-feeder service (graphiti-feeder/connectors_feeder.py).
# Nothing is fed until the owner switches a connector's memory on (Memory ▸ the source); fetching costs nothing.
#
# Like whatsapp-graph-incremental.sh: one run at a time (flock), the Claude subscription's pause respected
# (feeder_cap_paused), and each connector's pass takes its episodes from the owner's memory-import cap first
# (import_reserve, scripts/memory_import.py) and books what it sent after (import_settle), so connector episodes count
# toward the same dollar or subscription-share cap as Telegram, WhatsApp and Gmail and pause with it.
# Log: connectors-incremental.log.
set -u
export PATH=/usr/local/bin:/usr/bin:/bin:$PATH
cd "$(dirname "$(readlink -f "${BASH_SOURCE[0]}")")" || exit 1
. config/instance_settings.sh || exit 1
LOG=connectors-incremental.log
log() { echo "[$(date '+%F %T')] $*" >> "$LOG"; }
PASS_EPISODES="${CONNECTORS_PASS_EPISODES:-60}"
LLM_PROVIDER="${GRAPH_LLM_PROVIDER:-openai}"
LLM_MODEL="${GRAPH_LLM_MODEL:-deepseek-v4-flash}"
LLM_BASE_URL="${GRAPH_LLM_BASE_URL:-https://api.deepseek.com}"
. scripts/feeder-guard.sh || exit 1

exec 9>./.connectors-incremental.lock
flock -n 9 || { log "connectors-incremental: another run is still going; skipping"; exit 0; }

# "<id> <source>" of every connector with memory on (the registry the connector service writes)
list=$(python3 scripts/memory_import.py connectors 2>>"$LOG") || list=""
[ -n "$list" ] || exit 0                 # none is on: nothing to do, and nothing to log every 30 minutes
log "connectors-incremental START"

while read -r id source; do
  [ -n "$id" ] || continue
  # the owner's switch is read live (the registry file can be a few minutes behind it)
  source_on memory "$source" || { log "$id: skipping: $SOURCE_OFF_WHY"; continue; }
  if feeder_cap_paused "$LLM_PROVIDER"; then log "stop: $FEEDER_CAP_WHY"; break; fi
  import_reserve "$source" "$PASS_EPISODES"
  [ "$IMPORT_GRANT" != 0 ] || { log "stop: the memory-import cap is reached (resumes when it allows)"; break; }
  eps=$PASS_EPISODES; [ "$IMPORT_GRANT" = all ] || eps=$IMPORT_GRANT
  # the host-wide guard of the other feeders: a slot, and memory to spare (scripts/feeder-guard.sh)
  if ! feeder_wait_resources "${CONNECTORS_WAIT_S:-3600}" || ! feeder_slot_acquire 21600; then
    log "$id: host busy or no feeder slot (${FEEDER_RESOURCES_WHY:-slots}); resumes on the next run"
    import_settle "$source" - "$IMPORT_GRANT"
    break
  fi
  out=$(mktemp /tmp/feeder-cx.XXXXXX)
  timeout 3600 docker-compose --profile feeder run --rm --no-deps \
    -e FEEDER_LLM_PROVIDER="$LLM_PROVIDER" -e FEEDER_LLM_MODEL="$LLM_MODEL" -e FEEDER_LLM_BASE_URL="$LLM_BASE_URL" \
    connectors-feeder --connector "$id" --max-episodes "$eps" >"$out" 2>&1 </dev/null
  rc=$?
  feeder_slot_release
  cat "$out" >> "$LOG"
  log "$id rc=$rc: $(grep -E '^(done|aborted):' "$out" | tail -1)"
  import_settle "$source" "$out" "$IMPORT_GRANT"
  rm -f "$out"
  [ "$rc" = 0 ] || log "$id: pass failed (rc=$rc); resumes on the next run"
done <<< "$list"
log "connectors-incremental END"
exit 0
