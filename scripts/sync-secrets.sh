#!/usr/bin/env bash
# SPDX-License-Identifier: AGPL-3.0-only
# ============================================================================
#  sync-secrets.sh — mirror locally-held secrets into the running OpenClaw bot
# ============================================================================
# Model: you keep real secrets in ./secrets.env (gitignored, chmod 600), made
# from ./secrets.template.env. docker-compose reads secrets.env as an env_file,
# so the gateway picks the values up at (re)start. This script:
#   1. bootstraps secrets.env from the template if missing,
#   2. (optionally) seeds the existing LightRAG key,
#   3. validates which secrets are set — by NAME ONLY, never printing values,
#   4. applies them by recreating the gateway,
#   5. waits for health and surfaces any Telegram auth signal.
#
# Usage:
#   scripts/sync-secrets.sh                 # bootstrap / validate / apply
#   scripts/sync-secrets.sh --seed-lightrag # also copy LIGHTRAG_API_KEY from
#                                            # $LIGHTRAG_ENV_FILE
#   scripts/sync-secrets.sh --check         # validate only, do not recreate
#
# A secret value is NEVER echoed by this script.
# ============================================================================
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$ROOT"

TEMPLATE="secrets.template.env"
SECRETS="secrets.env"
. config/instance_settings.sh
LIGHTRAG_SRC="${LIGHTRAG_ENV_FILE:-}"
COMPOSE="docker-compose"
SERVICE="openclaw-gateway"
HEALTH_URL="http://127.0.0.1:18789/healthz"

REQUIRED_KEYS=(ANTHROPIC_API_KEY TELEGRAM_BOT_TOKEN)
OPTIONAL_KEYS=(LIGHTRAG_API_KEY)

SEED_LIGHTRAG=0
CHECK_ONLY=0
for arg in "$@"; do
  case "$arg" in
    --seed-lightrag) SEED_LIGHTRAG=1 ;;
    --check)         CHECK_ONLY=1 ;;
    -h|--help)       sed -n '3,31p' "$0"; exit 0 ;;
    *) echo "Unknown arg: $arg (try --help)" >&2; exit 2 ;;
  esac
done

log(){ printf '%s\n' "$*"; }
err(){ printf 'ERROR: %s\n' "$*" >&2; }

# read a KEY's value from secrets.env without exposing it (strip CR for CRLF files)
get_val(){ grep -E "^$1=" "$SECRETS" 2>/dev/null | head -1 | cut -d= -f2- | tr -d '\r'; }

# ---- 1. bootstrap -----------------------------------------------------------
if [[ ! -f "$SECRETS" ]]; then
  [[ -f "$TEMPLATE" ]] || { err "missing $TEMPLATE"; exit 1; }
  cp "$TEMPLATE" "$SECRETS"
  chmod 600 "$SECRETS"
  log "Created $SECRETS from $TEMPLATE (chmod 600)."
  log "Now edit it, fill in your secrets, then re-run: scripts/sync-secrets.sh"
  exit 0
fi
chmod 600 "$SECRETS" 2>/dev/null || true

# ---- 2. optional: seed LightRAG key (value never printed) -------------------
if [[ "$SEED_LIGHTRAG" -eq 1 ]]; then
  if [[ -r "$LIGHTRAG_SRC" ]]; then
    k="$(grep -E '^LIGHTRAG_API_KEY=' "$LIGHTRAG_SRC" 2>/dev/null | head -1 | cut -d= -f2- | tr -d '\r')"
    if [[ -n "$k" ]]; then
      tmp="$(mktemp)"
      if grep -qE '^LIGHTRAG_API_KEY=' "$SECRETS"; then
        awk -v v="$k" '/^LIGHTRAG_API_KEY=/{print "LIGHTRAG_API_KEY=" v; next} {print}' "$SECRETS" >"$tmp"
      else
        cp "$SECRETS" "$tmp"; printf 'LIGHTRAG_API_KEY=%s\n' "$k" >>"$tmp"
      fi
      mv "$tmp" "$SECRETS"; chmod 600 "$SECRETS"
      log "Seeded LIGHTRAG_API_KEY from $LIGHTRAG_SRC."
    else
      log "No LIGHTRAG_API_KEY found in $LIGHTRAG_SRC; nothing to seed."
    fi
  else
    log "$LIGHTRAG_SRC not readable; skipping LightRAG seed."
  fi
fi

# ---- 3. validate (names only) ----------------------------------------------
# An install made from stack/compose.yml needs ONE way to reach a model: a key, or a subscription
# signed in on the server (AI_PROVIDER=*-subscription). Telegram is optional there (the installer:
# no bot token and no owner id = no Telegram), so a set-up server can take `./install secret NAME`.
if [[ "${STACK_LAYOUT:-legacy}" == hardened ]]; then
  REQUIRED_KEYS=()
  OPTIONAL_KEYS=(TELEGRAM_BOT_TOKEN ANTHROPIC_API_KEY OPENAI_API_KEY BOT_LLM_API_KEY)
