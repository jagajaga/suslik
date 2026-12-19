#!/usr/bin/env bash
# SPDX-License-Identifier: AGPL-3.0-only
# trip-detect (graph-tools/trip_detect.py): find the owner's trips in his calendar and his memory, so circles never asks
# "Is this a trip?". Only where circles is on (SUSLIK_CIRCLES_DIR in config/instance.env) and the owner turned it on
# (SUSLIK_TRIP_DETECT=1: off until the apps have "Not right?", his way to correct a found trip). Daily; one model call
# at most a day, none when no fact or event in the year ahead changed. One at a time. Log: data/trip-detect.log.
set -u
export PATH=/usr/local/bin:/usr/bin:/bin:$PATH
cd "$(dirname "$(readlink -f "${BASH_SOURCE[0]}")")/.." || exit 1
. config/instance_settings.sh || exit 1
[ -n "${SUSLIK_CIRCLES_DIR:-}" ] || exit 0
[ "${SUSLIK_TRIP_DETECT:-}" = 1 ] || exit 0
mkdir -p data
LOG=data/trip-detect.log
exec 9>data/.trip-detect.lock
flock -n 9 || exit 0
out=$(mktemp /tmp/trip-detect.XXXXXX)
timeout 1500 docker-compose run --rm --no-deps trip-detect run >"$out" 2>&1 </dev/null
rc=$?
cat "$out" >> "$LOG"
grep '^RESULT ' "$out" | tail -1
rm -f "$out"
exit "$rc"
