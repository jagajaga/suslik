#!/usr/bin/env bash
# SPDX-License-Identifier: AGPL-3.0-only
# The memory import's status for the apps (GET /api/v1/memory-import; scripts/memory_import.py).
#
# Every run writes data/memory-import/status.json, so the apps always read numbers the host has already counted
# (the gateway serves the file as it is; nothing is counted on a request). A source that is on (MODULES) is
# counted first when it has no count yet, when its feeder has sent since its last count, when its count lacks
# what is in the graph already (counted before the dry runs reported it), or when the count is older than
# MEMORY_IMPORT_RECOUNT_H (default 24): its feeder's --dry-run lists what is still to send and what its
# watermarks say is in the graph already ("already: N"), sending nothing and spending nothing (seconds). A source
# whose feeder is running now is left for the next run; its last count stays, moved on by each pass's settle.
# The connectors' own episodes (out/episodes of each one whose memory is on) are counted the same way, one dry run each.
# Log: data/memory-import/count.log.
set -u
export PATH=/usr/local/bin:/usr/bin:/bin:$PATH
cd "$(dirname "$(readlink -f "${BASH_SOURCE[0]}")")/.." || exit 1
. config/instance_settings.sh || exit 1
D=data/memory-import
mkdir -p "$D"
LOG=$D/count.log
log() { echo "[$(date '+%F %T')] $*" >> "$LOG"; }

exec 9>"$D/.count.lock"
flock -n 9 || exit 0

stale() {   # stale SOURCE: 0 when it has no count, a count before its feeder's last send, one without what is in
            # the graph already, or one older than the recount age
  python3 - "$1" "${MEMORY_IMPORT_RECOUNT_H:-24}" <<'EOF'
import json, sys, time
try:
    e = json.load(open("data/memory-import/progress.json")).get(sys.argv[1]) or {}
except (OSError, ValueError):
    e = {}
c = e.get("counted")
sys.exit(0 if not c or not e.get("in_graph") or (e.get("sent") or 0) > c
         or time.time() - c > float(sys.argv[2]) * 3600 else 1)
EOF
}

busy() {    # busy LOCKFILE: 0 while the source's feeder holds it
  [ -e "$1" ] && ! flock -n "$1" true
}

already() { # already OUTFILE: what the dry run says is in the graph already (empty: it did not say)
  sed -nE 's/^already: ([0-9]+) episode\(s\) in the graph.*/\1/p' "$1" | tail -1
}

count() {   # count SOURCE OUTFILE: the dry run's total (and what is in the graph already), recorded
  local n g
  n=$(sed -nE 's/^done: ([0-9]+) episode\(s\) \(dry-run\).*/\1/p' "$2" | tail -1)
  g=$(already "$2")
  if [ -n "$n" ]; then
    python3 scripts/memory_import.py backlog --source "$1" --episodes "$n" ${g:+--in-graph "$g"} >/dev/null \
      && log "$1: $n episode(s) to send, ${g:-?} in the graph"
  else
    log "$1: the dry run gave no count (rc or output below)"; tail -5 "$2" >> "$LOG"
  fi
}

# The start date the owner set in the apps (Memory ▸ Telegram / WhatsApp ▸ Remember from): only those days count.
since() { local d; d=$(python3 scripts/sources.py since "$1" 2>/dev/null); [ -z "$d" ] || printf -- '--since %s' "$d"; }

modules=",${MODULES:-},"
out=$(mktemp)
trap 'rm -f "$out"' EXIT

if [ "${modules#*,telegram,}" != "$modules" ] && stale telegram && ! busy .incremental.lock; then
  # shellcheck disable=SC2046  # $(since …) is two words or none
  timeout 3600 docker-compose --profile feeder run --rm --no-deps -e FEEDER_GROUNDED=1 \
    -e FEEDER_ROSTER=/feeder/roster.json graphiti-feeder --all --dry-run $(since telegram) >"$out" 2>&1 </dev/null
  count telegram "$out"
fi

if [ "${modules#*,gmail,}" != "$modules" ] && stale gmail && ! busy .gmail-incremental.lock; then
  # the feeding runs in shards, each with its own state: count each against its own
  N="${GMAIL_FEED_SHARDS:-8}" total=0 sent=0 ok=1
  for i in $(seq 0 $((N-1))); do
    timeout 1800 docker-compose --profile feeder run --rm --no-deps \
      -e GMAIL_STATE_FILE=/state/gmail-feeder-state-shard-${i}.json \
      gmail-feeder --all-accounts --shard "${i}/${N}" --dry-run >"$out" 2>&1 </dev/null
    n=$(sed -nE 's/^done: ([0-9]+) episode\(s\) \(dry-run\).*/\1/p' "$out" | tail -1)
    [ -n "$n" ] || { ok=0; log "gmail shard $i: no count"; tail -5 "$out" >> "$LOG"; break; }
    g=$(already "$out")
    total=$((total + n))
    if [ -n "$g" ] && [ -n "$sent" ]; then sent=$((sent + g)); else sent=""; fi
  done
  [ "$ok" = 1 ] && python3 scripts/memory_import.py backlog --source gmail --episodes "$total" ${sent:+--in-graph "$sent"} \
    >/dev/null && log "gmail: $total episode(s) to send, ${sent:-?} in the graph"
fi

# On the scheduler's stack there is no whatsapp-feeder (whatsapp-graph runs on the host and counts at its end).
if [ "${modules#*,whatsapp,}" != "$modules" ] && stale whatsapp && ! busy .whatsapp-graph.lock \
   && docker-compose config --services 2>/dev/null | grep -qx whatsapp-feeder; then
  # shellcheck disable=SC2046
  timeout 1800 docker-compose --profile feeder run --rm --no-deps whatsapp-feeder --all --dry-run $(since whatsapp) \
    >"$out" 2>&1 </dev/null
  count whatsapp "$out"
fi

# The connectors whose memory is on (scripts/memory_import.py connectors): one dry run each, over its own out/episodes.
if [ "${modules#*,suslik,}" != "$modules" ] && ! busy .connectors-incremental.lock; then
  while read -r id source; do
    [ -n "$id" ] || continue
    stale "$source" || continue
    timeout 600 docker-compose --profile feeder run --rm --no-deps connectors-feeder --connector "$id" --dry-run \
      >"$out" 2>&1 </dev/null
    count "$source" "$out"
  done < <(python3 scripts/memory_import.py connectors 2>>"$LOG")
fi

python3 scripts/memory_import.py status --write >/dev/null 2>>"$LOG"
exit 0
