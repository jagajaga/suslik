#!/usr/bin/env bash
# SPDX-License-Identifier: AGPL-3.0-only
# One memory feed pass of one extension (docs: the one extension standard, §4.6): every feed goes through
# here, so the owner's memory-import cap counts every episode the same way.
#
#   scripts/extension-feed.sh ID
#
# The extension's feeder run and its source come from registry.json (`memory_import.py feeder ID`; today
# an engine connector's, the connectors-feeder service). Then, in this order (scripts/feeder-guard.sh):
# source_on memory SOURCE (the owner's switch, read live), the subscription pause, import_reserve SOURCE
# CONNECTORS_PASS_EPISODES, a host slot, the run with --max-episodes (the grant, or the whole pass when no
# cap applies), import_settle SOURCE with the run's output (its `done:` / `aborted:` line says what it sent).
#
# Run alone it takes the feed's lock (memory_import.CONNECTOR_LOCK) and skips when another run holds it.
# connectors-incremental.sh, which holds that lock already, says so with FEED_LOCK_FD=<the fd it holds it on>. Exit 0: done, skipped or failed
# (the next run resumes); 75: stop the loop (the cap is reached, the subscription pauses the feeders, or the host is
# busy). Log: connectors-incremental.log.
set -u
export PATH=/usr/local/bin:/usr/bin:/bin:$PATH
cd "$(dirname "$(readlink -f "${BASH_SOURCE[0]}")")/.." || exit 1
. config/instance_settings.sh || exit 1
LOG=connectors-incremental.log
log() { echo "[$(date '+%F %T')] $*" >> "$LOG"; }
STOP=75
id="${1:-}"
[[ "$id" =~ ^[a-z0-9]+(-[a-z0-9]+)*$ ]] || { echo "usage: extension-feed.sh ID" >&2; exit 2; }
PASS_EPISODES="${CONNECTORS_PASS_EPISODES:-60}"
LLM_PROVIDER="${GRAPH_LLM_PROVIDER:?set GRAPH_LLM_PROVIDER in config/instance.env}"
LLM_MODEL="${GRAPH_LLM_MODEL:-}"
LLM_BASE_URL="${GRAPH_LLM_BASE_URL:-}"
. scripts/feeder-guard.sh || exit 1

read -r source lock < <(python3 scripts/memory_import.py feeder "$id" 2>>"$LOG")
[ -n "${source:-}" ] && [ -n "${lock:-}" ] || { log "$id: no feeder in the registry; nothing to do"; exit 0; }

# the loop's lock when it hands it over (FEED_LOCK_FD), else our own on the same file
if [ -n "${FEED_LOCK_FD:-}" ]; then
  [[ "$FEED_LOCK_FD" =~ ^[0-9]$ ]] || { echo "extension-feed.sh: FEED_LOCK_FD is one digit" >&2; exit 2; }
  lock_fd=$FEED_LOCK_FD
else
  exec 9>"./$lock"
  lock_fd=9
fi
flock -n "$lock_fd" || { log "$id: another run is still going; skipping"; exit 0; }

source_on memory "$source" || { log "$id: skipping: $SOURCE_OFF_WHY"; exit 0; }
if feeder_cap_paused "$LLM_PROVIDER"; then log "stop: $FEEDER_CAP_WHY"; exit $STOP; fi
import_reserve "$source" "$PASS_EPISODES"
[ "$IMPORT_GRANT" != 0 ] || { log "stop: the memory-import cap is reached (resumes when it allows)"; exit $STOP; }
eps=$PASS_EPISODES; [ "$IMPORT_GRANT" = all ] || eps=$IMPORT_GRANT
# the host-wide guard of the other feeders: a slot, and memory to spare (scripts/feeder-guard.sh)
if ! feeder_wait_resources "${CONNECTORS_WAIT_S:-3600}" || ! feeder_slot_acquire 21600; then
  log "$id: host busy or no feeder slot (${FEEDER_RESOURCES_WHY:-slots}); resumes on the next run"
  import_settle "$source" - "$IMPORT_GRANT"
  exit $STOP
fi
out=$(mktemp /tmp/feeder-cx.XXXXXX)
timeout 3600 docker-compose --profile feeder run --rm --no-deps \
  -e FEEDER_LLM_PROVIDER="$LLM_PROVIDER" -e FEEDER_LLM_MODEL="$LLM_MODEL" -e FEEDER_LLM_BASE_URL="$LLM_BASE_URL" \
  connectors-feeder --connector "$id" --max-episodes "$eps" >"$out" 2>&1 </dev/null
rc=$?
feeder_slot_release
cat "$out" >> "$LOG"
log "$id rc=$rc: $(grep -E '^(done|aborted):' "$out" | tail -1)"
import_settle "$source" "$out" "$IMPORT_GRANT"
failed=""; ! feed_all_failed "$out" || failed=1
rm -f "$out"
[ "$rc" = 0 ] || log "$id: pass failed (rc=$rc); resumes on the next run"
[ -z "$failed" ] || { log "$id: $FEED_ALL_FAILED"; echo "$id: $FEED_ALL_FAILED"; exit 1; }
exit 0
