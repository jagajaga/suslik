#!/usr/bin/env bash
# SPDX-License-Identifier: AGPL-3.0-only
# Every 30 minutes: the episodes of each connector whose memory the owner turned on (the connectors' out/episodes,
# written by their sandboxes) -> Graphiti, via the connectors-feeder service (graphiti-feeder/connectors_feeder.py).
# Nothing is fed until the owner switches a connector's memory on (Memory ▸ the source); fetching costs nothing.
#
# One run at a time (flock), and each connector's pass through the generic feed wrapper scripts/extension-feed.sh:
# the Claude subscription's pause respected (feeder_cap_paused), the pass's episodes taken from the owner's
# memory-import cap first (import_reserve, scripts/memory_import.py) and what it sent booked after (import_settle), so
# connector episodes count toward the same dollar or subscription-share cap as Telegram, WhatsApp and Gmail and pause
# with it. The wrapper says when to stop the loop (exit 75). Log: connectors-incremental.log.
set -u
export PATH=/usr/local/bin:/usr/bin:/bin:$PATH
cd "$(dirname "$(readlink -f "${BASH_SOURCE[0]}")")" || exit 1
. config/instance_settings.sh || exit 1
LOG=connectors-incremental.log
log() { echo "[$(date '+%F %T')] $*" >> "$LOG"; }

exec 9>./.connectors-incremental.lock
flock -n 9 || { log "connectors-incremental: another run is still going; skipping"; exit 0; }
. scripts/feeder-guard.sh || exit 1
feed_result_start item                   # RESULT <n> item: what every connector's pass of this run sent

# registry.json from the switches as they are now: it is otherwise rewritten every 5 minutes, and a memory switch
# turned on just before a "Feed now" was missed by this run
if [ -f scripts/connectors_run.py ]; then
  python3 scripts/connectors_run.py registry 2>>"$LOG" || log "connectors-incremental: registry.json not refreshed"
fi
# "<id> <source>" of every connector with memory on (the registry the connector service writes)
list=$(python3 scripts/memory_import.py connectors 2>>"$LOG") || list=""
[ -n "$list" ] || exit 0                 # none is on: nothing to do, and nothing to log every 30 minutes
log "connectors-incremental START"

failed=0
while read -r id _; do
  [ -n "$id" ] || continue
  FEED_LOCK_FD=9 bash scripts/extension-feed.sh "$id" </dev/null     # shares this run's lock
  rc=$?
  [ "$rc" != 75 ] || break
  [ "$rc" = 0 ] || failed=1
done <<< "$list"
log "connectors-incremental END"
exit $failed
