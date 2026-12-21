#!/usr/bin/env bash
# SPDX-License-Identifier: AGPL-3.0-only
# From-scratch install test: a clean machine, the repository at HEAD, nothing else.
#
# Starts a Docker-in-Docker container (its own daemon, its own images, no mounts from this
# host), puts the public tree of HEAD (scripts/publish-export.sh) into it, starts stand-ins for Telegram and the model
# (tests/e2e/mock_services.py) and runs `./install --answers` exactly as a newcomer's CI
# would. Then it checks what a newcomer needs to be true. Everything is removed at the end.
#
#   scripts/e2e-install-test.sh            core + auth, the checks listed below
#   E2E_FULL=1 scripts/e2e-install-test.sh also: media and sync modules, domain mode + TOTP,
#                                          and the own images pulled from a registry instead of built
#   E2E_KEEP=1 ...                         leave the container for inspection (remove it with
#                                          docker rm -f $E2E_NAME; docker volume rm $E2E_NAME-docker)
#   E2E_BROWSER=0 ...                      skip building Chromium into the gateway image
#   E2E_REUSE=1 ...                        reuse a kept container's image cache (not a clean proof)
#   E2E_REGISTRY_MIRROR=http://HOST:PORT   the nested daemon pulls Docker Hub images through this
#                                          pull-through mirror (CI keeps its layers between runs)
#   E2E_BUILDKIT=tcp://HOST:PORT           the installer's `docker compose build` runs on this BuildKit
#                                          daemon (CI keeps one with its build cache, scripts/ci-buildkit.sh),
#                                          so a change rebuilds only the layers it touches. The nested daemon
#                                          still starts empty and the installer still builds and loads every
#                                          image; only unchanged build steps come from the cache. Not a proof
#                                          that a first build works: the nightly full run goes without it.
#   E2E_NETWORK=NAME                       a Docker network the nested daemon joins as well (the BuildKit's)
#   E2E_ADDONS=1                           also: the suslik module and an add-on made from a chat message (the model
#                                          stub calls the add-ons skill), proven, approved and run on a fake Slack
#
# Needs on the host: docker (able to run --privileged), git. Publishes no ports.
# What a pass proves and what it does not: docs/INSTALL.md, "What the install test proves".
set -euo pipefail

ROOT="$(cd "$(dirname "$(readlink -f "${BASH_SOURCE[0]}")")/.." && pwd)"
NAME="${E2E_NAME:-mybot-e2e-dind}"
DIND_IMAGE="${E2E_DIND_IMAGE:-docker:29.9.0-dind@sha256:0b6d18a4a222e71c88be6034926b4f6cde2fc33c2218643d03ccfddc65995470}"
IN=/opt/suslik
OWNER_ID=100000001
STRANGER_ID=100000999
NET=10.213.7
REGISTRY_IMAGE="registry:3.1.2@sha256:ddf754342cfc8acc51a56d5d0ab6af06826461864460636d8bd5c546dab2a7b8"   # the stand-in registry of the pull test
MOCK="http://127.0.0.1:8099"
PASS=0; FAIL=0

say()  { printf '%s\n' "$*"; }
ok()   { PASS=$((PASS+1)); say "  PASS  $*"; }
bad()  { FAIL=$((FAIL+1)); say "  FAIL  $*"; }
check(){ local what="$1"; shift; if "$@" >/dev/null 2>&1; then ok "$what"; else bad "$what"; fi; }
inside(){ docker exec -i "$NAME" "$@"; }
sh_in(){ docker exec -i -w "$IN" "$NAME" bash -c "$1"; }

cleanup() {
  if [ "${E2E_KEEP:-0}" = 1 ]; then say "kept: $NAME (docker rm -f $NAME; docker volume rm $NAME-docker)"; return; fi
  # One `docker rm -f` can fail ("did not receive an exit event") while the nested daemon takes
  # longer than dockerd's 12 s to die; the volume is "in use" until the container is gone.
  for _ in $(seq 1 60); do
    docker rm -f -v "$NAME" >/dev/null 2>&1 || true
    docker container inspect "$NAME" >/dev/null 2>&1 || break
    sleep 2
  done
  docker volume rm "$NAME-docker" >/dev/null 2>&1 || true
}
trap cleanup EXIT
trap 'exit 130' INT TERM      # run the cleanup on a stop too

