#!/usr/bin/env bash
# SPDX-License-Identifier: AGPL-3.0-only
# Google Maps Timeline -> Graphiti, whenever the owner sends a new phone export to the assistant (maps-graph.path
# fires on the upload; maps-graph.timer every 15 min is the backstop). Google Takeout no longer has
# Timeline, so the phone export is the only source and the data is as new as his last export.
#   1. scripts/maps_upload.py scan: every new upload (bot inbound media, DATA_DIR/maps-takeout/inbox) is
#      merged into DATA_DIR/maps-takeout/merged-timeline.json (old exports kept; backup of the previous
#      file next to it) and its countries recorded. Cheap, no feeder lock.
#   2. If something merged is not in the graph yet: the maps-feeder service sends the new trips
#      (graphiti-feeder/maps_feeder.py, namespace `location`), then the uploads are marked as in the graph.
#
# Alongside the other feeders: maps writes only the `location` namespace, so step 2 runs while the Telegram and
# WhatsApp feeders do. It WAITS for one of the host-wide feeder slots and for free memory
# (scripts/feeder-guard.sh), and for the Gmail/meetings feeders; it never skips an upload. It does not start
# between MAPS_GRAPH_STOP_AT (11:00) and MAPS_GRAPH_RESUME_AT (13:05), the window the owner keeps around the
# 13:00 Telegram run (a pass is capped at 90 min).
# Cost guard: MAPS_GRAPH_DAILY_MAX_COST (USD/day, default 5 ~ 250 trips); the rest goes on the next run. Only
# for a paid API: with GRAPH_LLM_PROVIDER=claude-subscription the subscription cap is the only limit
# (feeder_dollar_capped / feeder_cap_paused in scripts/feeder-guard.sh).
# Log: maps-graph.log (scripts/healthcheck.py: an upload not in the graph 6 h after it arrived alerts).
set -u
export PATH=/usr/local/bin:/usr/bin:/bin:$PATH
cd "$(dirname "$(readlink -f "${BASH_SOURCE[0]}")")" || exit 1
. config/instance_settings.sh || exit 1
LOG=maps-graph.log
log() { echo "[$(date '+%F %T')] $*" >> "$LOG"; }

STATUS=data/maps-graph/status.json
SPENT=data/maps-graph/spent.json
DAILY_MAX_COST="${MAPS_GRAPH_DAILY_MAX_COST:-5}"
STOP_AT="${MAPS_GRAPH_STOP_AT:-11:00}"
RESUME_AT="${MAPS_GRAPH_RESUME_AT:-13:05}"
LOCK_WAIT_H="${MAPS_GRAPH_LOCK_WAIT_H:-20}"
LLM_PROVIDER="${GRAPH_LLM_PROVIDER:-openai}"
LLM_MODEL="${GRAPH_LLM_MODEL:-deepseek-v4-flash}"
LLM_BASE_URL="${GRAPH_LLM_BASE_URL:-https://api.deepseek.com}"
mkdir -p data/maps-graph
. scripts/feeder-guard.sh || exit 1

exec 7>./.maps-graph.lock
flock -n 7 || exit 0          # a run is already here (perhaps waiting for the feeder lock); it rescans first

scan() {   # merge what has arrived; sets $pending / $settling
  local out
  out=$(nice -n 10 ionice -c3 python3 scripts/maps_upload.py scan --status "$STATUS" 2>&1)
  local rc=$?
  printf '%s\n' "$out" | grep -v -E '^(settling|pending-ingest): ' | sed "s/^/[$(date '+%F %T')] /" >> "$LOG"
  [ "$rc" = 0 ] || { log "maps-graph scan FAILED (rc=$rc)"; return 1; }
  pending=$(printf '%s\n' "$out" | sed -n 's/^pending-ingest: //p')
  settling=$(printf '%s\n' "$out" | sed -n 's/^settling: //p')
}

scan || exit 1
for _ in $(seq 1 15); do                       # an upload still being written: wait until it settles
  [ "${settling:-0}" -gt 0 ] || break
  sleep 60
  scan || exit 1
done
[ "${pending:-0}" -gt 0 ] || exit 0           # nothing waiting for the graph: stay quiet
# paused in the apps (Memory ▸ Locations): the export is merged and waits; quiet after the first line a day
if ! source_on memory location; then
  grep -q "^\[$(date +%F).*$SOURCE_OFF_WHY" "$LOG" 2>/dev/null || log "maps-graph: $pending upload(s) wait: $SOURCE_OFF_WHY"
  exit 0
