#!/usr/bin/env bash
# SPDX-License-Identifier: AGPL-3.0-only
# Build the public tree: the tracked files at HEAD minus config/publish-exclude.txt, as a
# fresh git repository with one commit and no history.
#
#   scripts/publish-export.sh DEST             DEST must not exist
#   scripts/publish-export.sh --tar            write the tree as a tar stream to stdout (no git)
#
# It then scans the result for secrets with gitleaks and fails when it finds one.
# Never push the source repository itself: the publish checklist in the maintainers' private repository.
set -euo pipefail
ROOT="$(cd "$(dirname "$(readlink -f "${BASH_SOURCE[0]}")")/.." && pwd)"
LIST="$ROOT/config/publish-exclude.txt"
mode=dir; dest="${1:-}"
[ "$dest" = --tar ] && mode=tar
[ -n "$dest" ] || { sed -n '3,10p' "$0"; exit 2; }

tmp="$(mktemp -d)"; trap 'rm -rf "$tmp"' EXIT
git -C "$ROOT" ls-files -z > "$tmp/all"
python3 - "$LIST" "$tmp/all" > "$tmp/keep" <<'PY'
import sys
rules = [l.strip() for l in open(sys.argv[1], encoding="utf-8") if l.strip() and not l.startswith("#")]
minus = [r[1:] for r in rules if r.startswith("-")]
plus = [r[1:] for r in rules if r.startswith("+")]
hit = lambda path, rule: path == rule or (rule.endswith("/") and path.startswith(rule))
for path in open(sys.argv[2], encoding="utf-8").read().split("\0"):
    if path and (any(hit(path, r) for r in plus) or not any(hit(path, r) for r in minus)):
        sys.stdout.write(path + "\0")
PY
mkdir "$tmp/tree"
mkdir "$tmp/tree-all"
git -C "$ROOT" archive HEAD | tar -x -C "$tmp/tree-all"
(cd "$tmp/tree-all" && tar --null -T "$tmp/keep" -cf - ) | tar -x -C "$tmp/tree"

# Secrets: gitleaks with the tree's .gitleaks.toml (default rules; only the tests' invented keys
# are allowed). CI sets PUBLISH_REQUIRE_GITLEAKS=1, so a missing gitleaks fails there.
GITLEAKS="${GITLEAKS:-gitleaks}"
if command -v "$GITLEAKS" >/dev/null 2>&1; then
  (cd "$tmp/tree" && "$GITLEAKS" dir . --no-banner --redact --exit-code 1 -c .gitleaks.toml) >&2 \
    || { echo "publish-export: gitleaks found a secret in the export (above, redacted)" >&2; exit 1; }
  echo "publish-export: gitleaks clean" >&2
elif [ "${PUBLISH_REQUIRE_GITLEAKS:-}" = 1 ]; then
  echo "publish-export: gitleaks is not installed (PUBLISH_REQUIRE_GITLEAKS=1)" >&2; exit 1
else
  echo "publish-export: no gitleaks here — secrets were NOT scanned" >&2
fi

if [ "$mode" = tar ]; then
  tar -C "$tmp/tree" -cf - .
  exit 0
fi
[ ! -e "$dest" ] || { echo "publish-export: $dest exists" >&2; exit 1; }
mkdir -p "$dest" && cp -a "$tmp/tree/." "$dest/"
git -C "$dest" init -q -b main
git -C "$dest" add -A
git -C "$dest" -c user.name="${PUBLISH_AUTHOR_NAME:-suslik}" -c user.email="${PUBLISH_AUTHOR_EMAIL:-noreply@example.invalid}" \
  commit -q -m "chore: add project skeleton"
echo "publish-export: $(git -C "$dest" ls-files | wc -l) files in $dest (one commit, no history)" >&2
