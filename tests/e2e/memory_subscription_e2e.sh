#!/usr/bin/env bash
# SPDX-License-Identifier: AGPL-3.0-only
# Memory on a Claude subscription with no API key, end to end on a throwaway stack.
#
# What a newcomer on a Claude Pro or Max subscription must see: what he tells the assistant in chat ends up in the
# graph and can be found again, with no OpenAI or Anthropic key anywhere, and the memory jobs' share of his week is
# kept. This starts the real services (memgraph, the embedder, graphiti-mcp from this tree's compose file and
# image) in their own compose project, with the model stub (tests/e2e/mock_services.py) as api.anthropic.com and a
# fake subscription token in OpenClaw's state, and checks:
#   1. the installer's settings for a subscription-only install: graph on, the graph server on the subscription;
#   2. a chat message saved with add_memory is found by search_memory_facts;
#   3. every model call went out as a subscription call (Bearer token, oauth beta, Claude Code identity), none
#      with an API key, and was charged to the shared cap (calls, episodes);
#   4. while the memory jobs' share of the week is used up, a save waits on disk and is not in the graph; once the
#      owner raises his cap it goes in;
#   5. a save that waits survives a restart of the graph server and goes in after it.
# No real model is ever called. Everything is removed at the end (E2E_KEEP=1 keeps it).
#
#   tests/e2e/memory_subscription_e2e.sh
#   E2E_EMBEDDER_IMAGE=mybot/embedder:latest ...   use an embedder image already on this machine instead of building
#   E2E_NET=10.237.41 ...                          the stack's address range (STACK_NET), if the default is taken
set -euo pipefail

ROOT="$(cd "$(dirname "$(readlink -f "${BASH_SOURCE[0]}")")/../.." && pwd)"
PROJECT="${E2E_PROJECT:-submem-e2e-$$}"
WORK="$(mktemp -d "${TMPDIR:-/tmp}/submem-e2e.XXXXXX")"
TREE="$WORK/tree"
NET="${E2E_NET:-10.237.41}"
PASS=0; FAIL=0

say()  { printf '%s\n' "$*"; }
ok()   { PASS=$((PASS+1)); say "  PASS  $*"; }
bad()  { FAIL=$((FAIL+1)); say "  FAIL  $*"; }
check(){ local what="$1"; shift; if "$@" >/dev/null 2>&1; then ok "$what"; else bad "$what"; fi; }
dc()   { docker compose --progress quiet -p "$PROJECT" --project-directory "$TREE" --env-file "$WORK/env" \
           -f "$TREE/stack/compose.yml" -f "$WORK/override.yml" --profile embedder "$@"; }
mcp()  { dc exec -T graphiti-mcp python3 /e2e/mcp_memory_client.py "$@"; }
stub() { dc exec -T graphiti-mcp python3 -c "import json,sys,urllib.request as u; d=sys.argv[2].encode() if len(sys.argv)>2 else None; r=u.Request('http://anthropic-stub:8099'+sys.argv[1], d, {'Content-Type':'application/json'}); print(u.urlopen(r, timeout=30).read().decode())" "$@"; }
in_mcp(){ dc exec -T graphiti-mcp sh -c "$1"; }
# the cap's files belong to the container's root: change them from inside, as the feeders and the app would
cap_set(){ dc exec -T graphiti-mcp python3 -c "import json,sys; p='/subcap/state.json'; s=json.load(open(p)); s.update(json.loads(sys.argv[1])); json.dump(s,open(p,'w'))" "$1"; }
owner_cap(){ if [ -n "$1" ]; then in_mcp "echo '{\"cap\": \"$1\"}' > /subcap/owner-cap.json"; else in_mcp 'rm -f /subcap/owner-cap.json'; fi; }

cleanup() {
  if [ "${E2E_KEEP:-0}" = 1 ]; then say "kept: $WORK (docker compose -p $PROJECT down -v)"; return; fi
  dc down -v --remove-orphans >/dev/null 2>&1 || true
  # the cap's state and the graph's files were written by the containers' users
  docker run --rm --entrypoint rm -v "$WORK:/w" "$PROJECT/graphiti-memgraph:e2e" -rf /w/tree/data /w/oc /w/data \
    >/dev/null 2>&1 || true
  docker image rm "$PROJECT/graphiti-memgraph:e2e" "$PROJECT/embedder:e2e" >/dev/null 2>&1 || true
  rm -rf "$WORK"
}
trap cleanup EXIT
trap 'exit 130' INT TERM