say "== 1. a clean machine =="
if [ "${E2E_REUSE:-0}" = 1 ] && docker exec "$NAME" docker info >/dev/null 2>&1; then
  # For working on this script only: keep the nested daemon's image cache, drop everything else.
  say "  REUSING $NAME: images are cached, so this run does not prove a first download"
  inside sh -c 'docker ps -aq | xargs -r docker rm -f >/dev/null; docker volume prune -af >/dev/null; docker network prune -f >/dev/null; pkill -f "[m]ock_services.py"; rm -rf /opt/suslik /srv/mybot /root/answers.env' || true
else
  docker rm -f "$NAME" >/dev/null 2>&1 || true
  docker volume rm "$NAME-docker" >/dev/null 2>&1 || true
  # --rm: should every removal below give up, dockerd still removes the container once it exits
  rm_on_exit=--rm; [ "${E2E_KEEP:-0}" = 1 ] && rm_on_exit=
  # labelled in CI (suslik.ci=<run id>): the box's janitor (scripts/ci-janitor.sh) removes a run's leftovers by it
  [ -z "${GITHUB_RUN_ID:-}" ] || docker volume create --label "suslik.ci=$GITHUB_RUN_ID" "$NAME-docker" >/dev/null
  # In CI: in the runners' slice on the CI box with 6 cores, its nested containers too (from Docker's default place
  # the installer's lock and the stack kept 22 threads runnable on the box's 20 cores, 14 Dec; scripts/dev).
  docker run -d ${rm_on_exit:+"$rm_on_exit"} ${GITHUB_RUN_ID:+--label "suslik.ci=$GITHUB_RUN_ID"} ${GITHUB_RUN_ID:+--cgroup-parent ghr-jobs.slice --cpus 6} \
    --privileged --name "$NAME" -e DOCKER_TLS_CERTDIR= \
    -v "$NAME-docker:/var/lib/docker" "$DIND_IMAGE" \
    ${E2E_REGISTRY_MIRROR:+--registry-mirror "$E2E_REGISTRY_MIRROR"} >/dev/null
  # The kept BuildKit's network (E2E_BUILDKIT): the only way to reach it.
  [ -z "${E2E_NETWORK:-}" ] || docker network connect "$E2E_NETWORK" "$NAME"
  for _ in $(seq 1 60); do inside docker info >/dev/null 2>&1 && break; sleep 2; done
  inside docker info >/dev/null
  inside apk add --no-cache bash git python3 curl >/dev/null
  check "no image, container or volume to begin with" \
    inside sh -c '[ -z "$(docker image ls -q)$(docker ps -aq)$(docker volume ls -q)" ]'
fi
if [ -n "${E2E_BUILDKIT:-}" ]; then
  # The nested daemon's CLI builds on the kept BuildKit (made the current builder for root, who runs the installer).
  inside docker buildx inspect e2e-cache >/dev/null 2>&1 || inside docker buildx create --name e2e-cache --driver remote "$E2E_BUILDKIT" >/dev/null
  inside docker buildx use e2e-cache
  inside docker buildx inspect --bootstrap e2e-cache >/dev/null
  say "  images are built on the kept BuildKit at $E2E_BUILDKIT (unchanged steps come from its cache)"
fi

say "== 2. the public tree at HEAD, and nothing else =="
# What a stranger would clone: tracked files minus config/publish-exclude.txt, as a fresh
# repository. The export scans itself for this installation's values and stops on a hit.
inside mkdir -p "$IN"
tree="$(mktemp)"
"$ROOT/scripts/publish-export.sh" --tar > "$tree" || { rm -f "$tree"; say "the public tree could not be built"; exit 1; }
inside tar -x -o -C "$IN" < "$tree"
rm -f "$tree"
# The tree's manifest, as a release tarball carries it (scripts/release-assets.sh): an update replaces the
# release's files in place and refuses one the server changed, so installing and running must change none.
sh_in 'python3 -B scripts/update_release.py manifest . > /root/release.manifest'
# No automatic maintenance: git 2.54 packs the commit's ~1000 loose objects in a detached process
# after `commit` and deletes .git/objects/??/ while the installer's `chown -R` walks them
# ("chown: /opt/suslik/.git/objects/0a: No such file or directory", installer exit 1).
inside sh -c "cd $IN && git init -q -b main && git config maintenance.auto false && git config gc.auto 0 && git add -A && git -c user.name=e2e -c user.email=e2e@example.invalid commit -q -m 'chore: add project skeleton'"
say "  source HEAD $(git -C "$ROOT" rev-parse --short HEAD), $(inside git -C "$IN" ls-files | wc -l) files"
check "no settings, secrets or state came along" \
  sh_in '[ ! -e config/instance.env ] && [ ! -e secrets.env ] && [ ! -e .env ] && [ ! -e state ] && [ ! -e openclaw/openclaw.json ]'
