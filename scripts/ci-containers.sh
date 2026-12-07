#!/usr/bin/env bash
# SPDX-License-Identifier: AGPL-3.0-only
# Containers (and the install test's volume) a CI job made on the CI server's shared Docker daemon, removed
# by exact name only, and checked gone. Nothing here lists, filters or prunes its way to a target
# except the sweep, which checks each name's run is finished before it touches it.
#
#   scripts/ci-containers.sh remove-own NAME [NAME-docker]
#       This job's own container NAME (it must end in -$GITHUB_RUN_ID-$GITHUB_RUN_ATTEMPT, or that and
#       -<matrix index>) and, for
#       the install test only (NAME is suslik-e2e-...), its volume NAME-docker. Retries until both
#       are gone or REMOVE_DEADLINE seconds (default 180) pass, then fails and says what is left. Each
#       docker call is cut off after DOCKER_CALL_SECONDS (default 30) and never runs past the deadline,
#       so the step that runs this needs only a little more than REMOVE_DEADLINE (tests/test_workflows.py).
#
#       Why retry: `docker rm -f` of the install test's Docker-in-Docker container returns 500
#       "could not kill container: tried to kill container, but did not receive an exit event"
#       when the nested daemon takes more than dockerd's 10 + 2 s to die (it took ~36 s on
#       2026-11-25). One try, errors to /dev/null and `|| true` left the container to exit 137 a
#       few seconds later with nobody to remove it, and its 19 GB volume "in use" (runs
#       45536829875, 45583307828, 45671470183; dockerd's journal on the CI server).
#
#   scripts/ci-containers.sh sweep-e2e MIN_AGE_MINUTES WORKFLOW...
#       Leftover install-test containers of earlier runs (a runner killed mid-job runs no cleanup
#       step): every container named exactly suslik-e2e-<run id>-<attempt>, not this job's, created
#       at least MIN_AGE_MINUTES ago, whose run attempt GitHub reports `completed` and whose
#       workflow file is one of WORKFLOW... (paths such as .github/workflows/test.yml). Each is
#       removed by its exact name. Volumes are never removed here: a leftover's volume is listed as
#       a warning for the owner. Needs gh with GH_TOKEN (actions: read). Never fails the job.
set -uo pipefail

die() { echo "::error::ci-containers: $*" >&2; exit 2; }

# One docker call, bounded: at most DOCKER_CALL_SECONDS (default 30), and never past `deadline` (epoch seconds,
# when set). On 2026-12-05 (run 47483665054, the CI box at load 55) `docker rm -f` of a scratch Memgraph that did not
# die hung for the whole 3-minute step: the step was killed before this script could retry or say what was left.
# A call that runs out of time fails with 124 and says so, and the loop around it tries again or reports.
deadline=""
dk() {
  local limit="${DOCKER_CALL_SECONDS:-30}" left out rc
  if [ -n "${deadline:-}" ]; then
    left=$(( deadline - $(date +%s) ))
    [ "$left" -lt "$limit" ] && limit=$(( left > 1 ? left : 1 ))
  fi
  out="$(timeout --kill-after=5 "$limit" docker "$@" 2>&1)"; rc=$?
  if [ "$rc" -eq 124 ] || [ "$rc" -eq 137 ]; then out="docker $1 did not answer within ${limit} s"; rc=124; fi
  [ -z "$out" ] || printf '%s\n' "$out"
  return "$rc"
}

# 0 when docker says there is no such object, 1 when it exists, 2 when docker could not tell
absent() {   # kind (container|volume) name
  local out
  if out="$(dk "$1" inspect --format '{{.Name}}' "$2")"; then return 1; fi
  if grep -qi 'no such' <<<"$out"; then return 0; fi
  echo "docker $1 inspect $2: $out" >&2
  return 2
}

# Remove one object by its exact name until docker says it is gone, or the deadline passes.
remove_until_gone() {   # kind name deadline(epoch seconds)
  local kind="$1" name="$2" deadline="$3" out
  while :; do
    absent "$kind" "$name"
    case $? in 0) echo "no $kind $name is left"; return 0 ;; esac
    if [ "$(date +%s)" -ge "$deadline" ]; then
      echo "::error::the $kind $name is still there: ${out:-docker could not say}"
      return 1
    fi
    if [ "$kind" = container ]; then
      out="$(dk rm -f -v "$name")" || echo "docker rm -f -v $name: $out (trying again)"
    else
      out="$(dk volume rm "$name")" || echo "docker volume rm $name: $out (trying again)"
    fi
    absent "$kind" "$name" && continue
    sleep "${REMOVE_RETRY_SECONDS:-3}"
  done
}

