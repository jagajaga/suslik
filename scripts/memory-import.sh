#!/usr/bin/env bash
# SPDX-License-Identifier: AGPL-3.0-only
# The memory import's status for the apps (GET /api/v1/memory-import; scripts/memory_import.py).
#
# Every run writes data/memory-import/status.json. A source that is on (MODULES) and has no count yet, or whose
# count is older than MEMORY_IMPORT_RECOUNT_H (default 24), is counted first: its feeder's --dry-run lists what
# is still to send, sending nothing and spending nothing. A source whose feeder is running now is left for later.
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

stale() {   # stale SOURCE: 0 when it has no count, or one older than the recount age
  python3 - "$1" "${MEMORY_IMPORT_RECOUNT_H:-24}" <<'EOF'
import json, sys, time
try:
    e = json.load(open("data/memory-import/progress.json")).get(sys.argv[1]) or {}
except (OSError, ValueError):
    e = {}
sys.exit(0 if not e.get("counted") or time.time() - e["counted"] > float(sys.argv[2]) * 3600 else 1)
EOF
}

busy() {    # busy LOCKFILE: 0 while the source's feeder holds it
  [ -e "$1" ] && ! flock -n "$1" true
}

count() {   # count SOURCE OUTFILE: the dry run's total, recorded
  local n
  n=$(sed -nE 's/^done: ([0-9]+) episode\(s\) \(dry-run\).*/\1/p' "$2" | tail -1)
  if [ -n "$n" ]; then
    python3 scripts/memory_import.py backlog --source "$1" --episodes "$n" >/dev/null && log "$1: $n episode(s) to send"
  else
    log "$1: the dry run gave no count (rc or output below)"; tail -5 "$2" >> "$LOG"
  fi
}

modules=",${MODULES:-},"
out=$(mktemp)
trap 'rm -f "$out"' EXIT

if [ "${modules#*,telegram,}" != "$modules" ] && stale telegram && ! busy .incremental.lock; then
  timeout 3600 docker-compose --profile feeder run --rm --no-deps -e FEEDER_GROUNDED=1 \
    -e FEEDER_ROSTER=/feeder/roster.json graphiti-feeder --all --dry-run >"$out" 2>&1 </dev/null
  count telegram "$out"
fi

if [ "${modules#*,gmail,}" != "$modules" ] && stale gmail && ! busy .gmail-incremental.lock; then
  # the feeding runs in shards, each with its own state: count each against its own
  N="${GMAIL_FEED_SHARDS:-8}" total=0 ok=1
  for i in $(seq 0 $((N-1))); do
    timeout 1800 docker-compose --profile feeder run --rm --no-deps \
      -e GMAIL_STATE_FILE=/state/gmail-feeder-state-shard-${i}.json \
      gmail-feeder --all-accounts --shard "${i}/${N}" --dry-run >"$out" 2>&1 </dev/null
    n=$(sed -nE 's/^done: ([0-9]+) episode\(s\) \(dry-run\).*/\1/p' "$out" | tail -1)
    [ -n "$n" ] || { ok=0; log "gmail shard $i: no count"; tail -5 "$out" >> "$LOG"; break; }
    total=$((total + n))
  done
  [ "$ok" = 1 ] && python3 scripts/memory_import.py backlog --source gmail --episodes "$total" >/dev/null \
    && log "gmail: $total episode(s) to send"
fi

if [ "${modules#*,whatsapp,}" != "$modules" ] && stale whatsapp && ! busy .whatsapp-graph.lock; then
  timeout 1800 docker-compose --profile feeder run --rm --no-deps whatsapp-feeder --all --dry-run \
    >"$out" 2>&1 </dev/null
  count whatsapp "$out"
fi

python3 scripts/memory_import.py status --write >/dev/null 2>>"$LOG"
exit 0
