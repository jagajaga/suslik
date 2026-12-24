#!/usr/bin/env bash
# SPDX-License-Identifier: AGPL-3.0-only
# Daily: WhatsApp (the vault notes whatsapp-import renders at ~16:35) -> Graphiti, via the whatsapp-feeder
# service (graphiti-feeder/whatsapp_feeder.py). Same extraction model as the Telegram incremental.
#
# Lanes: WA_LANES (default 3) feeders run side by side, alongside the Telegram and maps feeders: each source
# writes only its own namespaces (wa_<phone> / wachat_<id> here), and within WhatsApp a chat is fed only under
# a lock on its namespace, its watermark re-read under it and merged back key by key (feeder.py "lanes").
# Every pass takes one of the host-wide feeder slots and waits for free memory first (scripts/feeder-guard.sh),
# and none starts while the Gmail or meetings feeder runs. One run at a time (./.whatsapp-graph.lock).
# The run stops at WA_GRAPH_STOP_AT (default 16:00, before the 16:30 import; a pass stops between days by then) and
# the timer starts the next at 17:15, after it: a backfill runs in daily windows, newest month first.
# Cost: WA_GRAPH_DAILY_MAX_COST (USD) per daily run for ALL lanes together. A lane reserves a pass's budget
# before the pass and settles it with what the pass reported (scripts/feeder_budget.py,
# data/whatsapp-graph/spent.json), so spent + reserved never passes the cap. Only for a paid API: with
# GRAPH_LLM_PROVIDER=claude-subscription there is no dollar cap and no --max-cost; the feeders' share of the
# week and the 0.95 hard stop (feeder_cap_paused, graphiti-feeder/subscription_cap.py) are the only limits.
# On an API key each pass also takes its episodes from the owner's memory-import cap first (import_reserve,
# scripts/memory_import.py).
# Nonstop: after a round, the next starts at once while WhatsApp has history left and the cap allows (outside
# STOP_AT-RESUME_AT); while the cap or a 429 holds, this run waits and goes on the moment it allows
# (feeder-guard.sh feeder_again). Compose: scripts/stack, whose stack/compose.yml has the whatsapp-feeder (a bare
# docker-compose read a docker-compose.yml left on the host from before it: 2026-11-26 to 12-02 every pass failed).
# Log: whatsapp-graph.log (same shape as incremental.log; scripts/healthcheck.py reads it).
set -u
export PATH=/usr/local/bin:/usr/bin:/bin:$PATH
cd "$(dirname "$(readlink -f "${BASH_SOURCE[0]}")")" || exit 1
. config/instance_settings.sh || exit 1
LOG=whatsapp-graph.log
log() { echo "[$(date '+%F %T')] $*" >> "$LOG"; }

WA_DATA="${WHATSAPP_DATA_DIR:-whatsapp-importer/data}"
META=data/whatsapp-graph/meta.json
PASS_EPISODES="${WA_GRAPH_PASS_EPISODES:-60}"        # ~30-60 min per pass at the observed 1-2 episodes/min
DAILY_MAX_COST="${WA_GRAPH_DAILY_MAX_COST:-10}"      # USD per day; at ~$0.02/episode = 500 episodes
STOP_AT="${WA_GRAPH_STOP_AT:-16:00}"
RESUME_AT="${WA_GRAPH_RESUME_AT:-17:15}"           # the daily run after the import (config/jobs.toml)
LLM_PROVIDER="${GRAPH_LLM_PROVIDER:?set GRAPH_LLM_PROVIDER in config/instance.env}"
LLM_MODEL="${GRAPH_LLM_MODEL:-}"
LLM_BASE_URL="${GRAPH_LLM_BASE_URL:-}"
LANES="${WA_LANES:-3}"
PER_EP="${FEEDER_COST_PER_EPISODE:-0.02}"
LEDGER=data/whatsapp-graph/spent.json
PROJECT=$(sed -n 's/^COMPOSE_PROJECT_NAME=//p' .env 2>/dev/null | tail -1)
PROJECT="${PROJECT:-$(basename "$PWD")}"
. scripts/feeder-guard.sh || exit 1

# The next STOP_AT after now (today's if still ahead, else tomorrow's).
deadline=$(date -d "today $STOP_AT" +%s)
[ "$(date +%s)" -lt "$deadline" ] || deadline=$(date -d "tomorrow $STOP_AT" +%s)

source_on memory whatsapp || { log "whatsapp-graph skipping: $SOURCE_OFF_WHY"; exit 0; }

