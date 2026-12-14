#!/usr/bin/env bash
# SPDX-License-Identifier: AGPL-3.0-only
# Build the release assets: the server tarball, setup.sh and SHA256SUMS (contract §6).
#
#   SETUP_PAGE_URL=https://…/page (or SETUP_PAGE_ORIGIN=https://host) [REPO=owner/name] [IMAGES_LOCK=FILE [IMAGES_INPUTS=FILE]] [TELEGRAM_TOOLS=DIR] scripts/release-assets.sh VERSION OUTDIR
#
# TELEGRAM_TOOLS (release-draft.yml: telegram-backup/tools/release-build.sh's output) holds the Telegram
# backup's Go programs, <tool>-linux-<arch> for amd64 and arm64. Each becomes an asset listed in SHA256SUMS,
# and their lines also go into the tarball as telegram-backup/prebuilt/SHA256SUMS: setup.sh fetches the
# ones for its server and checks them against those lines, so the image installs them instead of
# compiling them (which holds about 3 GB of memory).
# IMAGES_LOCK (a full release: the digests release-draft.yml pushed) goes into the tarball as
# images.lock, so a server pulls the stack's own images by digest (scripts/images_lock.py), and
# beside it as an asset listed in SHA256SUMS. Without it a server builds them, as before.
# IMAGES_INPUTS (with IMAGES_LOCK: what each of its images is built from, scripts/image_reuse.py) is an asset
# listed in SHA256SUMS, not in the tarball: the next upstream build reads it to reuse an unchanged image.
# VERSION has no leading v. The tarball holds the public tree (scripts/publish-export.sh, with its
# gitleaks scan) under suslik-VERSION/, sorted, owner 0:0, mtime = this commit's time, gzip -n, so
# a rebuild gives the same bytes. Prints only file names and hashes.
set -euo pipefail
ROOT="$(cd "$(dirname "$(readlink -f "${BASH_SOURCE[0]}")")/.." && pwd)"
die() { echo "release-assets: $*" >&2; exit 1; }

VERSION="${1:-}"; OUT="${2:-}"
[ -n "$VERSION" ] && [ -n "$OUT" ] || { sed -n '3,19p' "$0"; exit 2; }
[[ "$VERSION" =~ ^[0-9][0-9A-Za-z.+_-]*$ ]] || die "VERSION must look like 1.2.3 (no leading v)"
# setup.sh lets the page's origin (and no other) read a new server's setup status: SETUP_PAGE_URL's
# scheme and host, or SETUP_PAGE_ORIGIN as given.
if [ -n "${SETUP_PAGE_URL:-}" ]; then
  [[ "$SETUP_PAGE_URL" =~ ^(https://[a-z0-9.-]+(:[0-9]+)?)(/[^[:space:]\'\"]*)?$ ]] || die "SETUP_PAGE_URL must be an https URL (got '${SETUP_PAGE_URL}')"
  ORIGIN="${BASH_REMATCH[1]}"
else
  ORIGIN="${SETUP_PAGE_ORIGIN:-}"
fi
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
[ ! -e "$tree/images.lock" ] || die "the export has its own images.lock; only IMAGES_LOCK may name the images"
[ ! -e "$tree/MANIFEST.sha256" ] || die "the export has its own MANIFEST.sha256; this script writes it"
if [ -n "${IMAGES_LOCK:-}" ]; then
  # exactly the images this tree builds, each by digest, all in one registry and namespace
  python3 "$tree/scripts/images_lock.py" check "$IMAGES_LOCK" --root "$tree" >&2 || die "IMAGES_LOCK is not a lock for this tree"
  install -m 0644 "$IMAGES_LOCK" "$tree/images.lock"
fi
if [ -n "${IMAGES_INPUTS:-}" ]; then
  [ -n "${IMAGES_LOCK:-}" ] || die "IMAGES_INPUTS needs IMAGES_LOCK"
  python3 "$ROOT/scripts/image_reuse.py" check "$IMAGES_INPUTS" "$IMAGES_LOCK" >&2 || die "IMAGES_INPUTS does not go with IMAGES_LOCK"
fi

mkdir -p "$tmp/out"
# The Telegram backup's prebuilt Go tools: exactly these files, none empty.
TG_TOOLS=()
for arch in amd64 arm64; do for tool in getmedia getcontacts getchatmembers tdl; do TG_TOOLS+=("$tool-linux-$arch"); done; done
[ ! -e "$tree/telegram-backup/prebuilt" ] || die "the export has its own telegram-backup/prebuilt; only TELEGRAM_TOOLS may fill it"
if [ -n "${TELEGRAM_TOOLS:-}" ]; then
  [ -d "$TELEGRAM_TOOLS" ] || die "TELEGRAM_TOOLS is not a directory"
  extra="$(find "$TELEGRAM_TOOLS" -mindepth 1 -printf '%P\n' | sort | comm -23 - <(printf '%s\n' "${TG_TOOLS[@]}" | sort))"
  [ -z "$extra" ] || die "TELEGRAM_TOOLS has files that are not the tools: $(echo $extra)"
  for a in "${TG_TOOLS[@]}"; do
    [ -s "$TELEGRAM_TOOLS/$a" ] || die "TELEGRAM_TOOLS has no $a"
    install -m 0755 "$TELEGRAM_TOOLS/$a" "$tmp/out/$a"
  done
  mkdir -p "$tree/telegram-backup/prebuilt"
  (cd "$tmp/out" && sha256sum "${TG_TOOLS[@]}") > "$tree/telegram-backup/prebuilt/SHA256SUMS"
fi

# setup.sh: fill the placeholders, then refuse any that is left.
printf '%s\n' "$VERSION" > "$tree/VERSION"
# MANIFEST.sha256, written last: every file and link of the tree with its sha256, so an update knows which
# files are the release's and that none was changed on the server (scripts/update_release.py). Inside the
# tarball, so the checksum setup.sh carries covers it.
python3 "$ROOT/scripts/update_release.py" manifest "$tree" > "$tree/MANIFEST.sha256" || die "could not write MANIFEST.sha256"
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
assets=("suslik-$VERSION.tar.gz" setup.sh)
if [ -f "$tree/images.lock" ]; then cp "$tree/images.lock" "$tmp/out/images.lock"; assets+=(images.lock); fi
if [ -n "${IMAGES_INPUTS:-}" ]; then install -m 0644 "$IMAGES_INPUTS" "$tmp/out/images.inputs"; assets+=(images.inputs); fi
[ -z "${TELEGRAM_TOOLS:-}" ] || assets+=("${TG_TOOLS[@]}")
(cd "$tmp/out" && sha256sum "${assets[@]}" > SHA256SUMS)

mkdir -p "$OUT"
for a in "${assets[@]}" SHA256SUMS; do cp "$tmp/out/$a" "$OUT/"; done
chmod 755 "$OUT/setup.sh"
cat "$OUT/SHA256SUMS"
