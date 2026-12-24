# SPDX-License-Identifier: AGPL-3.0-only
# shellcheck shell=bash disable=SC2034  # sourced: FEEDER_SLOT (the slot taken) is for the caller
# Sourced by the graph feeders' wrappers (feeder-incremental.sh, whatsapp-graph-incremental.sh,
# maps-graph-incremental.sh). Several feeders may write the graph at once, each on its own namespaces; this
# keeps the host safe while they do:
#
#   feeder_slot_acquire [max_wait_s]  take one of FEEDER_MAX_CONCURRENT host-wide slots (default 6), waiting
#                                     for one to free up; 1 if none did in time. The slot is a flock on
#                                     .feeder-slots/slot-N.lock, inherited by the docker-compose child, so it
#                                     is held until that pass ends even if the wrapper dies.
#   feeder_slot_release               give it back.
#   feeder_resources_ok               0 when the host can take one more feeder: MemAvailable at least
#                                     FEEDER_MIN_AVAIL_MB (default 3072, or a quarter of MemTotal when less), swap-in below FEEDER_MAX_SWAPIN_KBS
#                                     (default 2048 KiB/s over 2 s), memory pressure (PSI "some", last 60 s)
#                                     below FEEDER_MAX_MEM_PSI % (default 25) and the 1-min load below
#                                     FEEDER_MAX_LOAD (default 2 x CPUs); else 1, with the reason in
#                                     $FEEDER_RESOURCES_WHY. (2026-11-19: another job's burst evicted the page
#                                     cache while MemAvailable still looked fine; PSI saw it.)
#   feeder_wait_resources [max_wait_s] wait (re-checking every 30 s) until feeder_resources_ok; 1 on time-out.
#   feeder_cap_paused                 0 while the Claude subscription cap holds the feeders (only with
#                                     GRAPH_LLM_PROVIDER=claude-subscription; graphiti-feeder/subscription_cap.py),
#                                     with its one-line reason and resume time in $FEEDER_CAP_WHY; else 1. A lane
#                                     starts no pass while it holds: the pause lasts until the weekly reset.
#   feeder_dollar_capped [provider]   0 when the daily USD caps (WA_GRAPH_DAILY_MAX_COST, MAPS_GRAPH_DAILY_MAX_COST)
#                                     apply: a paid API (openai, deepseek, anthropic with a key). 1 with
#                                     claude-subscription: nothing there is billed per episode, so the feeders'
#                                     share of the week and the 0.95 hard stop (feeder_cap_paused) are the only
#                                     limits. (2026-11-25: the $40 guard, still charging $0.02/episode, stopped
#                                     the WhatsApp lanes at a 0.09 share.)
#   import_reserve SOURCE WANT        how many episodes this pass may send under the owner's memory-import cap
#                                     (MEMORY_IMPORT_CAP and AI_MONTHLY_LIMIT_USD, scripts/memory_import.py), in
#                                     $IMPORT_GRANT: "all" when no dollar cap applies (a subscription, which its own
#                                     cap stops, or no cap at all), 0 when the cap is reached for now. Pass the number
#                                     on as --max-episodes; "all" adds nothing.
#   import_settle SOURCE OUT GRANT    book a pass: the episodes its output's `done:` line says it sent (the whole
#                                     grant when it has none; OUT "-" = no pass ran, nothing sent) go to the import's
#                                     ledger and progress (GET /api/v1/memory-import).
#   source_on KIND SOURCE             0 unless the owner switched the source's memory feeding or backup off in the
#                                     apps (Memory ▸ the source; scripts/sources.py), or a source of a higher
#                                     priority still has history to import; 1 with the reason in $SOURCE_OFF_WHY.
#                                     KIND: memory | backup. A broken settings file does not stop anything.
#   feeder_sent FILE...               the episodes the passes' outputs say they sent, added up ("" when none says)
#   feeder_again SOURCE SENT          after a round that sent SENT episodes: 0 when the next round should start now
#                                     (scripts/memory_import.py next: work left and the cap allows), after a pause of
#                                     FEEDER_AGAIN_PAUSE_S (30). While the subscription cap, a 429 or the owner's
#                                     dollar cap holds, it waits, re-asking every FEEDER_WAIT_POLL_S (300), so the
#                                     loop goes on the moment the cap allows (or the owner raises it). 1 when the
#                                     loop ends (caught up, the round sent nothing, switched off), the reason in
#                                     $FEEDER_AGAIN_WHY. The caller holds its own lock throughout, so no second run
#                                     starts meanwhile; its fixed times then only find it running. While it waits,
#                                     $SUSLIK_JOB_PAUSED (the scheduler names it) holds {"until", "why"}, so the
#                                     job reads "paused until <time>", not "running" (scripts/job_view.py).
#   feeder_loop_exec ARGS...          start the calling script again in place (same process, so the scheduler or
#                                     systemd still sees one run), with FEEDER_LOOP_ROUND=1
#   source_since SOURCE               the start date the owner set for a source ("Remember from"), in $SOURCE_SINCE
#                                     as --since arguments for the feeder ($SOURCE_SINCE_ARGS; empty: everything).
#
# Paths are relative to the repo dir (the wrappers cd there). FEEDER_PROC (default /proc) is for tests.