check "the first host's own files are not in the tree" \
  sh_in '[ ! -e HANDOFF.md ] && [ ! -d voice ] && [ ! -d .claude ] && [ ! -e docs/SYSTEM_INVENTORY.md ]'

say "== 3. stand-ins for Telegram and the model =="
docker exec -d -w "$IN" "$NAME" python3 tests/e2e/mock_services.py --port 8099
for _ in $(seq 1 20); do inside curl -fsS "$MOCK/_calls" >/dev/null 2>&1 && break; sleep 1; done
check "mock services answer" inside curl -fsS "$MOCK/_calls"

say "== 4. ./install --answers =="
inside sh -c "cat > /root/answers.env" <<EOF
OWNER_NAME="Alex Example"
OWNER_EXTRA_NICKNAMES="lex"
OWNER_TZ=Europe/London
TELEGRAM_OWNER_ID=$OWNER_ID
TELEGRAM_BOT_TOKEN=4242:E2E-FAKE-TOKEN
ANTHROPIC_API_KEY=sk-ant-e2e-fake
ANTHROPIC_BASE_URL=http://$NET.1:8099
BOT_LLM_API_KEY=e2e-fake
BOT_MODEL=stub/e2e-model
BOT_THINKING=off
BOT_LLM_BASE_URL=http://$NET.1:8099/v1
TELEGRAM_API_ROOT=http://$NET.1:8099
TELEGRAM_API_PRIVATE=on
STACK_NET=$NET
MODULES=auth
DATA_ROOT=/srv/mybot
GATEWAY_BROWSER=${E2E_BROWSER:-1}
BROWSER_ENABLED=$([ "${E2E_BROWSER:-1}" = 1 ] && echo on || echo off)
WAIT_SECONDS=900
EOF
if sh_in './install --answers /root/answers.env'; then ok "installer finished with every service healthy"; else bad "installer exit status"; fi
sh_in 'scripts/stack ps --format "table {{.Service}}\t{{.State}}\t{{.Health}}"' || true
# a service that is not up: its own last words, for the person reading the run (names and errors, no secrets)
sh_in 'for s in $(scripts/stack ps -a --format "{{.Service}} {{.State}}" | awk "\$2 != \"running\" {print \$1}"); do echo "== $s (last 40 lines)"; scripts/stack logs --no-color --tail 40 "$s" 2>&1; done' || true
# Only an Anthropic key: Claude extracts and the stack's own embedder embeds, so the graph is on.
check "the graph is on with only an Anthropic key (GRAPH_STATE=on)" sh_in 'grep -qx GRAPH_STATE=on config/instance.env'
check "no OpenAI key was needed (none in secrets.env)" sh_in '! grep -Eq "^OPENAI_API_KEY=." secrets.env'
for svc in graphiti-mcp embedder; do
  check "$svc is running and healthy" \
    sh_in "scripts/stack ps --format '{{.Service}} {{.State}} {{.Health}}' | grep -qx '$svc running healthy'"
done
check "graphiti-mcp has not restarted" \
  inside sh -c '[ "$(docker inspect --format "{{.RestartCount}}" mybot-graphiti-mcp-1)" = 0 ]'
release_files_unchanged() {
  local changed
  if changed="$(sh_in 'python3 -B scripts/update_release.py drift . --manifest /root/release.manifest' 2>&1)"; then
    ok "$1 changed none of the release's files (an update would find no drift)"
  else
    bad "$1 changed release files, which an update would refuse: ${changed//$'\n'/ }"
  fi
}
release_files_unchanged "the install"

