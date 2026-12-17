#!/usr/bin/env bash
# SPDX-License-Identifier: AGPL-3.0-only
# The release path's scheduled jobs (docs/CIRCLES.md §7.4, §13 "Jobs"; config/jobs.toml).
#   scripts/circles-jobs.sh dirty     every minute (`desk-dirty`): desk-export when desk-core's published heads moved
#                                     past its mark or its last run is 15 minutes old, and draft-check when a signed
#                                     text waits in check-in/ with no verdict, or an earlier request's. Reads no log
#                                     itself.
#   scripts/circles-jobs.sh horizon   hourly (`calendar-horizon`): the raw calendar fetch into calendar/ (it only
#                                     fetches, never parses the logs).
#   scripts/circles-jobs.sh names     only on an experimental instance: registry/names.json (a main one has it from
#                                     link-people.sh).
# An experimental instance has no scheduler: cron starts these through scripts/experimental.py, and `horizon` and
# `names` are made from the main instance's files by the container desk-inputs (docs/CHANNELS.md).
#
# The containers are one-off (frontdesk/COMPOSE-NOTES.md), never pulled or built here (during a deploy the image may not
# be there yet: the next turn tries again), and started only while desk-core runs, so a stopped stack stays stopped.
# Each job has its own lock and 15 minutes: a lock that is taken ends that job quietly, and no job makes another wait or
# skip. Every run ends in circles/jobs/<job>.json (frontdesk/job_status.py); the log is data/circles-jobs.log, and the
# same trouble is logged once. The day signer is a service of module circles, not a job: it sees calendar/ and the logs
# move by itself, so nothing here starts it. Nothing here starts contour-label or contour-seal.
set -u
export PATH=/usr/local/bin:/usr/bin:/bin:$PATH
cd "$(dirname "$(readlink -f "${BASH_SOURCE[0]}")")/.." || exit 1
. config/instance_settings.sh || exit 1
mode="${1:-}"
case "$mode:${EXPERIMENTAL_OF_DATA_DIR:+exp}" in
  dirty:*|horizon:*|names:exp) ;;
  *) echo "usage: $0 dirty|horizon (names: only on an experimental instance)" >&2; exit 2 ;;
esac
# where circles is on: the module, or the gateway's setting (its value is the path inside that container, /circles)
instance_list MODULES | grep -qx circles || [ -n "${SUSLIK_CIRCLES_DIR:-}" ] || exit 0
[ -n "${DATA_DIR:-}" ] || { echo "circles-jobs: DATA_DIR is not set" >&2; exit 1; }
C="$DATA_DIR/circles"
LOG="${CIRCLES_JOBS_LOG:-data/circles-jobs.log}"
LOG_MAX=1000000
RUN_S=900
mkdir -p "$(dirname "$LOG")" "$C/jobs" || exit 1
if [ "$(stat -c %s "$LOG" 2>/dev/null || echo 0)" -gt "$LOG_MAX" ]; then mv -f "$LOG" "$LOG.1"; fi

# done_with NAME EXIT OUTPUT_FILE: the status file, and the log unless this is the same trouble as last time
done_with() {
  local news
  news="$(python3 frontdesk/job_status.py write "$C" "$1" "$2" "$3")" || return 1
  [ -n "$news" ] || return 0
  { echo "[$(date '+%F %T')] $1 exit $2"; cat "$3"; } >> "$LOG"
}
# a job that is due but must not start now, and why
skip() {
  local out; out=$(mktemp) || return 1
  echo "$1: $2" > "$out"
  done_with "$1" 2 "$out"
  rm -f "$out"
}
# run NAME COMMAND...: one at a time, at most 15 minutes
run() {
  local name="$1" rc out; shift
  (
    flock -n 9 || exit 0
    out=$(mktemp) || exit 1
    trap 'rm -f "$out"' EXIT
    timeout -k 30 "$RUN_S" "$@" >"$out" 2>&1 </dev/null 9>&-; rc=$?
    done_with "$name" "$rc" "$out" && case "$rc" in 0|4) ;; *) exit 1 ;; esac
  ) 9>"$C/jobs/.$name.lock"
}
job() { run "$1" scripts/stack run --rm --no-deps --pull never "$@"; }
desk_runs() { [ -n "$(scripts/stack ps -q --status running desk-core 2>/dev/null </dev/null)" ]; }
DOWN="desk-core is not running, so nothing is started"

case "$mode" in
  dirty)
    export_due='' look_due='' check_due=''
    python3 frontdesk/dirty.py "$C" desk-export "$C/desk/heads.json" 900 && export_due=1
    # it runs only for a text: its first look at a new set-up (or after a restore) cannot wait for one
    python3 frontdesk/dirty.py "$C" draft-check --look && look_due=1
    for f in "$C"/check-in/*.json; do
      [ -e "$f" ] || break
      out="$C/check-out/$(basename "$f")"          # draft-check gives a verdict its request's mtime
      if [ "$f" -nt "$out" ] || [ "$f" -ot "$out" ]; then check_due=1; break; fi
    done
    why="${CIRCLES_JOBS_SKIP:-}"
    if [ -n "$export_due$look_due$check_due" ] && [ -z "$why" ]; then desk_runs || why="$DOWN"; fi
    if [ -n "$why" ]; then skip desk-dirty "$why"; exit 0; fi
    # the tick itself: it looked, whatever the jobs it starts come to (each has a file of its own)
    done_with desk-dirty 0 /dev/null || exit 1
    pids=()
    if [ -n "$export_due" ]; then job desk-export & pids+=($!); fi
    if [ -n "$look_due" ]; then job draft-check /app/draftcheck.py --look & pids+=($!)
    elif [ -n "$check_due" ]; then job draft-check & pids+=($!); fi
    failed=0
    for p in ${pids[@]+"${pids[@]}"}; do wait "$p" || failed=1; done
    exit "$failed" ;;
  horizon|names)
    name=calendar-horizon; [ "$mode" = horizon ] || name=registry-names
    if [ -n "${EXPERIMENTAL_OF_DATA_DIR:-}" ]; then
      why="${CIRCLES_JOBS_SKIP:-}"
      [ -n "$why" ] || desk_runs || why="$DOWN"
      if [ -n "$why" ]; then skip "$name" "$why"; exit 0; fi
      what=calendar; [ "$mode" = horizon ] || what=names
      run "$name" scripts/stack run --rm --no-deps --pull never desk-inputs "$what"
    else
      # a failed fetch leaves the last one, which the day signer uses until it is 3 h old
      run "$name" python3 scripts/calendar-export.py --horizon 366 --out "$C/calendar"
    fi ;;
esac