say "== 1. the tree at HEAD and a subscription-only install's settings =="
mkdir -p "$TREE"
git -C "$ROOT" archive HEAD | tar -x -C "$TREE"
python3 - "$TREE" > "$WORK/graph.env" <<'PY'
import sys
sys.path.insert(0, sys.argv[1] + "/scripts")
import installer as ins
# what ./install --answers writes for AI_PROVIDER=claude-subscription with no key at all (a first run)
settings = ins.graph_defaults("claude-subscription", set(), {})
settings["GRAPH_STATE"] = ins.graph_state(set(), settings, 8000)
assert ins.ai_plan("claude-subscription", set(), settings)["notes"] == [], "a key is asked for"
for k, v in sorted(settings.items()):
    print(f"{k}={v}")
PY
check "the installer turns the graph on with no key" grep -qx GRAPH_STATE=on "$WORK/graph.env"
check "the graph server extracts on the subscription" grep -qx GRAPH_MCP_LLM_PROVIDER=claude-subscription "$WORK/graph.env"
check "the import extracts on the subscription" grep -qx GRAPH_LLM_PROVIDER=claude-subscription "$WORK/graph.env"

mkdir -p "$WORK/data" "$WORK/oc/state" "$TREE/data/graph-subcap"
python3 - "$WORK/oc/state/openclaw.sqlite" <<'PY'
import json, sqlite3, sys, time
con = sqlite3.connect(sys.argv[1])
con.execute("CREATE TABLE config_machine_state (state_key TEXT PRIMARY KEY, value_json TEXT)")
store = {"profiles": {"anthropic:manual": {"token": "sk-ant-oat01-e2e-not-a-real-token",
                                           "expires": int((time.time() + 86400) * 1000)}}}
con.execute("INSERT INTO config_machine_state VALUES (?, ?)", ("authProfiles.store", json.dumps(store)))
con.commit()
PY
{
  cat "$WORK/graph.env"
  echo "NEO4J_PASSWORD=e2e-$(od -An -N8 -tx1 /dev/urandom | tr -d ' \n')"
  echo "DATA_DIR=$WORK/data"
  # what the rest of the stack file needs to be read; none of those services is started
  echo "VAULT_HOST_DIR=$WORK/vault"; echo "PROJECT_ROOT=$TREE"; echo "DOCKER_GID=0"
  echo "COMPOSE_PROJECT_NAME=$PROJECT"; echo "OWNER_NAME=E2E Owner"
  echo "OPENCLAW_CONFIG_DIR=$WORK/oc"
  echo "STACK_NET=$NET"
  echo "PUID=$(id -u)"; echo "PGID=$(id -g)"
  echo "IMAGE_PREFIX=$PROJECT"; echo "IMAGE_TAG=e2e"
  echo "ANTHROPIC_BASE_URL=http://anthropic-stub:8099"
  echo "SUBSCRIPTION_FEEDER_SHARE_7D=0.20"
} > "$WORK/env"
mkdir -p "$WORK/data/memgraph/data" "$WORK/data/memgraph/log"
# Small and capped: this runs on shared build machines (run the script itself under nice).
cat > "$WORK/override.yml" <<YML
services:
  memgraph:
    command: ["--memory-limit=512", "--telemetry-enabled=false", "--log-level=WARNING", "--also-log-to-stderr=true",
              "--storage-properties-on-edges=true", "--storage-wal-enabled=false", "--storage-snapshot-on-exit=false"]
    mem_limit: 1g
    memswap_limit: 1g
    cpus: 2
    healthcheck:
      start_period: 60s
  embedder:
    mem_limit: 3g
    cpus: 2
  graphiti-mcp:
    mem_limit: 1g
    cpus: 2
    environment:
      GRAPH_MCP_PENDING_POLL_S: "5"
    volumes:
      - ./tests/e2e:/e2e:ro
  anthropic-stub:
    image: \${IMAGE_PREFIX}/graphiti-memgraph:e2e
    entrypoint: ["python3", "/e2e/mock_services.py", "--port", "8099"]
    healthcheck:
      disable: true
    volumes:
      - ./tests/e2e:/e2e:ro
    mem_limit: 256m
    cpus: 1
    networks:
      # the graph's own network: egress keeps its members apart (enable_icc false), as it should
      graph:
        aliases: [anthropic-stub]
