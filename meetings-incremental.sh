#!/usr/bin/env bash
# SPDX-License-Identifier: AGPL-3.0-only
# Daily: recorded meetings (meeting-sync notes in the vault) -> Graphiti. Same extraction model as the
# Telegram/Gmail incrementals (DeepSeek-V4-Flash, ~$0.02/episode). flock = no overlap.
set -u
export PATH=/usr/local/bin:/usr/bin:/bin:$PATH
cd "$(dirname "$(readlink -f "${BASH_SOURCE[0]}")")" || exit 1
. config/instance_settings.sh || exit 1
LOG=meetings-incremental.log
. scripts/feeder-guard.sh || exit 1
source_on memory meetings || { echo "[$(date '+%F %T')] meetings-incremental skipping: $SOURCE_OFF_WHY" >> "$LOG"; exit 0; }
exec 9>./.meetings-incremental.lock
flock -n 9 || { echo "[$(date '+%F %T')] previous meetings-incremental still running; skipping" >> "$LOG"; exit 0; }
echo "[$(date '+%F %T')] meetings-incremental START" >> "$LOG"
pass_out=$(mktemp "${TMPDIR:-/tmp}/meetings-pass.XXXXXX")
timeout 7200 docker-compose --profile feeder run --rm --no-deps \
  -e FEEDER_LLM_PROVIDER="${GRAPH_LLM_PROVIDER:-openai}" -e FEEDER_LLM_MODEL="${GRAPH_LLM_MODEL:-deepseek-v4-flash}" -e FEEDER_LLM_BASE_URL="${GRAPH_LLM_BASE_URL:-https://api.deepseek.com}" \
  meetings-feeder "$@" > "$pass_out" 2>&1 </dev/null \
  || echo "[$(date '+%F %T')] meetings-feeder exited non-zero (resumes next run)" >> "$pass_out"
cat "$pass_out" >> "$LOG"
# what the pass put into memory, for the apps' "Feed now" line (scripts/action_outcome.py); no DONE line: no count
sent=$(sed -nE 's/^DONE: ([0-9]+) ingested.*/\1/p' "$pass_out" | tail -1)
rm -f "$pass_out"
[ -n "$sent" ] && echo "RESULT $sent meeting"
echo "[$(date '+%F %T')] meetings-incremental END" >> "$LOG"