fi
log "maps-graph START ($pending upload(s) to feed)"

in_window() {   # true between STOP_AT and RESUME_AT (the Telegram run's slot)
  local now; now=$(date +%H%M)
  [ "$now" -ge "${STOP_AT/:/}" ] && [ "$now" -lt "${RESUME_AT/:/}" ]
}
deadline=$(( $(date +%s) + LOCK_WAIT_H * 3600 ))
got=0
while [ "$(date +%s)" -lt "$deadline" ]; do
  if in_window; then
    sleep $(( $(date -d "today $RESUME_AT" +%s) - $(date +%s) + 1 ))
    continue
  fi
  if feeder_wait_resources 600 && feeder_slot_acquire 600; then
    in_window && { feeder_slot_release; continue; }
    got=1; break
  fi
  [ -n "${logged_wait:-}" ] || { log "waiting: no feeder slot free or the host is busy ${FEEDER_RESOURCES_WHY:-}"; logged_wait=1; }
done
[ "$got" = 1 ] || { log "maps-graph FAILED: no feeder slot after ${LOCK_WAIT_H}h (retried by the timer)"; exit 1; }
for other in .gmail-incremental.lock .meetings-incremental.lock; do   # never alongside another feeder
  [ -e "$other" ] && flock -w 3600 "$other" true
done
scan || exit 1                                 # anything that arrived while waiting goes in this pass too

today=$(date +%F)
spent=$(python3 -c "import json,sys
try: d=json.load(open('$SPENT'))
except Exception: d={}
print(d.get('usd',0) if d.get('date')=='$today' else 0)")
cost_args=()
if feeder_dollar_capped "$LLM_PROVIDER"; then
  left=$(python3 -c "print(round($DAILY_MAX_COST - $spent, 2))")
  python3 -c "import sys; sys.exit(0 if $left >= 0.02 else 1)" || { log "stop: daily cost guard \$$DAILY_MAX_COST reached; resumes tomorrow"; log "maps-graph END"; exit 0; }
  cost_args=(--max-cost "$left")
fi                                   # the subscription: the sink checks its cap before each episode

docker ps -q --filter name=maps-feeder-run | xargs -r docker stop -t 5 >/dev/null 2>&1 || true
timeout 5400 scripts/stack --profile feeder run --rm --no-deps \
  -e FEEDER_LLM_PROVIDER="$LLM_PROVIDER" -e FEEDER_LLM_MODEL="$LLM_MODEL" -e FEEDER_LLM_BASE_URL="$LLM_BASE_URL" \
  maps-feeder --ingest ${cost_args[@]+"${cost_args[@]}"} >/tmp/maps-graph-pass.out 2>&1 </dev/null
rc=$?
docker ps -q --filter name=maps-feeder-run | xargs -r docker stop -t 5 >/dev/null 2>&1 || true
feeder_slot_release
cat /tmp/maps-graph-pass.out >> "$LOG"
done_line=$(grep -E '^(done|aborted):' /tmp/maps-graph-pass.out | tail -1)
log "pass rc=$rc: $done_line"
# what the pass put into memory (one episode per stay), for the apps' "Feed now" line (scripts/action_outcome.py)
sent=$(printf '%s' "$done_line" | sed -nE 's/^done: ([0-9]+) episode\(s\) ingested.*/\1/p; s/^aborted: .*; ([0-9]+) episode\(s\) ingested.*/\1/p')
[ -n "$sent" ] && echo "RESULT $sent trip"
cost=$(sed -nE 's/^(done|aborted): .*estimated \$([0-9.]+).*/\2/p' /tmp/maps-graph-pass.out | tail -1)
python3 -c "import json; json.dump({'date': '$today', 'usd': round($spent + ${cost:-0}, 2)}, open('$SPENT', 'w'))"
if [ "$rc" = 0 ] && printf '%s' "$done_line" | grep -q '^done:' && ! printf '%s' "$done_line" | grep -q 'more to send'; then
  python3 scripts/maps_upload.py ingested --status "$STATUS" | sed "s/^/[$(date '+%F %T')] /" >> "$LOG"
  log "caught up"
elif [ "$rc" = 0 ]; then
  log "more to send; resumes on the next run"
else
  log "maps-graph pass FAILED (rc=$rc); resumes on the next run"
fi
log "maps-graph END"
exit 0
