#!/usr/bin/env bash
# SPDX-License-Identifier: AGPL-3.0-only
# The release path's scheduled jobs (docs/CIRCLES.md §7.4, §13 "Jobs"). Only where circles is on (SUSLIK_CIRCLES_DIR).
#   scripts/circles-jobs.sh dirty     every minute (`desk-dirty`): desk-export when desk-core's published heads moved
#                                     past its mark or its last run is 15 minutes old; the day signer likewise; and
#                                     draft-check when a signed text waits in check-in/. Reads no log itself.
#   scripts/circles-jobs.sh horizon   hourly (`calendar-horizon`): the raw calendar fetch into calendar/ (it only
#                                     fetches, never parses the logs), then the day signer.
# The jobs run as one-off containers (profile jobs; frontdesk/COMPOSE-NOTES.md). One at a time. Log:
# data/circles-jobs.log.
set -u
export PATH=/usr/local/bin:/usr/bin:/bin:$PATH
cd "$(dirname "$(readlink -f "${BASH_SOURCE[0]}")")/.." || exit 1
. config/instance_settings.sh || exit 1
[ -n "${SUSLIK_CIRCLES_DIR:-}" ] || exit 0
C="$SUSLIK_CIRCLES_DIR"
mkdir -p data
LOG=data/circles-jobs.log
exec 9>data/.circles-jobs.lock
flock -n 9 || exit 0
heads="$C/desk/heads.json"
job() { timeout 900 docker-compose run --rm --no-deps "$1" >>"$LOG" 2>&1 </dev/null || echo "[$(date '+%F %T')] $1 failed" >> "$LOG"; }
case "${1:-}" in
  dirty)
    python3 frontdesk/dirty.py "$C" desk-export "$heads" 900 && job desk-export
    python3 frontdesk/dirty.py "$C" day-signer "$heads" 900 && job day-signer
    for f in "$C"/check-in/*.json; do
      [ -e "$f" ] || break
      [ -e "$C/check-out/$(basename "$f")" ] || { job draft-check; break; }
    done ;;
  horizon)
    if timeout 900 python3 scripts/calendar-export.py --horizon 366 --out "$C/calendar" >>"$LOG" 2>&1 </dev/null; then
      job day-signer
    else
      echo "[$(date '+%F %T')] calendar-horizon fetch failed; the day signer keeps the last fetch until it is 3 h old" >> "$LOG"
    fi ;;
  *) echo "usage: $0 dirty|horizon" >&2; exit 2 ;;
esac
