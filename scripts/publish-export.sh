#!/usr/bin/env bash
# SPDX-License-Identifier: AGPL-3.0-only
# Build the public tree: the tracked files at HEAD minus config/publish-exclude.txt, as a
# fresh git repository with one commit and no history.
#
#   scripts/publish-export.sh DEST             DEST must not exist
#   scripts/publish-export.sh --tar            write the tree as a tar stream to stdout (no git)
#
# It then scans the result for this installation's values (the same scan as
# tests/test_no_owner_literals.py, with no allow-list) and fails when it finds one. On a
# machine without config/instance.env only the generic patterns (home paths, container
# names) can be checked, and it says so. Then it looks for other people: every name, address,
# phone number and id the installation's people registry, roster and contact files know
# (scripts/name-audit.py --strict; skipped, with a note, on a machine that has none of them).
# Never push the source repository itself: docs/PUBLISH_CHECKLIST.md.
set -euo pipefail
ROOT="$(cd "$(dirname "$(readlink -f "${BASH_SOURCE[0]}")")/.." && pwd)"
LIST="$ROOT/config/publish-exclude.txt"
mode=dir; dest="${1:-}"
[ "$dest" = --tar ] && mode=tar
[ -n "$dest" ] || { sed -n '3,16p' "$0"; exit 2; }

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

MYBOT_EXPORT_TREE="$tmp/tree" python3 - "$ROOT" >&2 <<'PY'
import importlib.util, os, sys, types
root, tree = sys.argv[1], os.environ["MYBOT_EXPORT_TREE"]
try:
    import pytest  # noqa: F401
except ImportError:
    # The scan lives in the guard test; without pytest installed, give it the two names it
    # touches at import time.
    same = lambda *a, **k: (lambda f: f)
    sys.modules["pytest"] = types.SimpleNamespace(mark=types.SimpleNamespace(parametrize=same), skip=lambda *a, **k: None)
sys.path.insert(0, os.path.join(root, "config"))
spec = importlib.util.spec_from_file_location("guard", os.path.join(root, "tests", "test_no_owner_literals.py"))
guard = importlib.util.module_from_spec(spec); spec.loader.exec_module(guard)
tokens = guard.all_tokens()
from pathlib import Path
holder = guard.copyright_holder(Path(tree))     # published on purpose, in the licence files only
token_re = guard.token_regex(tokens) if tokens else None
# These two list names and paths on purpose: the lexicon of given names, and the guard's own self-test.
skip = {"openclaw/skills/people-registry/people_names.py", "tests/test_no_owner_literals.py"}
problems, texts = [], {}
for dirpath, _, files in os.walk(tree):
    for name in files:
        rel = os.path.relpath(os.path.join(dirpath, name), tree)
        try:
            texts[rel] = open(os.path.join(dirpath, name), encoding="utf-8").read()
        except (UnicodeDecodeError, OSError):
            continue
        if rel in skip:
            continue
        text = guard.published_on_purpose(rel, texts[rel], holder)
        problems += [f"{rel}:{n}: {what}" for n, what, _found in guard.scan(text, token_re)]
if holder:
    problems += [f"{rel}:0: the copyright holder's name outside {', '.join(guard.COPYRIGHT_FILES)}"
                 for rel in guard.holder_mentions(sorted(texts), holder, texts.get)]
if not tokens:
    print("publish-export: no config/instance.env here — only home paths and container names were checked")
if problems:
    print(f"publish-export: {len(problems)} instance value(s) in the export (file:line: kind):")
    print("\n".join(sorted(problems)[:60]))
    sys.exit(1)
print(f"publish-export: scan clean ({sum(len(f) for _, _, f in os.walk(tree))} files)")
PY

rc=0; python3 "$ROOT/scripts/name-audit.py" --tree "$tmp/tree" --strict >&2 || rc=$?
case $rc in
  0) ;;
  3) echo "publish-export: no people registry here — third parties' names were NOT checked" >&2 ;;
  *) echo "publish-export: the export names people this installation knows (above, masked)" >&2; exit 1 ;;
esac

# The keyed deny-list (.public-safety/deny.hmac): private terms that must never be published,
# checked without the registry, so it works on any machine and in CI. Its hashes are HMACs under
# the owner's key, read from PUBLIC_SAFETY_KEY or the file PUBLIC_SAFETY_KEY_FILE names; without
# a key the list cannot be checked, and PUBLIC_SAFETY_REQUIRE_KEY=1 makes that fatal. It lists
# files with `git ls-files`: give it a throw-away index over the tree, outside the tree.
if [ -n "${PUBLIC_SAFETY_KEY:-}" ] || [ -n "${PUBLIC_SAFETY_KEY_FILE:-}" ]; then
  GIT_DIR="$tmp/scan.git" GIT_WORK_TREE="$tmp/tree" git init -q
  GIT_DIR="$tmp/scan.git" GIT_WORK_TREE="$tmp/tree" git add -A -f
  rc=0; GIT_DIR="$tmp/scan.git" GIT_WORK_TREE="$tmp/tree" python3 "$ROOT/scripts/check_public_safety.py" --root "$tmp/tree" >&2 || rc=$?
  case $rc in
    0) echo "publish-export: deny-list clean ($(grep -cvE '^(#|key-id )' "$tmp/tree/.public-safety/deny.hmac") terms)" >&2 ;;
    1) echo "publish-export: the export holds a term from .public-safety/deny.hmac (above)" >&2; exit 1 ;;
    *) echo "publish-export: the deny-list check could not run (above)" >&2; exit 1 ;;
  esac
elif [ "${PUBLIC_SAFETY_REQUIRE_KEY:-}" = 1 ]; then
  echo "publish-export: no PUBLIC_SAFETY_KEY or PUBLIC_SAFETY_KEY_FILE (PUBLIC_SAFETY_REQUIRE_KEY=1)" >&2; exit 1
else
  echo "publish-export: no PUBLIC_SAFETY_KEY here — the deny-list was NOT checked" >&2
fi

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
