#!/usr/bin/env bash
# SPDX-License-Identifier: AGPL-3.0-only
# Hourly: scores how much each new fact matters, 1 to 5, so that the memory searches show the facts that matter first
# (docs/MEMORY.md "Which facts matter"). Always on: every installation's memory is better for it. Per round:
#   1. graph-tools/fact_scores.py candidates in the graph-tools image (no AI): up to 1000 facts with no score;
#   2. scripts/score_facts.py score here: the graph's model gives each a score, checked;
#   3. graph-tools/fact_scores.py apply: the score on the fact, only while it has none.
# Up to 5 rounds a run, until every fact has a score; an old memory's facts are done over many runs. With the Claude
# subscription it counts toward the feeders' weekly share and stops, keeping what it wrote, when the cap pauses them.
# The facts are private data: 0600 temporary files, removed at the end. Last line: `RESULT <n> fact`.
#
#   ./fact-scores.sh
set -u
export PATH=/usr/local/bin:/usr/bin:/bin:$PATH
cd "$(dirname "$(readlink -f "${BASH_SOURCE[0]}")")" || exit 1
. config/instance_settings.sh || exit 1
LOG=fact-scores.log
log() { echo "[$(date '+%F %T')] $*" >> "$LOG"; }
. scripts/feeder-guard.sh || exit 1
exec 9>./.fact-scores.lock
flock -n 9 || { log "previous fact-scores still running; skipping"; exit 0; }
umask 077
cand=$(mktemp "${TMPDIR:-/tmp}/fact-scores-cand.XXXXXX") && got=$(mktemp "${TMPDIR:-/tmp}/fact-scores-got.XXXXXX") \
  || { log "fact-scores: no temporary file"; exit 0; }
trap 'rm -f "$cand" "$got"' EXIT
total=0
for round in 1 2 3 4 5; do
  if feeder_cap_paused "${GRAPH_LLM_PROVIDER:-openai}"; then log "fact-scores paused: $FEEDER_CAP_WHY"; break; fi
  log "fact-scores round $round START"
  if ! echo '{"want": 1000}' | timeout 900 docker-compose run --rm --no-deps -T graph-tools \
      python fact_scores.py candidates > "$cand" 2>>"$LOG"; then
    log "fact-scores: the candidates step failed (the graph is not ready); resumes next run"
    break
  fi
  [ -s "$cand" ] || { log "fact-scores: every fact has a score"; break; }
  python3 scripts/score_facts.py score --candidates "$cand" > "$got" 2>>"$LOG"
  rc=$?
  [ -s "$got" ] || break                        # nothing scored: the rest waits for the next run
  if ! applied=$(timeout 900 docker-compose run --rm --no-deps -T graph-tools \
      python fact_scores.py apply < "$got" 2>>"$LOG"); then
    log "fact-scores: the apply step failed; asked again next run"
    break
  fi
  n=$(echo "$applied" | sed -n 's/^{"scored": \([0-9]*\),.*/\1/p' | tail -1)
  total=$(( total + ${n:-0} ))
  [ "$rc" = 0 ] || break                        # 3: the cap paused the run part-way, or the model does not answer
  [ "${n:-0}" != 0 ] || break
done
log "fact-scores END: $total fact(s) scored"
[ "$total" = 0 ] || echo "RESULT $total fact"
exit 0
