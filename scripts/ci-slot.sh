#!/usr/bin/env bash
# SPDX-License-Identifier: AGPL-3.0-only
# A slot of the CI build server for a heavy job, shared by every runner on the box (all run as one user), so
# only so many of one kind run at once, whichever repository or run they belong to.
#
#   scripts/ci-slot.sh take POOL SLOTS WAIT_S HOLD_S [RANK]
#                                                      wait up to WAIT_S seconds for one of SLOTS slots of POOL and
#                                                      hold it in the background; prints CI_SLOT_PID=<pid> (for
#                                                      $GITHUB_ENV). The hold ends after HOLD_S seconds at most.
#                                                      RANK (0-9, default 5): a waiter takes a free slot only when
#                                                      no waiter of a lower rank is waiting, so short jobs go first,
#                                                      nor one of its own rank that has waited longer.
#   scripts/ci-slot.sh give PID                         end the hold (a later step, `if: always()`)
#   scripts/ci-slot.sh outranked POOL RANK              exit 0 when a waiter of a lower rank than RANK waits for POOL:
#                                                      a long holder may then stand aside (setup.yml's full browsers run)
#
# Why: on 7 Dec 2026 three setup browser suites ran at once on the box (from main and two pull requests), each
# taking 5 to 6 of its 20 cores for software GL, beside seven Android emulators: a load of 130 to 145. Every
# suite's 1920 px screenshots then ran out of their 2 minutes, and the emulators' cold starts ran 2-3x their
# budgets; waiting for the load to drop did not help (still 6 per core after 8 minutes), because the load was
# mostly these jobs themselves.
#
# A slot is a flock on CI_SLOT_DIR/POOL-N.lock, held by a background watcher until `give`, HOLD_S, or the end
# of the job's Runner.Worker (the process that runs the job's steps), whichever is first: the runner's cleanup of
# a job's leftover processes ends it too, so a cancelled job frees its slot, and so does a job whose worker died
# (on 7 Dec a worker vanished mid-step and its slot stayed taken for 26 minutes, until it was freed by hand).
set -euo pipefail

dir="${CI_SLOT_DIR:-/tmp/ci-slots}"

# The pid of this job's Runner.Worker, an ancestor of this script; empty outside a runner.
worker_pid() {
  local pid=$$ comm
  while [ "$pid" -gt 1 ]; do
    comm="$(ps -o comm= -p "$pid" 2>/dev/null)" || return 0
    case "$comm" in Runner.Worker) echo "$pid"; return 0 ;; esac
    pid="$(ps -o ppid= -p "$pid" 2>/dev/null | tr -d ' ')" || return 0
    [ -n "$pid" ] || return 0
  done
}

take() {
  local pool=$1 slots=$2 wait_s=$3 hold_s=$4 rank=${5:-5}
  [[ "$pool" =~ ^[a-z0-9-]+$ && "$slots" =~ ^[1-9][0-9]*$ && "$wait_s" =~ ^[0-9]+$ && "$hold_s" =~ ^[1-9][0-9]*$ && "$rank" =~ ^[0-9]$ ]] \
    || { echo "usage: $0 take POOL SLOTS WAIT_S HOLD_S [RANK]" >&2; exit 2; }
  mkdir -p "$dir/$pool.waiting"
  local me="${GITHUB_REPOSITORY:-?} run ${GITHUB_RUN_ID:-?}/${GITHUB_RUN_ATTEMPT:-?} ${GITHUB_JOB:-?} on ${RUNNER_NAME:-$(hostname)}"
  local start now said=0 i f ready pid worker ahead state
  start=$(date +%s)
  worker="$(worker_pid)"
  # A waiter says it waits, and at what rank, by a file it touches every round; one not touched for a minute is gone.
  # named by rank, then by when it began to wait: a name that sorts first waits for something shorter, or longer
  mark="$dir/$pool.waiting/$rank.$start.$$.$(hostname)"   # global: the EXIT trap reads it after take returns
  trap 'rm -f "$mark"' EXIT
  while :; do
    # A run of a pull request that is already merged or closed takes no slot: it would hold the box for nothing
    # (on 7 Dec such a run held the browsers slot for two hours, main's run waiting behind it). CI_SLOT_PR names
    # the pull request (and GH_TOKEN may read it); without them, or when GitHub does not answer, nothing is checked.
    if [ -n "${CI_SLOT_PR:-}" ] && [ -n "${GH_TOKEN:-}" ] && [ -n "${GITHUB_REPOSITORY:-}" ]; then
      state="$(timeout 20 gh api "repos/$GITHUB_REPOSITORY/pulls/$CI_SLOT_PR" --jq .state 2>/dev/null || true)"
      if [ "$state" = closed ]; then
        echo "::error::ci-slot: pull request #$CI_SLOT_PR is merged or closed; its run takes no $pool slot" >&2
        exit 1
      fi
    fi
    touch "$mark"
    find "$dir/$pool.waiting" -type f -mmin +1 -delete 2>/dev/null || true
    ahead=0
    for f in "$dir/$pool.waiting"/*; do
      [ -e "$f" ] && [ "${f##*/}" \< "${mark##*/}" ] && ahead=1 && break
    done
    for ((i = 1; i <= slots && ahead == 0; i++)); do
      f="$dir/$pool-$i.lock"
      ready="$(mktemp "$dir/.taking.XXXXXX")"
      rm -f "$ready"
      # flock runs the watcher only once it holds the lock, and says so by writing the ready file; busy, it exits 75.
      # The watcher holds the lock while the job's worker lives, HOLD_S at most; only flock holds the lock (-o), so
      # ending the watcher frees it at once.
      flock -n -o -E 75 "$f" sh -c 'echo "$1" > "$2.who"; : > "$3"; end=$(($(date +%s) + $4))
        while [ "$(date +%s)" -lt "$end" ] && { [ -z "$5" ] || kill -0 "$5" 2>/dev/null; }; do sleep 5; done' \
        sh "$me" "$f" "$ready" "$hold_s" "$worker" </dev/null >/dev/null 2>&1 &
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
  # only our own holder: the watcher (sh) whose parent is the flock we started
  if [ "$(ps -o comm= -p "$pid" 2>/dev/null)" = flock ]; then
    pkill -P "$pid" 2>/dev/null || true
    echo "ci-slot: given back" >&2
  fi
}

outranked() {
  local pool=${1:-} rank=${2:-} f
  [[ "$pool" =~ ^[a-z0-9-]+$ && "$rank" =~ ^[0-9]$ ]] || { echo "usage: $0 outranked POOL RANK" >&2; exit 2; }
  find "$dir/$pool.waiting" -type f -mmin +1 -delete 2>/dev/null || true
  for f in "$dir/$pool.waiting"/*; do
    [ -e "$f" ] && [ "${f##*/}" \< "$rank" ] && return 0
  done
  return 1
}

case "${1:-}" in
  take) shift; take "$@" ;;
  give) shift; give "$@" ;;
  outranked) shift; outranked "$@" ;;
  *) echo "usage: $0 take POOL SLOTS WAIT_S HOLD_S [RANK] | give PID | outranked POOL RANK" >&2; exit 2 ;;
esac
