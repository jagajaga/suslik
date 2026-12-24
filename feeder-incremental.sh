#!/usr/bin/env bash
# SPDX-License-Identifier: AGPL-3.0-only
# Daily incremental ingestion (runs only AFTER day-key mode is deployed). In day-key mode the feeder
# ingests only days not already in the graph, so this picks up BOTH new Telegram activity and any
# newly-uploaded old files — without re-doing or duplicating anything. flock = one run at a time; a hard
# timeout guards against a stuck pass (the per-episode SIGALRM/circuit-breaker still apply inside).
#
# Lanes: TG_LANES (default 3) feeders run side by side, each over ALL chats from a different starting point
# (feeder.py "lanes"). A chat is fed only under a lock on its namespace (tg_<id> / tgchat_<id>), and its
# watermark is re-read under that lock and merged back key by key, so two lanes never feed the same chat and
# never overwrite each other's progress. Every pass takes one of the host-wide feeder slots and waits for
# free memory first (scripts/feeder-guard.sh). TG_LANES=1 is the old one-feeder run.
# Log: incremental.log (each pass's output as a block, plus "lane N pass P rc=..." lines);
# the pass now running: data/memory-import/live/telegram.*/laneN.out.
# Accounts: the default Telegram account first, then each of TELEGRAM_ACCOUNTS (scripts/telegram_accounts.py;
# docs/modules/telegram.md, "Several accounts"), each with its own lanes over its own notes (Telegram/_<label>/ in
# the vault), its own watermark (/state/feeder-state-<label>.json) and episodes named after it (FEEDER_ACCOUNT).
# One account's failing passes do not stop the next account.
# Nonstop: after a round, the next starts at once while Telegram has history left and the cap allows; while the cap
# or a 429 holds, this run waits (holding its lock) and goes on the moment it allows (feeder-guard.sh feeder_again).
# The fixed times only look for new data once it is caught up.
# Cost: on an API key every pass first takes its budget from the owner's memory-import cap (MEMORY_IMPORT_CAP,
# AI_MONTHLY_LIMIT_USD: scripts/memory_import.py via feeder-guard.sh's import_reserve); a lane stops once it is
# reached, and the next run goes on. On the Claude subscription the subscription cap stops the lanes instead.
set -u
export PATH=/usr/local/bin:/usr/bin:/bin:$PATH
cd "$(dirname "$(readlink -f "${BASH_SOURCE[0]}")")" || exit 1
. config/instance_settings.sh || exit 1
. scripts/feeder-guard.sh || exit 1
LOG=incremental.log
log() { echo "[$(date '+%F %T')] $*" >> "$LOG"; }

# Extraction model for NEW content: the graph's (GRAPH_LLM_PROVIDER / GRAPH_LLM_MODEL / GRAPH_LLM_BASE_URL in
# config/instance.env), e.g. an OpenAI-compatible API, or claude-subscription (the owner's
# Claude subscription, capped at the feeders' share of the week: graphiti-feeder/subscription_cap.py). Embeddings:
# the stack's embedder. Override INC_LLM_* to switch for one run.
INC_SERVICE="${INC_SERVICE:-graphiti-feeder}"
INC_PROFILE="${INC_PROFILE:-feeder}"
INC_LLM_PROVIDER="${INC_LLM_PROVIDER:-${GRAPH_LLM_PROVIDER:?set GRAPH_LLM_PROVIDER in config/instance.env}}"   # claude-subscription: capped (subscription_cap.py)
INC_LLM_MODEL="${INC_LLM_MODEL:-${GRAPH_LLM_MODEL:-}}"
INC_LLM_BASE_URL="${INC_LLM_BASE_URL:-${GRAPH_LLM_BASE_URL:-}}"
LANES="${TG_LANES:-3}"
PASS_S="${TG_PASS_S:-7200}"
PASS_EPISODES="${TG_PASS_EPISODES:-100}"   # a pass's share of the memory-import cap (only when a dollar cap applies)      # a pass is capped at 2 h; it stops by itself between days 10 min before
PROJECT=$(sed -n 's/^COMPOSE_PROJECT_NAME=//p' .env 2>/dev/null | tail -1)
PROJECT="${PROJECT:-$(basename "$PWD")}"

# Only in day-key mode (FEEDER_WATERMARK_MODE=daykey, from the settings or the stack's .env, which is what the
# feeder's container gets): in the other mode a pass would send days that are in the graph already.
MODE="${FEEDER_WATERMARK_MODE:-$(sed -n 's/^FEEDER_WATERMARK_MODE=//p' .env 2>/dev/null | tail -1)}"
if [ "$MODE" != daykey ]; then
  why="Telegram is not fed: FEEDER_WATERMARK_MODE is not daykey"
  log "$why"; echo "$why"; exit 1
fi

source_on memory telegram || { log "skipping: $SOURCE_OFF_WHY"; exit 0; }

exec 9>./.incremental.lock
flock -n 9 || { log "previous incremental still running; skipping"; exit 0; }
feed_result_start conversation