say "== 5. what is exposed =="
published="$(inside docker ps --format '{{.Names}} {{.Ports}}' | grep -E '(0\.0\.0\.0|\[::\]|:::)' || true)"
if [ -z "$published" ]; then ok "nothing listens on a public address"; else bad "published on all interfaces: $published"; fi
check "only the auth proxy publishes ports (127.0.0.1)" \
  inside sh -c '[ "$(docker ps --format "{{.Names}} {{.Ports}}" | grep -c "127.0.0.1:")" = 1 ] && docker ps --format "{{.Names}} {{.Ports}}" | grep "127.0.0.1:" | grep -q edge'
code() { inside curl -s -o /dev/null -w '%{http_code}' "$@"; }
[ "$(code http://127.0.0.1:8080/secure/bot/admin/)" = 401 ] && ok "panel without a password: 401" || bad "panel without a password"
[ "$(code http://127.0.0.1:8080/secure/secrets/)" = 401 ] && ok "secrets form without a password: 401" || bad "secrets form without a password"
# The generated login is read inside the test machine and never printed.
with_login() { sh_in "u=\$(sed -n 's/^user: //p' state/auth/initial-password.txt); p=\$(sed -n 's/^password: //p' state/auth/initial-password.txt); curl -s -o /dev/null -w '%{http_code}' -u \"\$u:\$p\" $1"; }
[ "$(with_login http://127.0.0.1:8080/secure/bot/admin/)" = 200 ] && ok "panel with the generated login: 200" || bad "panel with the generated login"
[ "$(with_login http://127.0.0.1:8080/secure/secrets/)" = 200 ] && ok "secrets form with the generated login: 200" || bad "secrets form with the generated login"
[ "$(with_login http://127.0.0.1:8080/secure/people_merge/)" = 200 ] && ok "people panel with the generated login: 200" || bad "people panel with the generated login"
check "gateway holds no Google, graph or CouchDB secret (names only)" \
  sh_in '! cut -d= -f1 state/secrets/gateway.env | grep -Eq "^(GOOGLE_|NEO4J_|COUCHDB_|DEEPSEEK_)"'
check "secret files are private" sh_in '[ "$(stat -c %a secrets.env)" = 600 ] && [ -z "$(find state/secrets -type f ! -perm 600)" ]'

check "the assistant reaches both tool servers (MCP initialize)" \
  sh_in 'docker cp tests/e2e/mcp_probe.js mybot-openclaw-gateway-1:/tmp/mcp_probe.js >/dev/null && docker exec mybot-openclaw-gateway-1 node /tmp/mcp_probe.js http://graph-tools-proxy:8000/mcp http://graphiti-proxy:8000/mcp'
check "the assistant cannot open a connection to the graph database or the socket proxy" \
  sh_in 'docker cp tests/e2e/reach_probe.js mybot-openclaw-gateway-1:/tmp/reach_probe.js >/dev/null && ! docker exec mybot-openclaw-gateway-1 node /tmp/reach_probe.js memgraph:7687 docker-proxy:2375'
check "the same probe does see a server it should reach" \
  sh_in 'docker exec mybot-openclaw-gateway-1 node /tmp/reach_probe.js graph-tools-proxy:8000'

# Memory: graph-tools builds its raw-text index of the (empty) vault at start; the assistant has the memory rules
# skill; the shipped image answers the public memory eval (an invented person's records, tests/memory_eval/).
check "graph-tools built the raw-text index of the vault" \
  sh_in 'for _ in $(seq 1 60); do docker exec mybot-graph-tools-1 python -c "import sys; sys.path.insert(0, \"/app\"); import rawindex; sys.exit(0 if rawindex.RawIndex(\"/vault\", \"/rawindex/raw.sqlite\").status().get(\"ready\") else 1)" && exit 0; sleep 2; done; exit 1'
check "the assistant has the memory rules skill" \
  sh_in 'docker exec mybot-openclaw-gateway-1 test -s /home/node/.openclaw/skills/suslik-memory/SKILL.md'
check "the shipped image answers the public memory eval" \
  sh_in 'docker exec mybot-graph-tools-1 mkdir -p /tmp/me && docker cp tests/e2e/memory_eval_probe.py mybot-graph-tools-1:/tmp/me/ >/dev/null && docker cp tests/memory_eval mybot-graph-tools-1:/tmp/me/ >/dev/null && docker exec mybot-graph-tools-1 python /tmp/me/memory_eval_probe.py'

