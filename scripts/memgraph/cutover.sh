#!/usr/bin/env bash
# SPDX-License-Identifier: AGPL-3.0-only
# One-shot cut-over of the graph from Neo4j to Memgraph (docs/MEMGRAPH.md). Run once, from the main
# checkout, AFTER the Memgraph changes are merged, detached from the terminal:
#
#   nohup scripts/memgraph/cutover.sh > /dev/null 2>&1 &      # log: DATA_DIR/memgraph/cutover-<time>.log
#
# 1. stops the graph-writer timers and waits until no writer runs;
# 2. keeps the current graph-tools/graph-ui images as :pre-memgraph and builds the new ones;
# 3. stops the staging Memgraph (mg-stage) if any and moves its data aside;
# 4. starts the compose `memgraph` service on an empty data dir;
# 5. full read-only export of Neo4j, bulk load, per-namespace verify, snapshot;
# 6. waits until the bot has not used the graph for 5 min, then a delta export/load for anything it
#    wrote (add_memory) meanwhile;
# 7. scripts/graph-backend.sh memgraph: clients recreated (never the gateway), Neo4j stopped, kept;
# 8. timers back on.
# Any failure before step 7 leaves Neo4j serving and turns the timers back on.
set -euo pipefail
cd "$(dirname "$(readlink -f "${BASH_SOURCE[0]}")")/../.." || exit 1
. config/instance_settings.sh || exit 1
PROJECT="${COMPOSE_PROJECT_NAME:-suslik}"
MG="${DATA_DIR:?}/memgraph"
TS=$(date +%Y%m%d-%H%M%S)
LOG="$MG/cutover-$TS.log"
exec >>"$LOG" 2>&1
TIMERS=(telegram-incremental.timer gmail-incremental.timer meetings-incremental.timer link-people.timer)
UNITS=(telegram-incremental.service gmail-incremental.service meetings-incremental.service link-people.service)
IMG=mybot/graphiti-memgraph:0.28.2
EXPORT="$MG/export/final-$TS"
SWITCHED=0

