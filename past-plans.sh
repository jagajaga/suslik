#!/usr/bin/env bash
# SPDX-License-Identifier: AGPL-3.0-only
# Hourly: sorts the past plans (facts dated ahead of when they were said, whose day has passed) into plans that are
# over (they end on their day) and lasting facts (not asked about again) (docs/MEMORY.md "Past plans"). Per round:
#   1. graph-tools/past_plans.py candidates in the graph-tools image (no AI): up to PAST_PLANS_PASS facts (400);
#   2. scripts/past_plans.py decide here: the graph's model answers over / lasting / unsure, checked;
#   3. graph-tools/past_plans.py apply: guarded writes (a fact the owner fixed meanwhile is left alone).
# Up to PAST_PLANS_ROUNDS rounds (5) a run, until no candidate is left. With the Claude subscription it counts toward
# the feeders' weekly share and stops, keeping what it wrote, when the cap pauses them. PAST_PLANS=0: off.
# The facts are private data: 0600 temporary files, removed at the end. Last line: `RESULT <n> fact`.
#
#   ./past-plans.sh
set -u
export PATH=/usr/local/bin:/usr/bin:/bin:$PATH
cd "$(dirname "$(readlink -f "${BASH_SOURCE[0]}")")" || exit 1
. config/instance_settings.sh || exit 1
LOG=past-plans.log
log() { echo "[$(date '+%F %T')] $*" >> "$LOG"; }
. scripts/feeder-guard.sh || exit 1
[ "${PAST_PLANS:-1}" != 0 ] || { log "past-plans: off (PAST_PLANS=0)"; exit 0; }
exec 9>./.past-plans.lock
flock -n 9 || { log "previous past-plans still running; skipping"; exit 0; }
umask 077
req=$(mktemp "${TMPDIR:-/tmp}/past-plans-req.XXXXXX") && cand=$(mktemp "${TMPDIR:-/tmp}/past-plans-cand.XXXXXX") \
  && dec=$(mktemp "${TMPDIR:-/tmp}/past-plans-dec.XXXXXX") || { log "past-plans: no temporary file"; exit 0; }
trap 'rm -f "$req" "$cand" "$dec"' EXIT
total=0
rounds="${PAST_PLANS_ROUNDS:-5}"
for round in $(seq 1 "$rounds"); do
  if feeder_cap_paused "${GRAPH_LLM_PROVIDER:-openai}"; then log "past-plans paused: $FEEDER_CAP_WHY"; break; fi
  log "past-plans round $round START"
  python3 scripts/past_plans.py request > "$req" 2>>"$LOG" || { log "past-plans: the state cannot be read"; break; }
  if ! timeout 900 docker-compose run --rm --no-deps -T graph-tools python past_plans.py candidates \
      < "$req" > "$cand" 2>>"$LOG"; then
    log "past-plans: the candidates step failed (the graph is not ready); resumes next run"
    break
  fi
  [ -s "$cand" ] || { log "past-plans: no past plans left to sort"; break; }
  python3 scripts/past_plans.py decide --candidates "$cand" > "$dec" 2>>"$LOG"
  rc=$?
  applied='{}'
  if [ -s "$dec" ]; then
    if ! timeout 900 docker-compose run --rm --no-deps -T graph-tools python past_plans.py apply \
        < "$dec" > "$cand" 2>>"$LOG"; then
      log "past-plans: the apply step failed; asked again next run"
      break
    fi
    applied=$(tail -1 "$cand")
  fi
  out=$(python3 scripts/past_plans.py record --applied "${applied:-{\}}" 2>>"$LOG")
  echo "$out" | grep -v '^RESULT ' >> "$LOG"
  n=$(echo "$out" | sed -n 's/^RESULT \([0-9]*\) fact$/\1/p' | tail -1)
  total=$(( total + ${n:-0} ))
  [ "$rc" = 0 ] || break                        # 3: the cap paused the run part-way
  [ "${n:-0}" != 0 ] || break                   # nothing decided this round: the rest waits for the next run
done
log "past-plans END: $total fact(s) sorted"
[ "$total" = 0 ] || echo "RESULT $total fact"
exit 0
