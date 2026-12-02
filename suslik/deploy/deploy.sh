#!/usr/bin/env bash
# SPDX-License-Identifier: AGPL-3.0-only
# Builds and (re)starts the Suslik server (deploy/docker-compose.yml: the gateway and its meetings service, one compose
# project), then waits until both are healthy.
# Needs only the docker CLI with access to the target daemon (no root; DOCKER_HOST=ssh://... works): host paths are
# checked and written through throwaway alpine containers, so they need not exist where this script runs.
# Settings: deploy/.env (see deploy/.env.example), or the file SUSLIK_DEPLOY_ENV names; the environment wins.
# Refuses to deploy while any required setting is missing or a meetings host folder does not exist, and while a live
# call is going on (the gateway restart would cut it):
#   deploy.sh               refuse at once when a call is going on (exit 4)
#   deploy.sh --wait[=MIN]  wait for it to end, checking every 30 s (default up to 240 min), then deploy
#   deploy.sh --force       deploy anyway (the apps keep the transcript and resend it, but never do this during a call)
set -euo pipefail
cd "$(dirname "$0")/.."

FORCE=0
WAIT_MIN=0
for a in "$@"; do
  case $a in
    --force) FORCE=1 ;;
    --wait) WAIT_MIN=240 ;;
    --wait=*) WAIT_MIN=${a#--wait=}; [[ "$WAIT_MIN" =~ ^[0-9]+$ ]] || { echo "deploy: --wait=MINUTES, got '$a'" >&2; exit 2; } ;;
    *) echo "deploy: unknown argument '$a' (deploy.sh [--wait[=MINUTES]] [--force])" >&2; exit 2 ;;
  esac
done

REQUIRED=(SUSLIK_HOME SUSLIK_PUBLIC_ORIGIN SUSLIK_OWNER_NAME AUTHELIA_HOST AUTHELIA_ALLOWED_USERS SUSLIK_APP_CERT_SHA256
  SUSLIK_TELEGRAM_CHAT_ID SECRETS_PANEL_PUBLIC_URL OPENCLAW_HOST_DIR SUSLIK_VAULT_HOST_DIR SUSLIK_FCM_KEY_HOST_FILE
  TELEGRAM_BACKUP_HOST_DIR SUSLIK_MEETINGS_HOME SUSLIK_MEETINGS_ENV_FILE SUSLIK_FEEDER_CAP_HOST_DIR
  SUSLIK_MEMORY_IMPORT_HOST_DIR)
# Host folders the meetings service mounts: each must be an existing absolute directory on the docker host.
MEETINGS_DIRS=(SUSLIK_MEETINGS_VAULT_MEETINGS_DIR SUSLIK_MEETINGS_TIMELINE_DIR SUSLIK_MEETINGS_BOT_DATA_DIR
  SUSLIK_MEETINGS_ROSTER_DIR SUSLIK_MEETINGS_OWNER_VOICE_DIR SUSLIK_MEETINGS_PEOPLE_REGISTRY_CODE_DIR
  SUSLIK_MEETINGS_PEOPLE_REGISTRY_DB_DIR SUSLIK_MEETINGS_OPENCLAW_STATE_DIR)
MEETINGS_PORT=8792   # published on the host's 127.0.0.1 for the system Caddy (deploy/meetings.Caddyfile.snippet)