FEEDER_SLOT_FD=""
FEEDER_SLOT=""
# The script that sourced this one (they cd to their own directory first), for feeder_loop_exec.
FEEDER_SELF=$(readlink -f "$0" 2>/dev/null || printf '%s' "$0")

feeder_slot_acquire() {
  local max="${FEEDER_MAX_CONCURRENT:-6}" wait_s="${1:-86400}" i fd deadline
  deadline=$(( $(date +%s) + wait_s ))
  mkdir -p .feeder-slots
  while :; do
    for i in $(seq 1 "$max"); do
      exec {fd}>".feeder-slots/slot-$i.lock"
      if flock -n "$fd"; then
        FEEDER_SLOT_FD=$fd
        FEEDER_SLOT=$i
        return 0
      fi
      exec {fd}>&-
    done
    [ "$(date +%s)" -lt "$deadline" ] || return 1
    sleep "${FEEDER_SLOT_POLL_S:-20}"
  done
}

feeder_slot_release() {
  if [ -n "$FEEDER_SLOT_FD" ]; then
    exec {FEEDER_SLOT_FD}>&-
  fi
  FEEDER_SLOT_FD=""
  FEEDER_SLOT=""
}

feeder_resources_ok() {
  local proc="${FEEDER_PROC:-/proc}" avail_mb min_mb swap1 swap2 swapin_kbs load max_load psi
  avail_mb=$(awk '/^MemAvailable:/ {print int($2 / 1024)}' "$proc/meminfo")
  # what must stay free: FEEDER_MIN_AVAIL_MB, else 3 GB, or a quarter of the machine when that is less. A 4 GB
  # server runs the whole stack with about 1.2 GB free: 3 GB would hold every feeder back for ever there.
  min_mb="${FEEDER_MIN_AVAIL_MB:-$(awk '/^MemTotal:/ { q = int($2 / 4096); print (q > 0 && q < 3072) ? q : 3072 }' "$proc/meminfo")}"
  min_mb="${min_mb:-3072}"
  swap1=$(awk '/^pswpin / {print $2}' "$proc/vmstat")
  sleep "${FEEDER_SWAP_SAMPLE_S:-2}"
  swap2=$(awk '/^pswpin / {print $2}' "$proc/vmstat")
  swapin_kbs=$(awk -v a="${swap1:-0}" -v b="${swap2:-0}" -v s="${FEEDER_SWAP_SAMPLE_S:-2}" \
    'BEGIN { print int((b - a) * 4 / (s > 0 ? s : 1)) }')                       # 4 KiB pages
  load=$(awk '{print int($1)}' "$proc/loadavg")
  psi=$(awk '/^some/ { for (i = 2; i <= NF; i++) if ($i ~ /^avg60=/) { sub("avg60=", "", $i); print int($i) } }' \
    "$proc/pressure/memory" 2>/dev/null)
  max_load="${FEEDER_MAX_LOAD:-$(( $(nproc 2>/dev/null || echo 4) * 2 ))}"
  FEEDER_RESOURCES_WHY=""
  if [ "${avail_mb:-0}" -lt "$min_mb" ]; then
    FEEDER_RESOURCES_WHY="only ${avail_mb} MB available (need ${min_mb})"
  elif [ "$swapin_kbs" -ge "${FEEDER_MAX_SWAPIN_KBS:-2048}" ]; then
    FEEDER_RESOURCES_WHY="swapping in ${swapin_kbs} KiB/s"
  elif [ "${psi:-0}" -ge "${FEEDER_MAX_MEM_PSI:-25}" ]; then
    FEEDER_RESOURCES_WHY="memory pressure ${psi}% (limit ${FEEDER_MAX_MEM_PSI:-25}%)"
  elif [ "${load:-0}" -ge "$max_load" ]; then
    FEEDER_RESOURCES_WHY="load ${load} (limit ${max_load})"
  fi
  [ -z "$FEEDER_RESOURCES_WHY" ]
}