log "incremental start ($LANES lane(s))"
# The passes' output, where scripts/memory_import.py live counts what is being sent (the apps' live import view)
mkdir -p data/memory-import/live
RUN_DIR=$(mktemp -d "$PWD/data/memory-import/live/telegram.XXXXXX")
# Leftovers of an earlier run (it held this lock, so none of its passes is still wanted).
docker ps -q --filter name=graphiti-feeder-run | xargs -r docker stop -t 5 >/dev/null 2>&1 || true
# One-shot repair (requested by writing a YYYY-MM-DD into .seed-upto): days ingested while they were still
# going (day-key before the per-day newest time existed) get the graph's newest message time, so the passes
# below send the rest of each day as "(cont.)" episodes. Before the lanes start: it rewrites the feeder state.
if [ -s .seed-upto ]; then
  timeout 1800 docker-compose --profile "$INC_PROFILE" run --rm --no-deps \
    -e FEEDER_GROUNDED=1 \
    "$INC_SERVICE" --seed-upto "$(head -c 10 .seed-upto)" >"$RUN_DIR/seed.out" 2>&1 && rm -f .seed-upto
  cat "$RUN_DIR/seed.out" >> "$LOG"
fi

# One lane of one account: passes until a pass sends nothing (what is left is then being fed by another lane,
# which keeps going until it too finds nothing). Hard cap of 12 passes (~24 h).
lane() {
  local i=$1 account=$2 pass rc done_line out cname acct=()
  if [ "$account" = main ]; then
    out="$RUN_DIR/lane$i.out" cname="${PROJECT}-graphiti-feeder-run-tg-lane$i"
  else
    out="$RUN_DIR/$account-lane$i.out" cname="${PROJECT}-graphiti-feeder-run-tg-$account-lane$i"
    acct=(-e FEEDER_ACCOUNT="$account" -e TELEGRAM_DIR="/telegram/_$account"
          -e STATE_FILE="/state/feeder-state-$account.json")
  fi
  for pass in $(seq 1 12); do
    if ! source_on memory telegram; then log "lane $i stop: $SOURCE_OFF_WHY"; break; fi
    source_since telegram
    if feeder_cap_paused "$INC_LLM_PROVIDER"; then log "lane $i stop: $FEEDER_CAP_WHY"; break; fi
    import_reserve telegram "$PASS_EPISODES"
    [ "$IMPORT_GRANT" != 0 ] || { log "lane $i stop: the memory-import cap is reached (resumes when it allows)"; break; }
    max=(); [ "$IMPORT_GRANT" = all ] || max=(--max-episodes "$IMPORT_GRANT")
    if ! feeder_wait_resources 3600; then
      log "lane $i: host busy for 1 h ($FEEDER_RESOURCES_WHY); the next run resumes"; import_settle telegram - "$IMPORT_GRANT"; break
    fi
    if ! feeder_slot_acquire 21600; then
      log "lane $i: no feeder slot free for 6 h; the next run resumes"; import_settle telegram - "$IMPORT_GRANT"; break
    fi
    docker rm -f "$cname" >/dev/null 2>&1 || true
    timeout "$PASS_S" docker-compose --profile "$INC_PROFILE" run --rm --no-deps --name "$cname" \
      -e FEEDER_LLM_PROVIDER="$INC_LLM_PROVIDER" -e FEEDER_LLM_MODEL="$INC_LLM_MODEL" \
      -e FEEDER_LLM_BASE_URL="$INC_LLM_BASE_URL" \
      -e FEEDER_GROUNDED=1 \
      -e FEEDER_LANE="$i/$LANES" -e FEEDER_STOP_AT=$(( $(date +%s) + PASS_S - 600 )) ${acct[@]+"${acct[@]}"} \
      "$INC_SERVICE" --all ${max[@]+"${max[@]}"} ${SOURCE_SINCE_ARGS[@]+"${SOURCE_SINCE_ARGS[@]}"} >"$out" 2>&1 </dev/null
    rc=$?
    docker stop -t 5 "$cname" >/dev/null 2>&1 || true     # after a time-out the container outlives its client
    feeder_slot_release
    ( flock 7; cat "$out" >> "$LOG" ) 7>./.incremental-log.lock
    import_settle telegram "$out" "$IMPORT_GRANT"
    done_line=$(grep -E '^(done|aborted):' "$out" | tail -1)
    log "lane $i${acct[*]:+ ($account)} pass $pass rc=$rc: $done_line"
    if [ "$rc" = 0 ] && printf '%s' "$done_line" | grep -qE '^done: 0 episode' \
       && ! printf '%s' "$done_line" | grep -q 'stopped early'; then
      log "lane $i caught up"
      break
    fi
    [ "$rc" = 3 ] && sleep 300          # circuit breaker (API/graph outage): let it recover first
  done
}

accounts=$(python3 scripts/telegram_accounts.py 2>>"$LOG") || log "TELEGRAM_ACCOUNTS has labels that are not valid; left out"
while read -r account; do
  [ -n "$account" ] || continue
  [ "$account" = main ] || log "account $account"
  for i in $(seq 1 "$LANES"); do
    lane "$i" "$account" &
    sleep 20                            # stagger: the lanes' corpus scans and graph connections
  done
  wait
done <<<"${accounts:-main}"
all=1
for f in "$RUN_DIR"/*lane*.out; do grep -qE '^done: 0 episode' "$f" 2>/dev/null || all=0; done
[ "$all" = 1 ] && log "caught up"
sent=$(feeder_sent "$RUN_DIR"/*lane*.out)
failed=""; ! feed_all_failed "$RUN_DIR"/*lane*.out || failed=1
rm -rf "$RUN_DIR"
log "incremental end"
# Nonstop while there is backlog: the next round starts now, or as soon as the cap allows (feeder-guard.sh).
if feeder_again telegram "$sent"; then log "more to send: the next round starts now"; feeder_loop_exec "$@"; fi
[ -z "$FEEDER_AGAIN_WHY" ] || log "no next round: $FEEDER_AGAIN_WHY"
[ -z "$failed" ] || { log "$FEED_ALL_FAILED"; echo "$FEED_ALL_FAILED"; exit 1; }
exit 0