exec 9>./.whatsapp-graph.lock
flock -n 9 || { log "whatsapp-graph: another run is still going; skipping"; exit 0; }
feed_result_start conversation
log "whatsapp-graph START ($LANES lane(s))"

# Group sizes + phone -> person (host side: the importer's backup and the people registry stay off containers).
# Wait for a running import to finish rendering first.
exec 8>>"$WA_DATA/.daily.lock"
flock -w 7200 8 || log "WhatsApp import still running after 2h; using the notes as they are"
stores=()
for db in "$WA_DATA"/backups/*-decrypted/Databases/msgstore.db; do
  [ ! -f "$db" ] || stores+=(--msgstore "$db")
done
nice -n 19 python3 graphiti-feeder/whatsapp_feeder.py --write-meta "$META" \
  "${stores[@]}" \
  --people-db "${OPENCLAW_CONFIG_DIR:-${OPENCLAW_DIR:-openclaw}}/people-registry/people.db" --roster "$(python3 config/instance_settings.py roster .)" >> "$LOG" 2>&1 \
  || { log "whatsapp-graph meta FAILED (keeping the previous $META)"; [ -s "$META" ] || { log "whatsapp-graph END"; exit 1; }; }
exec 8>&-

WINDOW=$(date +%F)                     # the daily cap belongs to the run that starts today
WANT=$(python3 -c "print(round($PASS_EPISODES * $PER_EP, 2))")
# The passes' output, where scripts/memory_import.py live counts what is being sent (the apps' live import view)
mkdir -p data/memory-import/live
RUN_DIR=$(mktemp -d "$PWD/data/memory-import/live/whatsapp.XXXXXX")
CAPPED=0; feeder_dollar_capped "$LLM_PROVIDER" && CAPPED=1
budget() { nice -n 10 python3 scripts/feeder_budget.py "$1" --ledger "$LEDGER" --window "$WINDOW" "${@:2}"; }

lane() {
  local i=$1 pass rc grant cost done_line cost_args out="$RUN_DIR/lane$1.out" cname="${PROJECT}-whatsapp-feeder-run-lane$1"
  shift
  for pass in $(seq 1 48); do
    if ! source_on memory whatsapp; then log "lane $i stop: $SOURCE_OFF_WHY"; break; fi
    source_since whatsapp
    [ "$(date +%s)" -lt "$deadline" ] || { log "lane $i stop: $STOP_AT reached (resumes on the next run)"; break; }
    if feeder_cap_paused "$LLM_PROVIDER"; then log "lane $i stop: $FEEDER_CAP_WHY"; break; fi
    import_reserve whatsapp "$PASS_EPISODES"
    [ "$IMPORT_GRANT" != 0 ] || { log "lane $i stop: the memory-import cap is reached (resumes when it allows)"; break; }
    eps=$PASS_EPISODES; [ "$IMPORT_GRANT" = all ] || eps=$IMPORT_GRANT
    if [ "$CAPPED" = 1 ]; then
      grant=$(budget reserve --cap "$DAILY_MAX_COST" --want "$WANT") || grant=0
      python3 -c "import sys; sys.exit(0 if float('$grant') >= 0.02 else 1)" \
        || { log "lane $i stop: daily cost guard \$$DAILY_MAX_COST reached"; import_settle whatsapp - "$IMPORT_GRANT"; break; }
      cost_args=(--max-cost "$grant")
    else
      cost_args=()                       # the subscription: no dollar cap (its share cap is checked above)
    fi
    # Rather not alongside those feeders, but not for long: Gmail now goes on round after round while it has a
    # backlog, so waiting an hour per pass would hold WhatsApp back for days. The resource check below keeps the
    # host safe either way.
    for other in .gmail-incremental.lock .meetings-incremental.lock; do
      [ -e "$other" ] && flock -w "${WA_ALONGSIDE_WAIT_S:-300}" "$other" true
    done
    if ! feeder_wait_resources 3600 || ! feeder_slot_acquire 21600; then
      log "lane $i: host busy or no feeder slot (${FEEDER_RESOURCES_WHY:-slots}); resumes on the next run"
      [ "$CAPPED" = 1 ] && budget settle --reserved "$grant" --spent 0 >/dev/null
      import_settle whatsapp - "$IMPORT_GRANT"
      break
    fi
    docker rm -f "$cname" >/dev/null 2>&1 || true
    timeout 5400 scripts/stack --profile feeder run --rm --no-deps --name "$cname" \
      -e FEEDER_LLM_PROVIDER="$LLM_PROVIDER" -e FEEDER_LLM_MODEL="$LLM_MODEL" -e FEEDER_LLM_BASE_URL="$LLM_BASE_URL" \
      -e FEEDER_LANE="$i/$LANES" -e FEEDER_STOP_AT="$deadline" \
      whatsapp-feeder --all --max-episodes "$eps" ${cost_args[@]+"${cost_args[@]}"} ${SOURCE_SINCE_ARGS[@]+"${SOURCE_SINCE_ARGS[@]}"} "$@" >"$out" 2>&1 </dev/null
    rc=$?
    docker stop -t 5 "$cname" >/dev/null 2>&1 || true
    feeder_slot_release
    ( flock 7; cat "$out" >> "$LOG" ) 7>./.whatsapp-graph-log.lock
    done_line=$(grep -E '^(done|aborted):' "$out" | tail -1)
    log "lane $i pass $pass rc=$rc: $done_line"
    cost=$(sed -nE 's/^done: .*estimated \$([0-9.]+).*/\1/p' "$out" | tail -1)
    [ "$CAPPED" = 1 ] && budget settle --reserved "$grant" --spent "$cost" >/dev/null   # no cost line: the whole grant counts
    import_settle whatsapp "$out" "$IMPORT_GRANT"
    [ "$rc" = 0 ] || { log "lane $i: pass failed (rc=$rc); resumes on the next run"; break; }
    # A pass the cap did not stop sent everything there was for this lane (a pass of only low-content days
    # sends 0 and is not the end). Chats another lane held are that lane's: it goes on until it is done.
    grep -qE "^done: .*more to send" "$out" || { log "lane $i caught up"; break; }
  done
}