YML

say "== 2. images =="
dc build graphiti-mcp >/dev/null
if [ -n "${E2E_EMBEDDER_IMAGE:-}" ]; then
  docker tag "$E2E_EMBEDDER_IMAGE" "$PROJECT/embedder:e2e"
else
  dc build embedder >/dev/null
fi
ok "graphiti-memgraph built from this tree (its build-time tests passed)"

say "== 3. the graph, the embedder and the graph server =="
dc up -d --wait --wait-timeout 600 memgraph embedder anthropic-stub graphiti-mcp >/dev/null
ok "memgraph, embedder and graphiti-mcp healthy"
check "the graph server has no OpenAI or Anthropic key" in_mcp '[ -z "${OPENAI_API_KEY:-}" ] && [ -z "${ANTHROPIC_API_KEY:-}" ]'
check "the graph server says it extracts on the subscription" sh -c "docker compose -p '$PROJECT' logs graphiti-mcp 2>&1 | grep -q 'graph extraction on the Claude subscription'"

say "== 4. a chat message, saved and found again =="
stub /_ratelimit '{"util": 0.30, "status": "allowed"}' >/dev/null
mcp add "Alex Example told me he moved to Porto with Maria last May." >/dev/null
check "the saved message is found in memory" mcp wait "Where does Alex live?" Porto 180
calls="$(stub /_calls)"
check "the model was asked (graphiti's extraction steps)" python3 -c "import json,sys; c=[x for x in json.loads(sys.argv[1]) if x['kind']=='llm']; sys.exit(0 if any(x['params']['tool']=='ExtractedEntities' for x in c) else 1)" "$calls"
check "every model call was a subscription call: Bearer token, oauth beta, Claude Code identity, never a key" \
  python3 -c "import json,sys; c=[x['params'] for x in json.loads(sys.argv[1]) if x['kind']=='llm']; sys.exit(0 if c and all(p['auth']=='bearer' and 'oauth-2025-04-20' in p['beta'] and 'Claude Code' in p['system'] for p in c) else 1)" "$calls"
check "the calls were charged to the memory jobs' shared cap" \
  python3 -c "import json,sys; s=json.load(open(sys.argv[1])); sys.exit(0 if s.get('calls',0)>0 and s.get('episodes',0)>=1 else 1)" "$TREE/data/graph-subcap/state.json"
check "nothing is left waiting on disk" in_mcp '[ -z "$(ls /pending/*.json 2>/dev/null)" ]'

say "== 5. the share of the week used up: a save waits, then goes in when the owner raises his cap =="
cap_set '{"share": 0.25, "total": 0.55}'
stub /_ratelimit '{"util": 0.55}' >/dev/null
mcp add "Bruno said he is flying to Valencia on Friday." >/dev/null
sleep 20
check "while the cap holds the save is kept on disk" in_mcp 'ls /pending/*.json'
if mcp wait "Bruno flight" Valencia 1 >/dev/null 2>&1; then bad "and is not in the graph yet"; else ok "and is not in the graph yet"; fi
check "the graph server said why it waits" sh -c "docker compose -p '$PROJECT' logs graphiti-mcp 2>&1 | grep -q 'waits: the feeders used 0.25'"
owner_cap 50%
check "once the owner raises his cap the save goes in" mcp wait "Bruno flight" Valencia 180

say "== 6. a save that waits survives a restart =="
owner_cap 20%
mcp add "Clara is moving to Madrid in March." >/dev/null
sleep 12
check "it waits on disk" in_mcp 'ls /pending/*.json'
dc restart graphiti-mcp >/dev/null
dc up -d --wait --wait-timeout 300 graphiti-mcp >/dev/null
check "it is still on disk after the restart" in_mcp 'ls /pending/*.json'
owner_cap ""
cap_set '{"share": 0.05}'
check "after the restart it goes in" mcp wait "Clara move" Madrid 180
check "nothing is left waiting on disk" in_mcp '[ -z "$(ls /pending/*.json 2>/dev/null)" ]'

say ""
say "memory on a subscription: $PASS passed, $FAIL failed"
[ "$FAIL" = 0 ]