feeder_wait_resources() {
  local deadline=$(( $(date +%s) + ${1:-86400} ))
  until feeder_resources_ok; do
    [ "$(date +%s)" -lt "$deadline" ] || return 1
    sleep "${FEEDER_RESOURCES_POLL_S:-30}"
  done
}

feeder_cap_paused() {
  FEEDER_CAP_WHY=""
  local provider=${1:-${GRAPH_LLM_PROVIDER:-}} state=${SUBSCRIPTION_CAP_STATE:-data/graph-subcap/state.json}
  if [ "$provider" = gateway ] && [ "${GLOBAL_AI_MODE:-}" = codex ]; then
    state="$(dirname "$state")/codex.json"
  elif [ "$provider" != claude-subscription ]; then
    return 1
  fi
  FEEDER_CAP_WHY=$(python3 graphiti-feeder/subscription_cap.py status --state "$state" 2>&1)
  [ $? = 2 ]
}

feeder_dollar_capped() {
  local p="${1:-${GRAPH_LLM_PROVIDER:-openai}}"
  p=$(printf '%s' "$p" | tr '[:upper:]' '[:lower:]' | tr -d '[:space:]')
  [ "$p" != "claude-subscription" ] && ! { [ "$p" = gateway ] && [ "${GLOBAL_AI_MODE:-}" = codex ]; }
}

IMPORT_GRANT=""

import_reserve() {
  IMPORT_GRANT=$(python3 scripts/memory_import.py reserve --source "$1" --want-episodes "$2" 2>>"${LOG:-/dev/null}") \
    || IMPORT_GRANT=all                  # a broken ledger is not a reason to stop the feeders
  case "$IMPORT_GRANT" in all|0|[1-9]|[1-9]*[0-9]) ;; *) IMPORT_GRANT=all ;; esac
}

import_settle() {
  local sent granted="$3"
  [ "$2" = - ] && sent=0 || sent=$(sed -nE 's/^done: ([0-9]+) episode\(s\) ingested.*/\1/p; s/^aborted: stopped after ([0-9]+) ingested.*/\1/p' "$2" 2>/dev/null | tail -1)
  # the run's RESULT line counts it (feed_result_start); a pass that did not say how much makes the count unknown
  [ -n "${FEED_RESULT_FILE:-}" ] && echo "${sent:-?}" >> "$FEED_RESULT_FILE"
  [ "$granted" = all ] && granted=0
  python3 scripts/memory_import.py settle --source "$1" --reserved "${granted:-0}" --episodes "${sent:-}" \
    >/dev/null 2>>"${LOG:-/dev/null}" || true
}

# What a whole feeder run put into memory, as its last log line `RESULT <count> <unit>` (scripts/action_outcome.py:
# the apps' "Done 18:40 · added 12"): every pass it books with import_settle counts, across the rounds a run re-execs
# itself for (feeder_loop_exec keeps FEED_RESULT_FILE; exec skips the EXIT trap, so only the last round prints). No
# line when a pass did not say how much: an unknown count is never printed as a number.
#   feed_result_start UNIT    call once the run holds its lock (a run that skips prints nothing)
feed_result_start() {
  FEED_RESULT_UNIT="$1"
  if [ -z "${FEED_RESULT_FILE:-}" ] || [ ! -f "$FEED_RESULT_FILE" ]; then
    FEED_RESULT_FILE=$(mktemp /tmp/feed-result.XXXXXX) || { FEED_RESULT_FILE=""; return 0; }
    export FEED_RESULT_FILE
  fi
  trap feed_result_print EXIT
}

feed_result_print() {
  [ -n "${FEED_RESULT_FILE:-}" ] && [ -f "$FEED_RESULT_FILE" ] || return 0
  if ! grep -q '[^0-9]' "$FEED_RESULT_FILE"; then
    echo "RESULT $(awk '{ s += $1 } END { print s + 0 }' "$FEED_RESULT_FILE") ${FEED_RESULT_UNIT:-item}"
  fi
  rm -f "$FEED_RESULT_FILE"
}

SOURCE_OFF_WHY=""

source_on() {
  SOURCE_OFF_WHY=$(python3 scripts/sources.py allowed "$1" "$2" 2>/dev/null)
  [ $? != 1 ]
}

