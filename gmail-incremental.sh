#!/usr/bin/env bash
# SPDX-License-Identifier: AGPL-3.0-only
# Daily FORWARD Gmail sync + incremental graph feed — the Gmail analogue of
# feeder-incremental.sh (Telegram).
#
# WHY THIS EXISTS: run-backfill.sh (gmail-backfill.service) only walks history
# BACKWARD via the per-account checkpoint. It was stuck in old years and never
# reached recent mail, so the vault + graph silently fell ~2.5 weeks behind
# (the reason the bot couldn't answer questions about recent email). This job
# pulls the RECENT window forward every day and feeds it into the graph, exactly
# like telegram-incremental keeps Telegram current.
#
# flock = never overlap a still-running pass. Each step self-bounds with `timeout`
# so the systemd unit can run with TimeoutStartSec=infinity.
set -u
export PATH=/usr/local/bin:/usr/bin:/bin:$PATH
cd "$(dirname "$(readlink -f "${BASH_SOURCE[0]}")")" || exit 1
. config/instance_settings.sh || exit 1
. scripts/feeder-guard.sh || exit 1

G="${DATA_DIR:?set DATA_DIR in config/instance.env}/gmail"
LOG="$G/incremental.log"
mkdir -p "$G"

mapfile -t ACCOUNTS < <(instance_list GMAIL_ACCOUNTS | cut -d= -f1)   # sync order = settings order
# Overlap window. gmail_backup.py checkpoints processed thread-ids, so re-fetching
# a few already-seen days is free and safe; the window only bounds the API scan.
WINDOW="${GMAIL_SYNC_WINDOW:-newer_than:4d}"
# MUST match the backfill shard count. Shard assignment is md5(email)%N, and each
# shard i owns its own day-key watermark file gmail-feeder-state-shard-i.json.
# Changing N reassigns correspondents and desyncs every watermark -> keep at 8.
N="${GMAIL_FEED_SHARDS:-8}"
PASS_EPISODES="${GMAIL_PASS_EPISODES:-100}"   # a shard's share of the memory-import cap (only when a dollar cap applies)

exec 9>./.gmail-incremental.lock
flock -n 9 || { echo "[$(date '+%F %T')] previous gmail-incremental still running; skipping" >> "$LOG"; exit 0; }
feed_result_start thread

echo "[$(date '+%F %T')] gmail-incremental START (window=$WINDOW, shards=$N)" >> "$LOG"

# 1) Forward-sync recent mail into the vault. Fast: --query bounds the scan to the
#    window; the per-account checkpoint skips already-imported threads. secrets.env
#    (GOOGLE_REFRESH_TOKEN_*) is loaded by gmail_backup.py itself — no env_file here.
#    The owner can pause it in the apps (Memory ▸ Gmail ▸ Backup; scripts/sources.py).
source_on backup gmail || { echo "[$(date '+%F %T')] sync skipped: $SOURCE_OFF_WHY" >> "$LOG"; ACCOUNTS=(); }
# A loop round (FEEDER_LOOP_ROUND: the backlog's next round right after the last) feeds only: the sync ran minutes ago.
[ -z "${FEEDER_LOOP_ROUND:-}" ] || ACCOUNTS=()
for acct in "${ACCOUNTS[@]}"; do
  echo "[$(date '+%F %T')] sync $acct ($WINDOW)" >> "$LOG"
  timeout 3600 python3 gmail-importer/gmail_backup.py --account "$acct" --query "$WINDOW" >> "$LOG" 2>&1 \
    || echo "[$(date '+%F %T')]   $acct sync exited non-zero (resumes next run)" >> "$LOG"
done

# 2) Feed the new mail into the graph. Day-key watermark -> only days not already
#    in the graph are ingested; fully resumable. N disjoint shards, run to completion.
LLM_ENV=(-e FEEDER_LLM_PROVIDER="${GRAPH_LLM_PROVIDER:?set GRAPH_LLM_PROVIDER in config/instance.env}" -e FEEDER_LLM_MODEL="${GRAPH_LLM_MODEL:-}"
         -e FEEDER_LLM_BASE_URL="${GRAPH_LLM_BASE_URL:-}")

echo "[$(date '+%F %T')] feed -> graph ($N shards)" >> "$LOG"
pids=() grants=()
for i in $(seq 0 $((N-1))); do
  if ! source_on memory gmail; then      # paused in the apps (Memory ▸ Gmail), or waiting for a higher priority
    echo "[$(date '+%F %T')]   shard $i: $SOURCE_OFF_WHY" >> "$LOG"; grants[i]=0; continue
  fi
  # each shard's share of the memory-import cap (API keys only; "all" otherwise: feeder-guard.sh import_reserve)
  import_reserve gmail "$PASS_EPISODES"
  grants[i]=$IMPORT_GRANT
  [ "$IMPORT_GRANT" != 0 ] || { echo "[$(date '+%F %T')]   shard $i: the memory-import cap is reached" >> "$LOG"; continue; }
  max=(); [ "$IMPORT_GRANT" = all ] || max=(--max-episodes "$IMPORT_GRANT")
  timeout 5400 docker-compose --profile feeder run --rm --no-deps \
    "${LLM_ENV[@]}" \
    -e GMAIL_STATE_FILE=/state/gmail-feeder-state-shard-${i}.json \
    gmail-feeder --all-accounts --shard ${i}/${N} ${max[@]+"${max[@]}"} \
    >"$G/feed-shard-${i}.log" 2>&1 </dev/null &
  # Keep the eight independent watermarks. The shared gateway has only two
  # inference slots and one shard can fill both with a single graph write.
  if [ "$GRAPH_LLM_PROVIDER" = gateway ]; then
    wait "$!" || echo "[$(date '+%F %T')] shard $i exited non-zero" >> "$LOG"
  else
    pids+=($!)
  fi
  sleep 2   # stagger sink inits so N schema-create calls don't hit the graph at once
done
[ "${#pids[@]}" = 0 ] || wait "${pids[@]}"
for i in $(seq 0 $((N-1))); do
  [ "${grants[i]}" = 0 ] || import_settle gmail "$G/feed-shard-${i}.log" "${grants[i]}"
done

# Reap any container a killed `timeout` may have orphaned.
docker ps -q --filter name=gmail-feeder-run | xargs -r docker stop -t 5 >/dev/null 2>&1 || true

sent=0 fed=()
for i in $(seq 0 $((N-1))); do
  [ "${grants[i]}" = 0 ] || fed+=("$G/feed-shard-${i}.log")
  [ "${grants[i]}" = 0 ] || sent=$(( sent + $(feeder_sent "$G/feed-shard-${i}.log" | sed 's/^$/0/') ))
done
echo "[$(date '+%F %T')] gmail-incremental END: $sent episode(s) sent by the shards" >> "$LOG"
# Nonstop while there is backlog: the next round starts now, or as soon as the cap allows (feeder-guard.sh).
log() { echo "[$(date '+%F %T')] $*" >> "$LOG"; }
if feeder_again gmail "$sent"; then log "more to send: the next round starts now"; feeder_loop_exec "$@"; fi
[ -z "$FEEDER_AGAIN_WHY" ] || log "no next round: $FEEDER_AGAIN_WHY"
if feed_all_failed ${fed[@]+"${fed[@]}"}; then log "$FEED_ALL_FAILED"; echo "$FEED_ALL_FAILED"; exit 1; fi
exit 0
