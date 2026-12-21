#!/usr/bin/env bash
# SPDX-License-Identifier: AGPL-3.0-only
# contour-label (graph-tools/contour_label.py; docs/CIRCLES.md §5): label the owner's memory with his own contours,
# propose his starter set when he asks, suggest source floors. Only where circles is on (SUSLIK_CIRCLES_DIR in
# config/instance.env). Each run is quiet when nothing changed (the same definitions and the same number of facts and
# conversations); otherwise it labels newest first under its per-run and per-day budgets (CONTOUR_LABEL_RUN_USD,
# CONTOUR_LABEL_DAY_USD). One at a time. Log: data/contour-label.log.
set -u
export PATH=/usr/local/bin:/usr/bin:/bin:$PATH
cd "$(dirname "$(readlink -f "${BASH_SOURCE[0]}")")/.." || exit 1
. config/instance_settings.sh || exit 1
[ -n "${SUSLIK_CIRCLES_DIR:-}" ] || exit 0
mkdir -p data
LOG=data/contour-label.log
exec 9>data/.contour-label.lock
flock -n 9 || exit 0
out=$(mktemp /tmp/contour-label.XXXXXX)
timeout 3000 docker-compose run --rm --no-deps contour-label run >"$out" 2>&1 </dev/null
rc=$?
cat "$out" >> "$LOG"
grep '^RESULT ' "$out" | tail -1
rm -f "$out"
exit "$rc"