for i in $(seq 1 "$LANES"); do
  lane "$i" "$@" &
  sleep 20                               # stagger the lanes' scans
done
wait
# What is still to send, for the memory import's status: memory-import.sh cannot count it (the scheduler's stack has
# no whatsapp-feeder: it runs here, on the host). A dry run sends nothing; its output is not a pass's (.txt, not .out).
source_since whatsapp
timeout 1800 scripts/stack --profile feeder run --rm --no-deps whatsapp-feeder --all --dry-run \
  ${SOURCE_SINCE_ARGS[@]+"${SOURCE_SINCE_ARGS[@]}"} >"$RUN_DIR/count.txt" 2>&1 </dev/null
n=$(sed -nE 's/^done: ([0-9]+) episode\(s\) \(dry-run\).*/\1/p' "$RUN_DIR/count.txt" | tail -1)
g=$(sed -nE 's/^already: ([0-9]+) episode\(s\) in the graph.*/\1/p' "$RUN_DIR/count.txt" | tail -1)
if [ -n "$n" ]; then
  python3 scripts/memory_import.py backlog --source whatsapp --episodes "$n" ${g:+--in-graph "$g"} >/dev/null 2>>"$LOG" \
    && log "whatsapp: $n episode(s) to send, ${g:-?} in the graph"
fi
sent=$(feeder_sent "$RUN_DIR"/lane*.out)
failed=""; ! feed_all_failed "$RUN_DIR"/lane*.out || failed=1
rm -rf "$RUN_DIR"
docker ps -q --filter name=whatsapp-feeder-run | xargs -r docker stop -t 5 >/dev/null 2>&1 || true
if [ "$CAPPED" = 1 ]; then
  spent=$(python3 -c "import json
try: d = json.load(open('$LEDGER'))
except Exception: d = {}
print(d.get('spent', 0) if d.get('window') == '$WINDOW' else 0)")
  log "whatsapp-graph END (spent ~\$$spent)"
else
  log "whatsapp-graph END (claude subscription: no dollar cap)"
fi
# Nonstop while there is backlog: the next round starts now, or as soon as the cap allows (feeder-guard.sh), except
# from STOP_AT until RESUME_AT, while the daily import rewrites the notes; the 17:15 run goes on from there.
hm=$(date +%H%M) quiet_from=$(printf '%s' "$STOP_AT" | tr -d :) quiet_to=$(printf '%s' "$RESUME_AT" | tr -d :)
if [ "$hm" -ge "$quiet_from" ] && [ "$hm" -lt "$quiet_to" ]; then
  log "no next round now: the daily import's time ($STOP_AT-$RESUME_AT); the $RESUME_AT run goes on"
elif feeder_again whatsapp "$sent"; then
  log "more to send: the next round starts now"
  feeder_loop_exec "$@"
fi
[ -z "$FEEDER_AGAIN_WHY" ] || log "no next round: $FEEDER_AGAIN_WHY"
[ -z "$failed" ] || { log "$FEED_ALL_FAILED"; echo "$FEED_ALL_FAILED"; exit 1; }
exit 0
