#!/usr/bin/env bash
# SPDX-License-Identifier: AGPL-3.0-only
# Write people-registry identity (person_id) onto graph Entity nodes. Idempotent: recomputes every link
# and only writes differences (incl. removing stale ones after registry merges/splits). Run after the
# feeders, since new entities arrive unlinked. flock = no overlap. `./link-people.sh --dry-run` = report only.
set -u
export PATH=/usr/local/bin:/usr/bin:/bin:$PATH
cd "$(dirname "$(readlink -f "${BASH_SOURCE[0]}")")" || exit 1
. config/instance_settings.sh || exit 1
LOG=link-people.log
exec 9>./.link-people.lock
flock -n 9 || { echo "[$(date '+%F %T')] previous link-people still running; skipping" >> "$LOG"; exit 0; }
echo "[$(date '+%F %T')] link-people START" >> "$LOG"
# Spellings first (openclaw/skills/people-registry/people_spelling.py): the names no registry person goes by
# are matched against close aliases and judged by the graph's LLM, so a new spelling ("Artyom Barsukov" for
# "Artem Barsukov") links in this same run. Fail-safe: when a step fails (no graph, no key, the provider refuses),
# nothing is learned and the linker below runs on what the registry already knows.
names=$(mktemp /tmp/link-people-names.XXXXXX)
if timeout 900 docker-compose run --rm --no-deps graph-tools python link_people.py --unlinked-names >"$names" 2>>"$LOG" </dev/null; then
  (cd openclaw/skills/people-registry && timeout 1800 python3 people_spelling.py <"$names") >>"$LOG" 2>&1 \
    || echo "[$(date '+%F %T')] spelling step failed; linking with the spellings already known" >> "$LOG"
else
  echo "[$(date '+%F %T')] could not list unlinked names; linking with the spellings already known" >> "$LOG"
fi
rm -f "$names"
# The feeders write the graph while this runs (several at once since 2026-11-19); a write that collides with
# theirs fails with a transaction conflict. The run is idempotent (it writes only differences), so such a run
# is simply repeated, up to 3 times with a growing pause.
out=$(mktemp /tmp/link-people.XXXXXX)
for attempt in 1 2 3; do
  timeout 1800 docker-compose run --rm --no-deps graph-tools python link_people.py "$@" >"$out" 2>&1 </dev/null
  rc=$?
  cat "$out" >> "$LOG"
  [ "$rc" = 0 ] && break
  if [ "$attempt" -lt 3 ] && grep -qE "TransientError|conflicting transactions" "$out"; then
    echo "[$(date '+%F %T')] link-people hit a graph write conflict; retrying in $(( attempt * 60 ))s" >> "$LOG"
    sleep $(( attempt * 60 ))
    continue
  fi
  echo "[$(date '+%F %T')] link-people exited non-zero" >> "$LOG"
  break
done
rm -f "$out"
# Circles: the registry's folded names for the front desk's person check (scripts/registry-snapshot.py).
if [ -n "${SUSLIK_CIRCLES_DIR:-}" ]; then
  python3 scripts/registry-snapshot.py --db "${OPENCLAW_CONFIG_DIR:-openclaw}/people-registry/people.db" \
    --out "$SUSLIK_CIRCLES_DIR/registry" >> "$LOG" 2>&1 || echo "[$(date '+%F %T')] registry snapshot failed" >> "$LOG"
fi
echo "[$(date '+%F %T')] link-people END" >> "$LOG"
