#!/usr/bin/env bash
# SPDX-License-Identifier: AGPL-3.0-only
# Prove the rollback works: switch the graph to Neo4j and back to Memgraph with the real commands
# (scripts/graph-backend.sh), each time only when the bot has been idle for IDLE_MIN minutes, and
# never while the nightly backup may run. Run detached:  nohup scripts/memgraph/rollback_drill.sh &
# Log: DATA_DIR/memgraph/rollback-drill-<time>.log. Cost: two ~1 min gaps in the graph tools; writes
# the bot makes to Neo4j during the drill (add_memory) are not carried back to Memgraph.
set -uo pipefail
cd "$(dirname "$(readlink -f "${BASH_SOURCE[0]}")")/../.." || exit 1
. config/instance_settings.sh || exit 1
PROJECT="${COMPOSE_PROJECT_NAME:-suslik}"
LOG="${DATA_DIR:?}/memgraph/rollback-drill-$(date +%Y%m%d-%H%M%S).log"
exec >>"$LOG" 2>&1
IDLE_MIN=${IDLE_MIN:-10}
say() { echo "[$(date '+%F %T')] $*"; }

idle() {   # no graph tool call and no chat turn in the last IDLE_MIN minutes
  local n=0 c
  for c in graphiti-mcp graph-tools; do
    n=$((n + $(docker logs --since "${IDLE_MIN}m" "$PROJECT-$c-1" 2>&1 | grep -c CallToolRequest || true)))
  done
  n=$((n + $(docker logs --since "${IDLE_MIN}m" "$PROJECT-openclaw-gateway-1" 2>&1 | grep -c "chat send" || true)))
  [[ $n == 0 ]]
}
in_window() {   # the drill takes ~15 min: start before 03:50 or from 06:00 (backup 04:30, meetings 05:18)
  local hm=$((10#$(date +%H%M)))
  [[ $hm -lt 350 || $hm -ge 600 ]]
}
wait_idle() {   # $1 = give up after this many minutes
  local i
  for ((i = 0; i < $1; i++)); do
    if idle && in_window; then return 0; fi
    sleep 60
  done
  return 1
}

say "rollback drill: waiting for ${IDLE_MIN} idle minutes"
wait_idle 480 || { say "no idle window in 8 h; drill not run"; exit 1; }
say "A. rollback to Neo4j"
scripts/graph-backend.sh neo4j || { say "ROLLBACK FAILED"; exit 1; }
say "Neo4j counts: $(docker exec "$PROJECT-neo4j-1" sh -c 'cypher-shell -u neo4j -p "${NEO4J_AUTH#*/}" --access-mode=read --format plain "$0"' 'MATCH (n) RETURN count(n)' | tail -1)"
sleep 120
say "B. back to Memgraph (it recovers from its snapshot first; the clients stay on Neo4j meanwhile)"
FORCE=0 scripts/graph-backend.sh memgraph || { say "SWITCH BACK FAILED: graph is on Neo4j"; exit 1; }
say "rollback drill done: both directions work"