say "== 6. a message in, a reply out =="
calls() { inside curl -fsS "$MOCK/_calls"; }
replied_to() { calls | python3 -c "
import json,sys
want=str($1)
try: calls=json.load(sys.stdin)
except ValueError: sys.exit(1)
hits=[c for c in calls if c['kind']=='telegram' and str(c['params'].get('chat_id'))==want and 'E2E-PONG' in json.dumps(c['params'])]
sys.exit(0 if hits else 1)"; }
any_call_to() { calls | python3 -c "
import json,sys
want=str($1)
sys.exit(0 if any(c['kind']=='telegram' and str(c['params'].get('chat_id'))==want for c in json.load(sys.stdin)) else 1)"; }
check "the assistant signed in to the (mock) Bot API" sh_in "curl -fsS $MOCK/_calls | grep -q '\"getMe\"'"
inside curl -fsS -X POST -H 'Content-Type: application/json' -d "{\"from_id\": $STRANGER_ID, \"text\": \"hello from a stranger\"}" "$MOCK/_inject" >/dev/null
inside curl -fsS -X POST -H 'Content-Type: application/json' -d "{\"from_id\": $OWNER_ID, \"text\": \"ping\"}" "$MOCK/_inject" >/dev/null
got=0
for _ in $(seq 1 60); do if replied_to "$OWNER_ID"; then got=1; break; fi; sleep 3; done
[ "$got" = 1 ] && ok "owner's message -> model -> reply sent to the owner" || bad "no reply reached the owner within 3 min"
check "the model stand-in was asked" sh_in "curl -fsS $MOCK/_calls | grep -q '\"chat.completions\"'"
if replied_to "$STRANGER_ID"; then bad "a stranger got the model's answer"; else ok "a stranger's message got no model answer"; fi

say "== 7. the scheduler and its jobs on an empty installation =="
sched() { sh_in "docker exec mybot-scheduler-1 $1"; }
# A job the scheduler is running at this moment (its catch-up at start) refuses a second
# instance; that is correct, so try again shortly.
# Only that refusal is retried: a job that fails fails at once, with the end of its output.
run_job() { once "docker exec mybot-scheduler-1 python3 stack/scheduler/scheduler.py --once $1"; }
once() {
  local out
  for _ in $(seq 1 60); do
    out="$(sh_in "$1" 2>&1)" && return 0
    printf '%s\n' "$out" | grep -q 'previous run still going; skipped' || { printf '%s\n' "$out" | tail -n 8 | sed 's/^/      | /'; return 1; }
    sleep 2
  done
  return 1
}
for job in vault-snapshot link-people openclaw-watch health-monitor secrets-apply; do
  if run_job "$job"; then ok "job $job succeeds"; else bad "job $job"; fi
done
if calls | grep -Eq 'issue\(s\)|is not running'; then
  bad "an alarm about the starting installation was sent to the owner"
  calls | python3 -c "
import json, sys
for c in json.load(sys.stdin):
    t = json.dumps(c, ensure_ascii=False)
    if 'issue(s)' in t or 'is not running' in t:
        print('      | ' + t[:1500])" || true                 # what it said, so the failure explains itself
else ok "no false alarm reached the owner while the installation was starting"; fi
check "link-people reported an empty registry, not a crash" sh_in 'tail -4 link-people.log | grep -q "nothing to link" && ! tail -4 link-people.log | grep -q "exited non-zero"'
check "the scheduler can list containers through the proxy" sched "docker ps -q"
deny() { local what="$1"; shift; if sched "$*" >/dev/null 2>&1; then bad "proxy allowed: $what"; else ok "proxy refuses: $what"; fi; }
deny "a container that mounts the host's root"   "docker run --rm -v /:/host alpine:3 true"
deny "a privileged container"                    "docker run --rm --privileged alpine:3 true"
deny "a container that mounts the docker socket" "docker run --rm -v /var/run/docker.sock:/s alpine:3 true"
deny "a container outside this project"          "docker run --rm alpine:3 true"
deny "copying files out of a container"          "docker cp mybot-memgraph-1:/var/lib/memgraph /tmp/x"
deny "removing a volume"                         "docker volume rm mybot_graphiti_feeder_state"
check "no service but the proxy has the docker socket" \
  inside sh -c '[ "$(docker ps -q | xargs docker inspect --format "{{.Name}} {{range .Mounts}}{{.Source}} {{end}}" | grep -c docker.sock)" = 1 ]'

say "== 8. changing a secret restarts only what reads it =="
ids() { inside docker inspect --format '{{.Id}}' mybot-openclaw-gateway-1 mybot-memgraph-1 mybot-graphiti-mcp-1 mybot-edge-1 2>/dev/null | tr '\n' ' '; }
before="$(ids)"
# the way the web form does it: the scheduler applies, through the proxy
sh_in 'printf "%s\n" "e2e-elevenlabs-fake" | ./install secret ELEVENLABS_API_KEY --no-start' >/dev/null
if sched "bash scripts/sync-secrets.sh" >/dev/null 2>&1; then ok "sync-secrets.sh ran inside the scheduler"; else bad "sync-secrets.sh inside the scheduler"; fi
after="$(ids)"
read -ra b <<<"$before"; read -ra a <<<"$after"
[ "${b[0]}" != "${a[0]}" ] && ok "gateway was recreated" || bad "gateway was not recreated"
[ "${b[1]}" = "${a[1]}" ] && [ "${b[2]}" = "${a[2]}" ] && [ "${b[3]}" = "${a[3]}" ] && ok "the graph database, the graph server and the proxy were left alone" || bad "other services were recreated"
check "the new key reached the gateway's file (name only)" sh_in 'cut -d= -f1 state/secrets/gateway.env | grep -qx ELEVENLABS_API_KEY'
for _ in $(seq 1 45); do [ "$(inside docker inspect --format '{{.State.Health.Status}}' mybot-openclaw-gateway-1 2>/dev/null)" = healthy ] && break; sleep 2; done

say "== 9. running the installer again changes nothing =="
h1="$(sh_in 'cat .env state/auth/password.bcrypt openclaw/openclaw.json | sha256sum')"
# Every container of the installation, not a sample: a rebuilt image (a new ID for the same
# source) recreates exactly the services built here, which the four above do not all cover.
all_ids() { inside docker ps -a --filter label=com.docker.compose.project=mybot --format '{{.Names}} {{.ID}}' | sort; }
before="$(all_ids)"
if out="$(sh_in './install --answers /root/answers.env' 2>&1)"; then ok "second run exits 0"; else bad "second run"; printf '%s\n' "$out" | tail -15; fi
h2="$(sh_in 'cat .env state/auth/password.bcrypt openclaw/openclaw.json | sha256sum')"
[ "$h1" = "$h2" ] && ok "generated passwords and gateway config are unchanged" || bad "generated files changed on re-run"
after="$(all_ids)"
[ -n "$before" ] && [ "$before" = "$after" ] && ok "no container was recreated" \
  || { bad "containers were recreated on re-run"; diff <(printf '%s\n' "$before") <(printf '%s\n' "$after") | sed 's/^/      | /' || true; }

say "== 10. doctor =="
if sh_in './install doctor core'; then ok "doctor core"; else bad "doctor core"; fi
if sh_in './install doctor auth'; then ok "doctor auth"; else bad "doctor auth"; fi

# shellcheck source=scripts/e2e-modules.sh
. "$ROOT/scripts/e2e-modules.sh"
modules_people_proactive
modules_timeline
modules_states
# the owner's add-ons, from a chat message to notes in the vault (E2E_ADDONS=1, and in the full run)
if [ "${E2E_ADDONS:-0}" = 1 ] || [ "${E2E_FULL:-0}" = 1 ]; then modules_addons; fi

if [ "${E2E_FULL:-0}" = 1 ]; then
  say "== 20. modules: media =="
  if sh_in './install module add media' >/dev/null 2>&1; then ok "module add media"; else bad "module add media"; fi
  if sh_in './install doctor media'; then ok "doctor media (encrypted round trip)"; else bad "doctor media"; fi
  # the route exists only after the proxy took its new config: no password prompt, the proxy's own 404
  [ "$(code http://127.0.0.1:8080/secure/media/m/nothing?t=x)" = 404 ] && [ "$(code http://127.0.0.1:8080/secure/media/healthz)" = 200 ] \
    && ok "the auth proxy routes media links to the media proxy after the module was added" || bad "the media route is not live in the auth proxy"
  say "== 21. modules: sync (builds the pinned bridge with its patch) =="
  if sh_in './install module add sync' >/dev/null 2>&1; then ok "module add sync"; else bad "module add sync"; fi
  # The bridge scans the vault once at start and then watches it; give it time to be watching,
  # and write again on each round so a change is there to be seen.
  sleep 30
  found=0
  for n in $(seq 1 30); do
    sh_in "echo '# e2e note $n' > /srv/mybot/vault/e2e-note.md; chown 1000:1000 /srv/mybot/vault/e2e-note.md"
    sleep 6
    if sh_in '. ./.env; docker exec mybot-couchdb-1 curl -fsS -u "$COUCHDB_USER:$COUCHDB_PASSWORD" "http://127.0.0.1:5984/$LIVESYNC_DB/_all_docs?limit=50" | grep -q "e2e-note"' 2>/dev/null; then found=1; break; fi
  done
  [ "$found" = 1 ] && ok "a note written to the vault reached CouchDB" || bad "note did not reach CouchDB"
  if sh_in './install doctor sync'; then ok "doctor sync"; else bad "doctor sync"; fi
  if sh_in './install module remove sync' >/dev/null 2>&1; then ok "module remove sync"; else bad "module remove sync"; fi
  check "its containers are gone and its data volume is still there" \
    inside sh -c '! docker ps -a --format "{{.Names}}" | grep -Eq "couchdb|bridge" && docker volume ls -q | grep -q couchdb_data'
  say "== 22. modules: google service without accounts =="
  if sh_in './install module add calendar --no-start && scripts/stack-init.py >/dev/null && scripts/stack up -d google-actions' >/dev/null 2>&1; then ok "google-actions starts"; else bad "google-actions start"; fi
  sleep 5
  check "the assistant's container reaches it and sees no account" \
    sh_in 'docker exec mybot-openclaw-gateway-1 python3 /home/node/.openclaw/skills/google-actions/gactions.py accounts | grep -qx "\[\]"'
  check "the gmail skill takes the same route" \
    sh_in 'docker exec mybot-openclaw-gateway-1 python3 /home/node/.openclaw/skills/gmail/gmail.py accounts | tr -d " \n" | grep -qx "\[\]"'
  check "a send call is refused through the service" \
    sh_in 'docker exec mybot-openclaw-gateway-1 python3 /home/node/.openclaw/skills/gmail/gmail.py api --account personal --method POST --path /gmail/v1/users/me/messages/send 2>&1 | grep -q "not available"'
  check "the gateway's environment has no Google credential (names only)" \
    sh_in '! docker exec mybot-openclaw-gateway-1 sh -c "env | cut -d= -f1" | grep -q "^GOOGLE_\(OAUTH\|REFRESH\)"'
  modules_backup
  modules_telegram
  modules_whatsapp
  say "== 29. domain mode with the portal and a second factor =="
  sh_in 'printf "EDGE_TLS=internal\n" >> config/instance.env'
  if sh_in './install auth domain bot.e2e.example' >/dev/null 2>&1; then ok "switch to domain mode"; else bad "switch to domain mode"; fi
  rc="$(inside curl -sk -o /dev/null -w '%{http_code}' --resolve bot.e2e.example:443:127.0.0.1 https://bot.e2e.example/secure/bot/admin/)"
  { [ "$rc" = 302 ] || [ "$rc" = 401 ]; } && ok "panel now redirects to the portal ($rc)" || bad "panel in domain mode answered $rc"
  check "the portal's first login went to its own file" sh_in '[ -s state/auth/initial-password-portal.txt ] && [ -s state/auth/initial-password.txt ]'
  # read the output whole: grep -q stopping early would break the installer's pipe, and pipefail fails the test
  if grep -q 'otpauth://totp/' <<<"$(sh_in './install auth totp' 2>&1 || true)"; then ok "TOTP enrolment without e-mail"; else bad "TOTP enrolment"; fi
  if sh_in './install auth local' >/dev/null 2>&1; then ok "switch back to local mode"; else bad "switch back to local mode"; fi
  [ "$(code http://127.0.0.1:8080/secure/bot/admin/)" = 401 ] && ok "panel asks for the password again" || bad "panel after switching back"
  check "the portal container is gone" inside sh -c '! docker ps -a --format "{{.Names}}" | grep -q authelia'

  say "== pulling the stack's own images instead of building them (IMAGE_SOURCE=pull) =="
  # A registry inside the test machine stands in for the public one; nothing leaves it. Every
  # image built above (every mybot/*: the installer pulls all its modules' images, the embedder
  # among them) is pushed there, the small ones are then deleted locally, and the
  # installer runs again with IMAGE_SOURCE=pull: it must fetch them and build nothing.
  REG=localhost:5000; NS=e2e/bot; TAG=e2e
  own="$(inside docker image ls --format '{{.Repository}}:{{.Tag}}' | sed -n 's#^mybot/\([^:]*\):latest$#\1#p' | sort -u | tr '\n' ' ')"
  small="graphiti-memgraph graph-tools graph-ui secrets-panel scheduler"
  say "  the stack's own images: $own"
  inside docker run -d --name e2e-registry -p 127.0.0.1:5000:5000 "$REGISTRY_IMAGE" >/dev/null
  for _ in $(seq 1 30); do inside curl -fsS "http://$REG/v2/" >/dev/null 2>&1 && break; sleep 1; done
  pushed=1
  for n in $own; do
    inside sh -c "docker tag mybot/$n:latest $REG/$NS/$n:$TAG && docker push -q $REG/$NS/$n:$TAG" >/dev/null 2>&1 || pushed=0
  done
  [ "$pushed" = 1 ] && ok "the built images are in the test registry" || bad "push to the test registry"
  sh_in 'scripts/stack down' >/dev/null 2>&1 || true
  inside sh -c "for n in $small; do docker rmi -f mybot/\$n:latest $REG/$NS/\$n:$TAG; done" >/dev/null 2>&1 || true
  check "the small images are gone from this machine" \
    inside sh -c "! docker image ls --format '{{.Repository}}' | grep -Eq '/(graphiti-memgraph|graph-tools|graph-ui|secrets-panel|scheduler)\$'"
  inside sh -c "cat /root/answers.env; printf 'IMAGE_SOURCE=pull\nIMAGE_REGISTRY=$REG\nIMAGE_NAMESPACE=$NS\nIMAGE_TAG=$TAG\n'" \
    | inside sh -c 'cat > /root/answers-pull.env'
  if sh_in './install --answers /root/answers-pull.env'; then ok "installer finished in pull mode, every service healthy"; else bad "installer in pull mode"; fi
  for n in $small; do
    svc=$n; [ "$n" = graphiti-memgraph ] && svc=graphiti-mcp      # the image is named after what it is
    [ "$(inside docker inspect --format '{{.Config.Image}}' "mybot-$svc-1" 2>/dev/null)" = "$REG/$NS/$n:$TAG" ] \
      && ok "$svc runs the pulled image" || bad "$svc does not run $REG/$NS/$n:$TAG"
  done
  [ "$(inside docker inspect --format '{{.Config.Image}}' mybot-openclaw-gateway-1 2>/dev/null)" = "$REG/$NS/openclaw:$TAG" ] \
    && ok "the assistant runs the registry's image" || bad "the assistant does not run $REG/$NS/openclaw:$TAG"
  check "nothing was built: no local mybot/* copy of the pulled images" \
    inside sh -c "! docker image ls --format '{{.Repository}}' | grep -Eq '^mybot/(graphiti-memgraph|graph-tools|graph-ui|secrets-panel|scheduler)\$'"
  check "the pulled images carry the registry's digest" \
    inside sh -c "for n in $small; do docker image inspect --format '{{index .RepoDigests 0}}' $REG/$NS/\$n:$TAG | grep -q '@sha256:' || exit 1; done"
  if sh_in './install doctor core'; then ok "doctor core in pull mode"; else bad "doctor core in pull mode"; fi
  inside docker rm -f e2e-registry >/dev/null 2>&1 || true
fi

release_files_unchanged "everything above"

say ""
say "passed $PASS, failed $FAIL"
[ "$FAIL" = 0 ]