SOURCE_SINCE_ARGS=()

source_since() {
  local d
  d=$(python3 scripts/sources.py since "$1" 2>/dev/null) || d=""
  SOURCE_SINCE_ARGS=()
  case "$d" in [0-9][0-9][0-9][0-9]-[0-9][0-9]-[0-9][0-9]) SOURCE_SINCE_ARGS=(--since "$d") ;; esac
}

feeder_sent() {
  local f n total="" 
  for f in "$@"; do
    [ -f "$f" ] || continue
    n=$(sed -nE 's/^done: ([0-9]+) episode\(s\) ingested.*/\1/p; s/^aborted: stopped after ([0-9]+) ingested.*/\1/p' "$f" \
      2>/dev/null | tail -1)
    [ -n "$n" ] && total=$(( ${total:-0} + n ))
  done
  printf '%s' "$total"
}

FEEDER_AGAIN_WHY=""

# feed_all_failed OUTPUT...: these passes put nothing into memory and something they tried failed. Such a run ends
# non-zero: until 2026-12-24 two days of refused calls read "success" and nobody was told. An item the subscription
# cap held (CapPaused) is not a failure.
FEED_ALL_FAILED="nothing went into memory: every item failed"

feed_all_failed() {
  local f bad=1
  for f in "$@"; do
    [ -f "$f" ] || continue
    ! grep -qE '(^|[^0-9])[1-9][0-9]* (episode\(s\) )?ingested|ingested [1-9]' "$f" || return 1
    ! grep -vF CapPaused "$f" | grep -qE '^ *! (deferred|failed|skipped\(timeout\)) |^aborted:|exited non-zero' || bad=0
  done
  return $bad
}

# feeder_paused UNTIL WHY: say the run waits (SUSLIK_JOB_PAUSED); feeder_paused with no arguments: it goes on.
feeder_paused() {
  [ -n "${SUSLIK_JOB_PAUSED:-}" ] || return 0
  if [ $# = 0 ]; then rm -f "$SUSLIK_JOB_PAUSED"; return 0; fi
  python3 -c 'import json, sys; json.dump({"until": int(sys.argv[1]), "why": sys.argv[2]}, open(sys.argv[3] + ".tmp", "w"))' \
    "$1" "$2" "$SUSLIK_JOB_PAUSED" 2>/dev/null && mv -f "$SUSLIK_JOB_PAUSED.tmp" "$SUSLIK_JOB_PAUSED" || true
}

feeder_again() {
  local src=$1 sent=${2:-} d until wait_s
  while :; do
    # A sleeping loop may predate a global account change. Re-read billing on
    # every wake and let the next pass inherit the current installation settings.
    if [ -n "${SUSLIK_AI_DIR:-}" ] && [ -f "$SUSLIK_AI_DIR/selected-ai.json" ]; then
      unset GLOBAL_AI_MODE GRAPH_LLM_PROVIDER GRAPH_LLM_MODEL GRAPH_LLM_BASE_URL AI_PROVIDER
      unset INC_LLM_PROVIDER INC_LLM_MODEL INC_LLM_BASE_URL
    fi
    d=$(python3 scripts/memory_import.py next --source "$src" --sent "$sent" 2>>"${LOG:-/dev/null}") \
      || { FEEDER_AGAIN_WHY="the import's status could not be read"; feeder_paused; return 1; }
    case "$d" in
      continue)
        feeder_paused
        FEEDER_AGAIN_WHY=""
        sleep "${FEEDER_AGAIN_PAUSE_S:-30}"
        return 0 ;;
      "wait "*)
        d=${d#wait }; until=${d%% *}; FEEDER_AGAIN_WHY=${d#* }
        case "$until" in ''|*[!0-9]*) until=$(( $(date +%s) + 1800 )) ;; esac
        wait_s=$(( until - $(date +%s) ))
        [ "$wait_s" -ge 1 ] || wait_s=1
        [ "$wait_s" -le "${FEEDER_WAIT_POLL_S:-300}" ] || wait_s=${FEEDER_WAIT_POLL_S:-300}
        feeder_paused "$until" "$FEEDER_AGAIN_WHY"
        sleep "$wait_s"
        sent="" ;;                       # after a wait the last round's count says nothing: ask again
      *)
        feeder_paused
        FEEDER_AGAIN_WHY=${d#idle }
        return 1 ;;
    esac
  done
}

feeder_loop_exec() {
  export FEEDER_LOOP_ROUND=1
  exec "$FEEDER_SELF" "$@"
}
