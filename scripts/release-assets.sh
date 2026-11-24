#!/usr/bin/env bash
# SPDX-License-Identifier: AGPL-3.0-only
# Build the release assets: the server tarball, setup.sh and SHA256SUMS (contract §6).
#
#   SETUP_PAGE_ORIGIN=https://… [REPO=owner/name] scripts/release-assets.sh VERSION OUTDIR
#
# VERSION has no leading v. The tarball holds the public tree (scripts/publish-export.sh, with its
# gitleaks scan) under suslik-VERSION/, sorted, owner 0:0, mtime = this commit's time, gzip -n, so
# a rebuild gives the same bytes. Prints only file names and hashes.
set -euo pipefail
ROOT="$(cd "$(dirname "$(readlink -f "${BASH_SOURCE[0]}")")/.." && pwd)"
die() { echo "release-assets: $*" >&2; exit 1; }

VERSION="${1:-}"; OUT="${2:-}"
[ -n "$VERSION" ] && [ -n "$OUT" ] || { sed -n '3,9p' "$0"; exit 2; }
[[ "$VERSION" =~ ^[0-9][0-9A-Za-z.+_-]*$ ]] || die "VERSION must look like 1.2.3 (no leading v)"
ORIGIN="${SETUP_PAGE_ORIGIN:-}"
[[ "$ORIGIN" =~ ^https://[a-z0-9.-]+(:[0-9]+)?$ ]] || die "SETUP_PAGE_ORIGIN must be https://host[:port] (got '${ORIGIN}')"
REPO="${REPO:-${GITHUB_REPOSITORY:-}}"
[[ "$REPO" =~ ^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$ ]] || die "REPO (or GITHUB_REPOSITORY) must be owner/name"

tmp="$(mktemp -d)"; trap 'rm -rf "$tmp"' EXIT
tree="$tmp/suslik-$VERSION"

if [ "${RELEASE_ASSETS_TEST:-}" = 1 ] && [ -n "${RELEASE_ASSETS_EXPORT_DIR:-}" ]; then
  # Test override: a small fixture tree instead of the full export.
  cp -a "$RELEASE_ASSETS_EXPORT_DIR" "$tree"
  epoch="${SOURCE_DATE_EPOCH:?}"
  if command -v gitleaks >/dev/null 2>&1; then
    cfg=(); [ ! -f "$tree/.gitleaks.toml" ] || cfg=(-c .gitleaks.toml)
    (cd "$tree" && gitleaks dir . --no-banner --redact --exit-code 1 "${cfg[@]}") >&2 \
      || die "gitleaks found a secret in the export"
  fi
else
  epoch="$(git -C "$ROOT" log -1 --format=%ct HEAD)"
  mkdir "$tree"
  PUBLISH_REQUIRE_GITLEAKS=1 "$ROOT/scripts/publish-export.sh" --tar | tar -x -C "$tree" \
    || die "the public export failed (a gitleaks finding fails it)"
fi

if [ -n "$(find "$tree" -iname '*firebase-adminsdk*.json' -print -quit)" ]; then
  die "the export contains a Firebase key (*firebase-adminsdk*.json); no Firebase key may ship (contract §9)"
fi
[ -f "$tree/scripts/setup.sh.in" ] || die "scripts/setup.sh.in is not in the export"

# setup.sh: fill the placeholders, then refuse any that is left.
mkdir -p "$tmp/out"
printf '%s\n' "$VERSION" > "$tree/VERSION"
find "$tree" -exec touch -h -d "@$epoch" {} +
tar -C "$tmp" --sort=name --owner=0 --group=0 --numeric-owner --mtime="@$epoch" --format=gnu \
  -cf - "suslik-$VERSION" | gzip -n -9 > "$tmp/out/suslik-$VERSION.tar.gz"
tb_sha="$(sha256sum "$tmp/out/suslik-$VERSION.tar.gz" | cut -d' ' -f1)"

SED_VERSION="$VERSION" SED_SHA="$tb_sha" SED_REPO="$REPO" SED_ORIGIN="$ORIGIN" python3 - \
  "$tree/scripts/setup.sh.in" "$tmp/out/setup.sh" <<'PY'
import os, re, sys
text = open(sys.argv[1], encoding="utf-8").read()
for key, env in (("VERSION", "SED_VERSION"), ("TARBALL_SHA256", "SED_SHA"), ("REPO", "SED_REPO"),
                 ("SETUP_PAGE_ORIGIN", "SED_ORIGIN")):
    text = text.replace("@%s@" % key, os.environ[env])
left = sorted(set(re.findall(r"@[A-Z][A-Z0-9_]*@", text)))
if left:
    sys.exit("release-assets: placeholders left in setup.sh: " + " ".join(left))
open(sys.argv[2], "w", encoding="utf-8").write(text)
PY
chmod 755 "$tmp/out/setup.sh"
(cd "$tmp/out" && sha256sum "suslik-$VERSION.tar.gz" setup.sh > SHA256SUMS)

mkdir -p "$OUT"
cp "$tmp/out/suslik-$VERSION.tar.gz" "$tmp/out/setup.sh" "$tmp/out/SHA256SUMS" "$OUT/"
chmod 755 "$OUT/setup.sh"
cat "$OUT/SHA256SUMS"
