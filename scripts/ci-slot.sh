#!/usr/bin/env bash
# SPDX-License-Identifier: AGPL-3.0-only
# A slot of the CI build server for a heavy job, shared by every runner on the box (all run as one user), so
# only so many of one kind run at once, whichever repository or run they belong to.
#
#   scripts/ci-slot.sh take POOL SLOTS WAIT_S HOLD_S   wait up to WAIT_S seconds for one of SLOTS slots of POOL and
#                                                      hold it in the background; prints CI_SLOT_PID=<pid> (for
#                                                      $GITHUB_ENV). The hold ends after HOLD_S seconds at most.
#   scripts/ci-slot.sh give PID                         end the hold (a later step, `if: always()`)
#
# Why: on 7 Dec 2026 three setup browser suites ran at once on the box (from main and two pull requests), each
# taking 5 to 6 of its 20 cores for software GL, beside seven Android emulators: a load of 130 to 145. Every
# suite's 1920 px screenshots then ran out of their 2 minutes, and the emulators' cold starts ran 2-3x their
# budgets; waiting for the load to drop did not help (still 6 per core after 8 minutes), because the load was
# mostly these jobs themselves.
#
# A slot is a flock on CI_SLOT_DIR/POOL-N.lock, held by a background `sleep` until `give` or HOLD_S; the
# runner's cleanup of a job's leftover processes ends it too, so a cancelled job frees its slot. A slot
# taken by a runner that was killed lasts at most HOLD_S.
set -euo pipefail

dir="${CI_SLOT_DIR:-/tmp/ci-slots}"

take() {
  local pool=$1 slots=$2 wait_s=$3 hold_s=$4
  [[ "$pool" =~ ^[a-z0-9-]+$ && "$slots" =~ ^[1-9][0-9]*$ && "$wait_s" =~ ^[0-9]+$ && "$hold_s" =~ ^[1-9][0-9]*$ ]] \
    || { echo "usage: $0 take POOL SLOTS WAIT_S HOLD_S" >&2; exit 2; }
  mkdir -p "$dir"
  local me="${GITHUB_REPOSITORY:-?} run ${GITHUB_RUN_ID:-?}/${GITHUB_RUN_ATTEMPT:-?} ${GITHUB_JOB:-?} on ${RUNNER_NAME:-$(hostname)}"
  local start now said=0 i f ready pid
  start=$(date +%s)
  while :; do
    for ((i = 1; i <= slots; i++)); do
      f="$dir/$pool-$i.lock"
      ready="$(mktemp "$dir/.taking.XXXXXX")"
      rm -f "$ready"
      # flock runs the sleep only once it holds the lock, and says so by writing the ready file; busy, it exits 75.
      flock -n -E 75 "$f" sh -c 'echo "$1" > "$2.who"; : > "$3"; exec sleep "$4"' sh "$me" "$f" "$ready" "$hold_s" \
        </dev/null >/dev/null 2>&1 &
      pid=$!
      while kill -0 "$pid" 2>/dev/null && [ ! -e "$ready" ]; do sleep 0.2; done
      if [ -e "$ready" ]; then
        rm -f "$ready"
        echo "ci-slot: $pool slot $i of $slots taken after $(($(date +%s) - start)) s" >&2
        echo "CI_SLOT_PID=$pid"
        return 0
      fi
      wait "$pid" 2>/dev/null || true
    done
    now=$(date +%s)
    if [ $((now - start)) -ge "$wait_s" ]; then
      echo "::error::ci-slot: no $pool slot free after $wait_s s; held by: $(cat "$dir/$pool"-*.lock.who 2>/dev/null | paste -sd ';' -)" >&2
      exit 1
    fi
    if [ $((now - said)) -ge 300 ]; then
      echo "ci-slot: all $slots $pool slots busy, waiting (held by: $(cat "$dir/$pool"-*.lock.who 2>/dev/null | paste -sd ';' -))" >&2
      said=$now
    fi
    sleep 10
  done
}

give() {
  local pid=${1:-}
  [[ "$pid" =~ ^[0-9]+$ ]] || { echo "ci-slot: no slot to give back" >&2; return 0; }
  # only our own holder: a sleep whose parent is the flock we started
  if [ "$(ps -o comm= -p "$pid" 2>/dev/null)" = flock ]; then
    pkill -P "$pid" sleep 2>/dev/null || true
    echo "ci-slot: given back" >&2
  fi
}

case "${1:-}" in
  take) shift; take "$@" ;;
  give) shift; give "$@" ;;
  *) echo "usage: $0 take POOL SLOTS WAIT_S HOLD_S | give PID" >&2; exit 2 ;;
esac
