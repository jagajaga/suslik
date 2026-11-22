#!/usr/bin/env bash
# SPDX-License-Identifier: AGPL-3.0-only
# Builds and (re)starts the Suslik server (deploy/docker-compose.yml: the gateway and its meetings service, one compose
# project), then waits until both are healthy.
# Needs only the docker CLI with access to the target daemon (no root; DOCKER_HOST=ssh://... works): host paths are
# checked and written through throwaway alpine containers, so they need not exist where this script runs.
# Settings: deploy/.env (see deploy/.env.example), or the file SUSLIK_DEPLOY_ENV names; the environment wins.
# Refuses to deploy while any required setting is missing or a meetings host folder does not exist.
set -euo pipefail
cd "$(dirname "$0")/.."

REQUIRED=(SUSLIK_HOME SUSLIK_PUBLIC_ORIGIN SUSLIK_OWNER_NAME AUTHELIA_HOST AUTHELIA_ALLOWED_USERS SUSLIK_APP_CERT_SHA256
  SUSLIK_TELEGRAM_CHAT_ID SECRETS_PANEL_PUBLIC_URL OPENCLAW_HOST_DIR SUSLIK_VAULT_HOST_DIR SUSLIK_FCM_KEY_HOST_FILE
  TELEGRAM_BACKUP_HOST_DIR SUSLIK_MEETINGS_HOME SUSLIK_MEETINGS_ENV_FILE)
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

# Speaker models: pinned by checksum (deploy/meetings-models.sha256), fetched when missing from the models-v1 release of
# the GitHub repository GITHUB_REPOSITORY (owner/name, default this one; needs GH_TOKEN with access to it).
# SUSLIK_MEETINGS_MODELS=optional deploys without them (voice recognition off).
GITHUB_REPOSITORY=${GITHUB_REPOSITORY:-jagajaga/suslik}
MODELS=$SUSLIK_MEETINGS_HOME/models
absent=$(docker run --rm -i -v "$MODELS:/m:ro" alpine:3 sh -c \
  'cd /m && while read -r sum name; do [ -n "$name" ] || continue; echo "$sum  $name" | sha256sum -c -s 2>/dev/null || echo "$name"; done' \
  < deploy/meetings-models.sha256)
for name in $absent; do
  if [[ -z "${GH_TOKEN:-}" && "${SUSLIK_MEETINGS_MODELS:-}" == optional ]]; then echo "model $name missing: voice recognition off"; continue; fi
  echo "fetching model $name"
  : "${GH_TOKEN:?GH_TOKEN needed to download models from $GITHUB_REPOSITORY (or SUSLIK_MEETINGS_MODELS=optional)}"
  sum=$(awk -v n="$name" '$2 == n { print $1 }' deploy/meetings-models.sha256)
  dl=$(mktemp -d); trap 'rm -rf "$dl" "${tmp_dir:-}"' EXIT
  asset=$(curl -fsSL -H "Authorization: Bearer $GH_TOKEN" "https://api.github.com/repos/$GITHUB_REPOSITORY/releases/tags/models-v1" |
    python3 -c "import json,sys; print(next(a['url'] for a in json.load(sys.stdin)['assets'] if a['name']=='$name'))")
  curl -fsSL -H "Authorization: Bearer $GH_TOKEN" -H "Accept: application/octet-stream" -o "$dl/$name" "$asset"
  echo "$sum  $dl/$name" | sha256sum -c --status || { echo "checksum mismatch for $name" >&2; exit 1; }
  docker run --rm -i -v "$MODELS:/m" -e "N=$name" alpine:3 sh -c \
    'cat > "/m/.$N.tmp" && chown 1000:1000 "/m/.$N.tmp" && mv -f "/m/.$N.tmp" "/m/$N"' < "$dl/$name"
  rm -rf "$dl"
done

# The compose plugin (docker compose), else the standalone docker-compose (a host without the plugin).
if docker compose version >/dev/null 2>&1; then COMPOSE=(docker compose); else COMPOSE=(docker-compose); fi
COMPOSE+=(-p suslik-gateway -f deploy/docker-compose.yml)
"${COMPOSE[@]}" config -q
"${COMPOSE[@]}" build --pull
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