say() { echo "[$(date '+%F %T')] $*"; }
ACTIVE=()
for t in "${TIMERS[@]}"; do systemctl --user is-active --quiet "$t" && ACTIVE+=("$t"); done
timers_on() { [[ ${#ACTIVE[@]} -gt 0 ]] && systemctl --user start "${ACTIVE[@]}" || true; say "timers back on: ${ACTIVE[*]}"; }
on_exit() {
  rc=$?
  if [[ $SWITCHED == 0 ]]; then
    say "ABORTED before the switch (rc=$rc): Neo4j keeps serving"
    docker-compose stop memgraph >/dev/null 2>&1 || true
    timers_on
  fi
}
trap on_exit EXIT
count_neo4j() {   # entities episodes facts mentions, from the live Neo4j (read-only)
  docker exec "$PROJECT-neo4j-1" sh -c 'cypher-shell -u neo4j -p "${NEO4J_AUTH#*/}" --access-mode=read --format plain "$0"' \
    "MATCH (n:Entity) WITH count(n) AS a MATCH (e:Episodic) WITH a, count(e) AS b MATCH ()-[r:RELATES_TO]->() WITH a, b, count(r) AS c MATCH ()-[m:MENTIONS]->() RETURN a, b, c, count(m)" | tail -1 | tr -d ' "'
}
count_memgraph() {
  docker exec "$PROJECT-memgraph-1" sh -c 'printf "%s;\n" "$0" | mgconsole --username "$MEMGRAPH_USER" --password "$MEMGRAPH_PASSWORD" --output-format=csv' \
    "MATCH (n:Entity) WITH count(n) AS a MATCH (e:Episodic) WITH a, count(e) AS b MATCH ()-[r:RELATES_TO]->() WITH a, b, count(r) AS c MATCH ()-[m:MENTIONS]->() RETURN a, b, c, count(m)" | tail -1 | tr -d ' "'
}

say "cut-over start; log $LOG"
say "1. stopping graph-writer timers"
systemctl --user stop "${TIMERS[@]}"
for i in $(seq 1 90); do
  busy=""
  for u in "${UNITS[@]}"; do systemctl --user is-active --quiet "$u" && busy="$busy $u"; done
  docker ps --format '{{.Names}}' | grep -qE "^${PROJECT}-.*(feeder|-run-)" && busy="$busy containers"
  [[ -z $busy ]] && break
  say "writers still running:$busy"; sleep 30
done
[[ -z $busy ]] || { say "writers did not finish"; exit 1; }

say "2. images"
for i in graph-tools graph-ui; do docker tag "mybot/$i:latest" "mybot/$i:pre-memgraph"; done
docker-compose build graphiti-mcp graph-tools graph-ui

say "3. staging Memgraph out of the way"
if docker inspect mg-stage >/dev/null 2>&1; then docker stop -t 300 mg-stage; docker rm mg-stage; fi
if [[ -d $MG/data && -n $(ls -A "$MG/data") ]]; then mv "$MG/data" "$MG/staging-data-$TS"; fi
mkdir -p "$MG/data" "$MG/log" "$MG/export"

say "4. starting the memgraph service (empty)"
docker-compose up -d --no-deps memgraph
for i in $(seq 1 60); do
  [[ $(docker inspect -f '{{.State.Health.Status}}' "$PROJECT-memgraph-1") == healthy ]] && break; sleep 5
done
[[ $(docker inspect -f '{{.State.Health.Status}}' "$PROJECT-memgraph-1") == healthy ]] || { say "memgraph not healthy"; exit 1; }

say "5. export (read-only) and load"
before=$(count_neo4j); say "Neo4j now: $before"
mkdir -p "$EXPORT"
docker run --rm --network "${PROJECT}_default" --env-file .env --user "$(id -u):$(id -g)" \
  -v "$PWD/scripts/memgraph:/scripts:ro" -v "$EXPORT:/export" --entrypoint python mybot/graph-tools:pre-memgraph \
  -I /scripts/export_neo4j.py /export
since=$(python3 -c "import json,sys; print(json.load(open(sys.argv[1]))['started_at'])" "$EXPORT/meta.json")
docker run --rm --network "${PROJECT}_default" --env-file .env --memory 6g --user "$(id -u):$(id -g)" \
  -v "$PWD/scripts/memgraph:/scripts:ro" -v "$EXPORT:/export" --entrypoint /app/mcp/.venv/bin/python "$IMG" \
  -I /scripts/load_memgraph.py /export --uri bolt://memgraph:7687 --workers 6 --vectors first --snapshot
# load_memgraph.py exits non-zero unless every namespace's counts match the export (set -e aborts)

say "6a. waiting for an idle moment: no graph tool call for 5 min (up to 2 h)"
for i in $(seq 1 120); do
  calls=0
  for c in graphiti-mcp graph-tools; do
    calls=$((calls + $(docker logs --since 5m "$PROJECT-$c-1" 2>&1 | grep -c CallToolRequest || true)))
  done
  [[ $calls == 0 ]] && break
  say "graph tools busy ($calls calls in 5 min); waiting"; sleep 60
done

say "6. delta since $since"
after=$(count_neo4j); say "Neo4j now: $after"
if [[ $after != "$before" ]]; then
  mkdir -p "$EXPORT-delta"
  docker run --rm --network "${PROJECT}_default" --env-file .env --user "$(id -u):$(id -g)" \
    -v "$PWD/scripts/memgraph:/scripts:ro" -v "$EXPORT-delta:/export" --entrypoint python mybot/graph-tools:pre-memgraph \
    -I /scripts/export_neo4j.py /export --since "$since"
  docker run --rm --network "${PROJECT}_default" --env-file .env --user "$(id -u):$(id -g)" \
    -v "$PWD/scripts/memgraph:/scripts:ro" -v "$EXPORT-delta:/export:ro" --entrypoint /app/mcp/.venv/bin/python "$IMG" \
    -I /scripts/load_memgraph.py /export --uri bolt://memgraph:7687 --delta
fi
neo=$(count_neo4j); mg=$(count_memgraph)
say "counts Neo4j=$neo Memgraph=$mg"
[[ $neo == "$mg" ]] || { say "COUNTS DIFFER: not switching"; exit 1; }

say "7. switch"
FORCE=1 scripts/graph-backend.sh memgraph
SWITCHED=1
timers_on
say "cut-over done"