remove_own() {
  local name="${1:-}" volume="${2:-}" deadline status=0
  [ -n "$name" ] || die "remove-own needs a container name"
  [[ "${GITHUB_RUN_ID:-}" =~ ^[0-9]+$ && "${GITHUB_RUN_ATTEMPT:-}" =~ ^[0-9]+$ ]] \
    || die "GITHUB_RUN_ID and GITHUB_RUN_ATTEMPT must say which run this job is"
  # this run's name: ...-<run id>-<attempt>, or ...-<run id>-<attempt>-<matrix index>
  [[ "$name" =~ ^[a-z][a-z0-9-]*-${GITHUB_RUN_ID}-${GITHUB_RUN_ATTEMPT}(-[0-9]+)?$ ]] \
    || die "$name is not this job's (it must end in -$GITHUB_RUN_ID-$GITHUB_RUN_ATTEMPT)"
  if [ -n "$volume" ]; then
    [[ "$name" =~ ^suslik-e2e-[0-9]+-[0-9]+$ ]] || die "only the install test's container has a volume to remove, not $name"
    [ "$volume" = "$name-docker" ] || die "the volume must be exactly $name-docker, not $volume"
  fi
  deadline=$(( $(date +%s) + ${REMOVE_DEADLINE:-180} ))
  remove_until_gone container "$name" "$deadline" || status=1
  # the volume can go only once its container has: until then it is "in use"
  if [ -n "$volume" ]; then remove_until_gone volume "$volume" "$deadline" || status=1; fi
  return "$status"
}

sweep_e2e() {
  local min_age="${1:-}"; shift || true
  local -a workflows=("$@")
  [[ "$min_age" =~ ^[0-9]+$ ]] || die "sweep-e2e needs the minimum age in minutes"
  [ "${#workflows[@]}" -gt 0 ] || die "sweep-e2e needs the workflow files whose runs make suslik-e2e containers"
  : "${GITHUB_REPOSITORY:?}" "${E2E_NAME:?set E2E_NAME to the container name of this job}"
  local now name run attempt created age info status path deadline
  now="$(date +%s)"
  # Candidates only: each name is checked on its own below before anything is done to it.
  while IFS= read -r name; do
    [[ "$name" =~ ^suslik-e2e-([0-9]+)-([0-9]+)$ ]] || { echo "not an install test's name, left alone: $name"; continue; }
    run="${BASH_REMATCH[1]}"; attempt="${BASH_REMATCH[2]}"
    [ "$name" != "$E2E_NAME" ] || continue
    created="$(dk container inspect --format '{{.Created}}' "$name")" || continue
    age=$(( (now - $(date -d "$created" +%s)) / 60 ))
    if [ "$age" -lt "$min_age" ]; then echo "$name: $age min old, younger than $min_age, left alone"; continue; fi
    if ! info="$(gh api "repos/$GITHUB_REPOSITORY/actions/runs/$run/attempts/$attempt" --jq '.status + " " + .path' 2>&1)"; then
      echo "::warning::$name left alone: GitHub could not say whether run $run attempt $attempt is finished ($info)"
      continue
    fi
    status="${info%% *}"; path="${info#* }"
    if [ "$status" != completed ]; then echo "$name: run $run attempt $attempt is $status, left alone"; continue; fi
    if ! printf '%s\n' "${workflows[@]}" | grep -qxF -- "$path"; then
      echo "::warning::$name left alone: run $run is of $path, not a workflow that runs the install test"
      continue
    fi
    echo "$name: run $run attempt $attempt is completed ($path), $age min old: removing the container"
    deadline=$(( $(date +%s) + ${REMOVE_DEADLINE:-180} ))
    remove_until_gone container "$name" "$deadline" || echo "::warning::$name could not be removed"
  done < <(dk ps -a --filter 'name=^suslik-e2e-' --format '{{.Names}}')
  # Volumes are the owner's to remove when their job could not: list them, touch none.
  while IFS= read -r name; do
    [[ "$name" =~ ^(suslik-e2e-[0-9]+-[0-9]+)-docker$ ]] || continue
    [ "${BASH_REMATCH[1]}" != "$E2E_NAME" ] || continue
    absent container "${BASH_REMATCH[1]}" \
      && echo "::warning::volume $name of a finished install test is left on the runner (its job could not remove it)"
  done < <(dk volume ls --filter 'name=^suslik-e2e-' --format '{{.Name}}')
  return 0
}

case "${1:-}" in
  remove-own) shift; remove_own "$@" ;;
  sweep-e2e) shift; sweep_e2e "$@" ;;
  *) die "usage: ci-containers.sh remove-own NAME [NAME-docker] | sweep-e2e MIN_AGE_MINUTES WORKFLOW..." ;;
esac