# KEY=VALUE lines (comments and blanks skipped, one pair of surrounding quotes stripped, a later line wins).
# Read as data, never executed. Variables already in the environment are kept.
ENV_FILE=${SUSLIK_DEPLOY_ENV:-deploy/.env}
if [[ -f "$ENV_FILE" ]]; then
  declare -A preset=()
  while IFS= read -r name; do preset[$name]=1; done < <(compgen -e)
  while IFS= read -r line || [[ -n "$line" ]]; do
    [[ "$line" =~ ^[[:space:]]*(#|$) ]] && continue
    if [[ ! "$line" =~ ^[[:space:]]*([A-Za-z_][A-Za-z0-9_]*)=(.*)$ ]]; then
      echo "deploy: $ENV_FILE: not KEY=VALUE: $line" >&2; exit 1
    fi
    key=${BASH_REMATCH[1]} value=${BASH_REMATCH[2]}
    [[ "$value" =~ ^\"(.*)\"$ || "$value" =~ ^\'(.*)\'$ ]] && value=${BASH_REMATCH[1]}
    [[ -n "${preset[$key]:-}" ]] || export "$key=$value"
  done < "$ENV_FILE"
elif [[ -n "${SUSLIK_DEPLOY_ENV:-}" ]]; then
  echo "deploy: SUSLIK_DEPLOY_ENV=$SUSLIK_DEPLOY_ENV does not exist" >&2; exit 1
fi

missing=()
for key in "${REQUIRED[@]}"; do [[ -n "${!key:-}" ]] || missing+=("$key"); done
if (( ${#missing[@]} )); then
  echo "deploy: refusing to deploy, missing settings: ${missing[*]}" >&2
  echo "deploy: set them in $ENV_FILE (template: deploy/.env.example) or in the environment" >&2
  exit 1
fi

# The meetings env file (secrets: deploy/meetings.env.example) is a host path. Compose reads env_file where it runs, so
# when this machine cannot read it (DOCKER_HOST elsewhere, or a deploy container without the host's home) it is copied
# through docker into a private temporary file, removed on exit.
MEETINGS_ENV=$SUSLIK_MEETINGS_ENV_FILE
if [[ ! -r "$MEETINGS_ENV" ]]; then
  tmp_dir=$(mktemp -d); chmod 700 "$tmp_dir"; trap 'rm -rf "$tmp_dir"' EXIT
  if ! docker run --rm --mount "type=bind,src=$MEETINGS_ENV,dst=/e,readonly" alpine:3 cat /e > "$tmp_dir/meetings.env"; then
    echo "deploy: SUSLIK_MEETINGS_ENV_FILE=$MEETINGS_ENV cannot be read on the docker host" >&2; exit 1
  fi
  MEETINGS_ENV=$tmp_dir/meetings.env
  export SUSLIK_MEETINGS_ENV_FILE=$MEETINGS_ENV
fi
# KEY=value from the meetings env file (last one wins; an unquoted " # comment" and surrounding quotes are dropped).
meetings_env () {
  local line
  line=$(grep -E "^[[:space:]]*$1=" "$MEETINGS_ENV" | tail -n 1 | cut -d= -f2-) || true
  line=$(printf '%s' "$line" | sed -E 's/[[:space:]]+#.*$//; s/^[[:space:]]+//; s/[[:space:]]+$//')
  line=${line#\"}; line=${line%\"}; line=${line#\'}; line=${line%\'}
  printf '%s' "$line"
}

# Compatibility: before the meetings service was part of this deployment, its folders were named in its own env file
# with the prefix MEETING_SYNC_ (and MEETING_SYNC_MODELS); deploy/.env wins over those.
for key in "${MEETINGS_DIRS[@]}" SUSLIK_MEETINGS_MODELS; do
  [[ -n "${!key:-}" ]] || export "$key=$(meetings_env "MEETING_SYNC_${key#SUSLIK_MEETINGS_}")"
done

bad=0
for key in "${MEETINGS_DIRS[@]}"; do
  v=${!key}
  if [[ -z "$v" ]]; then echo "deploy: $key is not set (deploy/.env)" >&2; bad=1; continue; fi
  if [[ "$v" != /* ]]; then echo "deploy: $key must be an absolute path, got '$v'" >&2; bad=1; continue; fi
  docker run --rm --mount "type=bind,src=$v,dst=/d,readonly" alpine:3 test -d /d 2>/dev/null ||
    { echo "deploy: $key=$v is not an existing directory on the docker host" >&2; bad=1; }
done
UPLOAD_TOKEN=$(meetings_env UPLOAD_TOKEN)
if (( ${#UPLOAD_TOKEN} < 24 )); then echo "deploy: UPLOAD_TOKEN in SUSLIK_MEETINGS_ENV_FILE must be at least 24 characters" >&2; bad=1; fi
(( bad == 0 )) || { echo "deploy: fix the settings above; nothing was changed" >&2; exit 1; }

# The meetings port must be free or already ours: compose would otherwise recreate the gateway and then fail to start
# the meetings service, leaving the gateway pointed at nothing.
holders=$(docker ps --filter "publish=$MEETINGS_PORT" --format '{{.Names}}' | grep -vx suslik-meetings || true)
if [[ -n "$holders" ]]; then
  echo "deploy: host port $MEETINGS_PORT is held by: $holders. Stop it first (docker stop <name>); nothing was changed" >&2
  exit 1
fi

# Data and key directories are host paths owned by the service user (uid 1000).
docker run --rm -v "$SUSLIK_HOME:/h" -v "$OPENCLAW_HOST_DIR/media/inbound:/inbound" -v "$SUSLIK_MEETINGS_HOME:/m" alpine:3 sh -c \
  'mkdir -p /h/data /h/keys /inbound/suslik /m/data /m/models && chown 1000:1000 /h/data /h/keys /inbound/suslik /m/data /m/models && chmod 700 /h/keys'
# The gateway's copy of the meetings upload token (stdin, never on a command line).
printf '%s\n' "$UPLOAD_TOKEN" | docker run --rm -i -v "$SUSLIK_HOME/keys:/k" alpine:3 sh -c \
  'umask 077 && cat > /k/.meetings.token && chown 1000:1000 /k/.meetings.token && mv -f /k/.meetings.token /k/meetings.token'

# Speaker models: each line of deploy/meetings-models.sha256 is "sha256 name url" of a public model, fetched when
# missing or different. SUSLIK_MEETINGS_MODELS_LOCAL names a manifest of the same shape kept outside the repository
# for models of your own (its URLs are fetched with GH_TOKEN when it is set, e.g. a private release asset's API URL);
# its line for a name replaces the public one, so your own file of that name is kept, never overwritten.
# Other files in $SUSLIK_MEETINGS_HOME/models are left alone and used. SUSLIK_MEETINGS_MODELS=optional: a model that
# cannot be fetched is skipped (voice recognition then uses what is there, or is off).
MODELS=$SUSLIK_MEETINGS_HOME/models
local_manifest=/dev/null
if [[ -n "${SUSLIK_MEETINGS_MODELS_LOCAL:-}" ]]; then
  [[ -r "$SUSLIK_MEETINGS_MODELS_LOCAL" ]] || { echo "deploy: SUSLIK_MEETINGS_MODELS_LOCAL=$SUSLIK_MEETINGS_MODELS_LOCAL is not readable" >&2; exit 1; }
  local_manifest=$SUSLIK_MEETINGS_MODELS_LOCAL
fi
# Plain arrays, no associative ones: bash 3.2 (macOS) runs this too.
names=() sums=() urls=() owns=()
model_index () { local i; for i in "${!names[@]}"; do [[ "${names[i]}" == "$1" ]] && { echo "$i"; return 0; }; done; return 1; }
for f in "$local_manifest" deploy/meetings-models.sha256; do
  while read -r sum name url _; do
    [[ -n "${name:-}" && "$sum" != \#* ]] || continue
    model_index "$name" >/dev/null && continue       # a line of your own wins over the public pin of that name
    names+=("$name"); sums+=("$sum"); urls+=("$url"); owns+=("$([[ $f == "$local_manifest" ]] && echo 1 || true)")
  done < "$f"
done
manifest=""
for i in "${!names[@]}"; do manifest+="${sums[i]}  ${names[i]}"$'\n'; done
absent=$(printf '%s\n' "$manifest" | docker run --rm -i -v "$MODELS:/m:ro" alpine:3 sh -c \
  'cd /m && while read -r sum name url; do [ -n "$name" ] || continue; echo "$sum  $name" | sha256sum -c -s 2>/dev/null || echo "$name"; done')
for name in $absent; do
  i=$(model_index "$name"); sum=${sums[i]}; url=${urls[i]}
  [[ "$name" =~ ^[A-Za-z0-9._-]+$ && "$url" == https://* ]] || { echo "deploy: model $name: needs a plain name and an https URL" >&2; exit 1; }
  echo "fetching model $name"
  auth=(); [[ -n "${GH_TOKEN:-}" && -n "${owns[i]}" ]] && auth=(-H "Authorization: Bearer ${GH_TOKEN}" -H "Accept: application/octet-stream")
  dl=$(mktemp -d); trap 'rm -rf "$dl" "${tmp_dir:-}"' EXIT
  if ! curl -fsSL "${auth[@]}" -o "$dl/$name" "$url"; then
    if [[ "${SUSLIK_MEETINGS_MODELS:-}" == optional ]]; then echo "model $name could not be fetched: skipped"; rm -rf "$dl"; continue; fi
    echo "deploy: could not fetch model $name (SUSLIK_MEETINGS_MODELS=optional deploys without it)" >&2; exit 1
  fi
  echo "$sum  $dl/$name" | sha256sum -c --status || { echo "checksum mismatch for $name" >&2; exit 1; }
  docker run --rm -i -v "$MODELS:/m" -e "N=$name" alpine:3 sh -c \
    'cat > "/m/.$N.tmp" && chown 1000:1000 "/m/.$N.tmp" && mv -f "/m/.$N.tmp" "/m/$N"' < "$dl/$name"
  rm -rf "$dl"
done

# Never during a live call (STATUS.md standing rules): the gateway's own answer (suslik-admin live status: open calls
# heard from in the last 10 min, saves in progress), or, from an image older than that command, its database read
# directly (open calls with a frame in the last 45 min). No gateway container: nothing to cut.
LIVE_QUERY='const {DatabaseSync}=require("node:sqlite");const d=new DatabaseSync((process.env.SUSLIK_DATA_DIR||"/data")+"/suslik.sqlite",{readOnly:true});const now=Date.now();let r=[];try{r=d.prepare("SELECT id,state,app,last_at FROM live_sessions WHERE state IN (\x27open\x27,\x27saving\x27)").all()}catch{}const s=r.map(x=>({id:x.id,state:x.state,app:x.app,lastSeenSecondsAgo:Math.round((now-x.last_at)/1000),active:x.state==="saving"||now-x.last_at<2700000}));console.log(JSON.stringify({active:s.filter(x=>x.active).length,sessions:s}))'
live_status () {
  [[ -n "$(docker ps --filter 'name=^suslik-gateway$' --format '{{.Names}}')" ]] || { echo '{"active":0,"sessions":[]}'; return 0; }
  local out
  out=$(docker exec suslik-gateway suslik-admin live status 2>/dev/null) || true
  [[ "$out" == '{"active":'* ]] || out=$(docker exec suslik-gateway node -e "$LIVE_QUERY" 2>/dev/null) || true
  [[ "$out" == '{"active":'* ]] || return 1
  printf '%s\n' "$out"
}
no_live_call () {
  if (( FORCE )); then echo "deploy: --force: not checking for a live call"; return 0; fi
  local deadline=$(( SECONDS + WAIT_MIN * 60 )) st n
  while :; do
    st=$(live_status) || { echo "deploy: refusing: cannot tell whether a live call is going on (suslik-admin live status did not answer); --force deploys anyway" >&2; exit 4; }
    [[ "$st" =~ \"active\":([0-9]+) ]] && n=${BASH_REMATCH[1]} || n=1
    (( n == 0 )) && return 0
    if (( SECONDS >= deadline )); then
      echo "deploy: refusing: a live call is going on ($n), and restarting the gateway would cut it. Nothing was changed. $st" >&2
      echo "deploy: wait for it to end (deploy.sh --wait[=MINUTES]) or, only if you must, --force" >&2
      exit 4
    fi
    echo "deploy: a live call is going on ($n); waiting for it to end ($(( (deadline - SECONDS + 59) / 60 )) min left)"
    sleep "${SUSLIK_DEPLOY_LIVE_POLL_SECONDS:-30}"
  done
}
no_live_call

# The compose plugin (docker compose), else the standalone docker-compose (a host without the plugin).
if docker compose version >/dev/null 2>&1; then COMPOSE=(docker compose); else COMPOSE=(docker-compose); fi
COMPOSE+=(-p suslik-gateway -f deploy/docker-compose.yml)
"${COMPOSE[@]}" config -q
"${COMPOSE[@]}" build --pull
# A call may have started while the images built.
no_live_call
"${COMPOSE[@]}" up -d --remove-orphans
# Healthy = the gateway answers, the meetings service answers, the gateway reaches it by name, and the host port the
# system Caddy uses answers.
healthy () {
  docker exec suslik-gateway wget -qO- http://127.0.0.1:8000/healthz >/dev/null 2>&1 &&
    docker exec suslik-meetings python -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8000/healthz', timeout=4)" >/dev/null 2>&1 &&
    docker exec suslik-gateway wget -qO- http://meetings:8000/healthz >/dev/null 2>&1 &&
    docker run --rm --network host alpine:3 wget -qO- "http://127.0.0.1:$MEETINGS_PORT/healthz" >/dev/null 2>&1
}
for _ in $(seq 1 60); do
  if healthy; then
    echo "healthy"
    docker image prune -f --filter label=app=suslik-meetings >/dev/null
    exit 0
  fi
  sleep 2
done
"${COMPOSE[@]}" logs --tail 80
echo "deploy: not healthy after 2 minutes" >&2
exit 1
