#!/usr/bin/env bash
# SPDX-License-Identifier: AGPL-3.0-only
# Point the knowledge graph's clients at Memgraph or back at Neo4j, in one command (docs/MEMGRAPH.md).
#
#   scripts/graph-backend.sh status
#   scripts/graph-backend.sh memgraph     # the normal state since 2026-11
#   scripts/graph-backend.sh neo4j        # ROLLBACK: start Neo4j (data as of the switch) and use it
#
# What it does: writes GRAPH_BACKEND and GRAPH_BOLT_URI in config/instance.env (backup
# config/instance.env.bak-<time>), makes sure
# the chosen database is up and healthy, then recreates ONLY the graph clients (graphiti-mcp,
# graph-tools, graph-ui). The OpenClaw gateway is never restarted: it reaches the graph through those
# MCP servers. Feeders and host scripts read the setting on their next run. The other database is stopped (its data stays):
# Neo4j's volume <project>_neo4j_data and Memgraph's DATA_DIR/memgraph/data are never deleted here.
#
# Refuses while a graph writer (feeder, link-people) runs, unless FORCE=1.
set -euo pipefail
cd "$(dirname "$(readlink -f "${BASH_SOURCE[0]}")")/.." || exit 1
. config/instance_settings.sh || exit 1
PROJECT="${COMPOSE_PROJECT_NAME:-suslik}"
CLIENTS=(graphiti-mcp graph-tools graph-ui)
WRITERS=(telegram-incremental.service gmail-incremental.service meetings-incremental.service link-people.service)

ENVF=config/instance.env
current() { grep -E '^GRAPH_BACKEND=' "$ENVF" 2>/dev/null | tail -1 | cut -d= -f2- || true; }

wait_healthy() {   # container, seconds
  local end=$((SECONDS + $2)) s
  while (( SECONDS < end )); do
    s=$(docker inspect -f '{{.State.Status}}/{{if .State.Health}}{{.State.Health.Status}}{{end}}' "$1" 2>/dev/null || echo missing/)
    [[ $s == running/healthy || $s == running/ ]] && return 0
    sleep 5
  done
  echo "ERROR: $1 not healthy after $2 s ($s)" >&2
  return 1
}

set_env() {   # key value: replace or append in instance.env, and export it (the environment wins
  # over the file in compose interpolation, and instance_settings.sh exported the old value)
  if grep -qE "^$1=" "$ENVF"; then
    sed -i "s|^$1=.*|$1=$2|" "$ENVF"
  else
    printf '%s=%s\n' "$1" "$2" >> "$ENVF"
  fi
  export "$1=$2"
}

case "${1:-status}" in
  status)
    echo "GRAPH_BACKEND=$(current) ($(grep -E '^GRAPH_BOLT_URI=' "$ENVF" | cut -d= -f2-))"
    docker ps -a --filter "name=^${PROJECT}-(neo4j|memgraph)-1$" --format '{{.Names}}\t{{.Status}}'
    for c in "${CLIENTS[@]}"; do
      printf '%s\t%s\n' "$c" "$(docker inspect -f '{{range .Config.Env}}{{println .}}{{end}}' "${PROJECT}-${c}-1" 2>/dev/null | grep -E '^GRAPH_BACKEND=' || echo '?')"
    done
    exit 0 ;;
  memgraph) want=memgraph; uri=bolt://memgraph:7687; db=memgraph; other=neo4j; wait_s=1200 ;;
  neo4j)    want=neo4j;    uri=bolt://neo4j:7687;    db=neo4j;    other=memgraph; wait_s=300 ;;
  *) echo "usage: $0 status|memgraph|neo4j" >&2; exit 2 ;;
esac

if [[ ${FORCE:-0} != 1 ]]; then
  for u in "${WRITERS[@]}"; do
    if systemctl --user is-active --quiet "$u"; then echo "REFUSING: $u is running (FORCE=1 overrides)" >&2; exit 1; fi
  done
  if docker ps --format '{{.Names}}' | grep -qE "^${PROJECT}-.*(feeder|-run-)"; then
    echo "REFUSING: a feeder/run container is running (FORCE=1 overrides)" >&2; exit 1
  fi
fi

cp -p "$ENVF" "$ENVF.bak-$(date +%Y%m%d-%H%M%S)"
echo "[$(date '+%F %T')] switching the graph to $want (was: $(current))"
# A database that already runs healthy is left alone: `up` would recreate it whenever its compose
# definition changed, and Memgraph then needs ~8.5 min to recover under clients that use it.
if [[ $(docker inspect -f '{{.State.Health.Status}}' "${PROJECT}-${db}-1" 2>/dev/null) != healthy ]]; then
  docker-compose --profile neo4j up -d --no-deps "$db"
fi
wait_healthy "${PROJECT}-${db}-1" "$wait_s"
set_env GRAPH_BACKEND "$want"
set_env GRAPH_BOLT_URI "$uri"
docker-compose up -d --no-deps "${CLIENTS[@]}"
for c in "${CLIENTS[@]}"; do wait_healthy "${PROJECT}-${c}-1" 300; done
# compose's default 10 s stop SIGKILLed Neo4j in the first rollback drill (exit 137) and cut Memgraph's
# exit snapshot short (a partial 2.8 GB file left behind; WAL covered the data): give both time
docker-compose --profile neo4j stop -t 300 "$other" || true
echo "[$(date '+%F %T')] graph is on $want; probing the MCP servers"
probe() {   # container tool: a real graph-backed MCP call; a database that just started is cold
  # (the rollback drill's first recall on a fresh Neo4j took over 60 s), so retry before failing
  local i
  for i in 1 2 3 4 5; do
    docker exec -i "$1" python3 - "$2" < scripts/mcp-probe.py && return 0
    echo "probe $2 on $1 failed (attempt $i); retrying in 30 s"; sleep 30
  done
  return 1
}
probe "${PROJECT}-graph-tools-1" recall
probe "${PROJECT}-graphiti-mcp-1" get_status
"$0" status