fi
missing=0
log ""
log "Secret status (values hidden):"
for key in "${REQUIRED_KEYS[@]}"; do
  if [[ -n "$(get_val "$key")" ]]; then log "  [set]     $key"; else log "  [MISSING] $key (required)"; missing=1; fi
done
for key in "${OPTIONAL_KEYS[@]}"; do
  if [[ -n "$(get_val "$key")" ]]; then log "  [set]     $key"; else log "  [blank]   $key (optional)"; fi
done

if [[ "${STACK_LAYOUT:-legacy}" == hardened ]] && [[ "${AI_PROVIDER:-}" != *-subscription ]] \
   && [[ -z "$(get_val ANTHROPIC_API_KEY)$(get_val OPENAI_API_KEY)$(get_val BOT_LLM_API_KEY)" ]]; then
  log "  [MISSING] a model key: ANTHROPIC_API_KEY, OPENAI_API_KEY or BOT_LLM_API_KEY"
  missing=1
fi

if [[ "$missing" -ne 0 ]]; then
  log ""
  err "Required secret(s) missing. Edit $SECRETS, then re-run."
  exit 1
fi

if [[ "$CHECK_ONLY" -eq 1 ]]; then
  log ""
  log "--check: validation passed; not recreating the gateway."
  exit 0
fi

# ---- 4a. an install made from stack/compose.yml ------------------------------
# Each service reads its own file under STATE_DIR/secrets. Rewrite those files and recreate
# only the services whose file changed; health is asked from Docker, because nothing but
# the auth proxy is published on the host.
if [[ "${STACK_LAYOUT:-legacy}" == hardened ]]; then
  log ""
  out="$(python3 scripts/stack-init.py --secrets)" || { err "stack-init.py --secrets failed"; exit 1; }
  read -r -a changed <<<"$(printf '%s\n' "$out" | sed -n 's/^restart://p')"
  running="$(scripts/stack ps --services --status running 2>/dev/null || true)"
  restart=()
  for svc in "${changed[@]}"; do
    if grep -qx "$svc" <<<"$running"; then restart+=("$svc"); fi
  done
  if [[ "${#restart[@]}" -eq 0 ]]; then
    log "Secret files are up to date; no running service reads a changed one."
    exit 0
  fi
  log "Recreating: ${restart[*]}"
  scripts/stack up -d --no-deps --no-build "${restart[@]}" >/dev/null
  if printf '%s\n' "${restart[@]}" | grep -qx "$SERVICE"; then
    log "Waiting for gateway health…"
    cid="$(scripts/stack ps -q "$SERVICE")"
    ok=0
    for _ in $(seq 1 150); do   # up to 5 min: OpenClaw >= 2026.10 takes 85-150 s to become healthy
      state="$(docker inspect --format '{{if .State.Health}}{{.State.Health.Status}}{{end}}' "$cid" 2>/dev/null || true)"
      if [[ "$state" == healthy ]]; then ok=1; break; fi
      sleep 2
    done
    if [[ "$ok" -eq 1 ]]; then log "  gateway: healthy"; else err "gateway did not become healthy. Inspect: scripts/stack logs $SERVICE"; exit 1; fi
  fi
  log "Done."
  exit 0
fi

# ---- 4. apply: recreate the gateway so it loads secrets.env -----------------
command -v "$COMPOSE" >/dev/null 2>&1 || { err "$COMPOSE not found on PATH"; exit 1; }
log ""
log "Applying to the bot (recreating $SERVICE)…"
$COMPOSE up -d "$SERVICE" >/dev/null

# ---- 5. wait for health + surface Telegram auth signal ----------------------
log "Waiting for gateway health…"
ok=0
for _ in $(seq 1 150); do   # up to 5 min: OpenClaw >= 2026.10 takes 85-150 s to become healthy
  if curl -fsS --max-time 3 "$HEALTH_URL" >/dev/null 2>&1; then ok=1; break; fi
  sleep 2
done
if [[ "$ok" -eq 1 ]]; then
  log "  gateway: healthy (/healthz OK)"
else
  err "gateway did not become healthy. Inspect: $COMPOSE logs $SERVICE"
  exit 1
fi

sleep 3
tg="$($COMPOSE logs --tail 200 "$SERVICE" 2>&1 \
        | sed -E 's/\x1b\[[0-9;]*m//g' \
        | grep -iE 'telegram|getme|unauthorized|401|channel.*(connect|ready)' \
        | tail -4 || true)"
log ""
log "Recent Telegram-related log lines (no secrets shown):"
if [[ -n "$tg" ]]; then printf '%s\n' "$tg" | sed 's/^/  /'; else log "  (none yet)"; fi

log ""
log "Done. DM your bot to verify a reply. It is owner-locked to the Telegram ID"
log "in openclaw/openclaw.json (channels.telegram.allowFrom)."
