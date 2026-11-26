#!/usr/bin/env bash
# SPDX-License-Identifier: AGPL-3.0-only
# Build the pipeline's native tools into ../bin (gitignored) or into the directory given as $1:
#   getmedia, getcontacts, getchatmembers Go programs in this directory (gotd/td and bbolt; no tdl code), built with the pinned toolchain
#   tdl                     upstream iyear/tdl release, pinned version + sha256 of the archive
#
#   tools/build.sh [OUT_DIR]
#   PREBUILT=DIR tools/build.sh [OUT_DIR]
#
# PREBUILT: a release's prebuilt Go programs (<tool>-linux-<arch>, release-draft.yml builds them with
# tools/release-build.sh) and the SHA256SUMS lines that name them. Each is checked against its line
# and installed as it is, nothing is compiled; one that is missing or does not match fails the build.
#
# Uses the local `go` when there is one (GOTOOLCHAIN makes it fetch the pinned version if it
# differs), otherwise the official golang image through docker. linux/amd64 and linux/arm64:
# the two platforms whose tdl archive is pinned below. TARGETARCH (set by `docker buildx`)
# builds for the other one; the Go programs cross-compile, nothing is run.
set -euo pipefail

GO_VERSION=1.27.4
TDL_VERSION=0.20.3
TDL_SHA256_AMD64=f69fe06c17f74c30a3b894b5be05c57a1b082f56b346c994025a2301b269a718
TDL_SHA256_ARM64=8398784d5b9390d26450e3e3528e2ffd0e9fe75d374f63273d0247e7ab0378b7

HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
OUT="${1:-$HERE/../bin}"
mkdir -p "$OUT"; OUT="$(cd "$OUT" && pwd)"

[ "$(uname -s)" = Linux ] || { echo "build.sh: only linux is pinned (got $(uname -s))" >&2; exit 1; }
case "${TARGETARCH:-$(uname -m)}" in
  amd64|x86_64)  ARCH=amd64; TDL_ASSET=tdl_Linux_64bit.tar.gz; TDL_SHA256="$TDL_SHA256_AMD64" ;;
  arm64|aarch64) ARCH=arm64; TDL_ASSET=tdl_Linux_arm64.tar.gz; TDL_SHA256="$TDL_SHA256_ARM64" ;;
  *) echo "build.sh: only linux/amd64 and linux/arm64 are pinned (got ${TARGETARCH:-$(uname -m)})" >&2; exit 1 ;;
esac
TDL_URL="https://github.com/iyear/tdl/releases/download/v${TDL_VERSION}/${TDL_ASSET}"

TOOLS=(getmedia getcontacts getchatmembers)
if [ -n "${PREBUILT:-}" ]; then
  for tool in "${TOOLS[@]}"; do
    name="$tool-linux-$ARCH"
    echo "== $tool (prebuilt $name, checked against SHA256SUMS)"
    [ -f "$PREBUILT/$name" ] || { echo "build.sh: no prebuilt $name in $PREBUILT" >&2; exit 1; }
    line="$(grep -E "^[0-9a-f]{64}  $name\$" "$PREBUILT/SHA256SUMS" || true)"
    [ "$(printf '%s' "$line" | grep -c .)" = 1 ] || { echo "build.sh: SHA256SUMS has no single line for $name" >&2; exit 1; }
    (cd "$PREBUILT" && printf '%s\n' "$line" | sha256sum -c - >/dev/null) || {
      echo "build.sh: $name does not match its sha256" >&2; exit 1; }
    install -m 0755 "$PREBUILT/$name" "$OUT/$tool"
  done
fi

GOBUILD=(go build -trimpath -o)
for tool in "${TOOLS[@]}"; do
  [ -z "${PREBUILT:-}" ] || continue     # installed above
  echo "== $tool (go $GO_VERSION, linux/$ARCH)"
  if command -v go >/dev/null 2>&1; then
    (cd "$HERE/$tool" && CGO_ENABLED=0 GOOS=linux GOARCH="$ARCH" GOFLAGS=-mod=readonly GOTOOLCHAIN="go$GO_VERSION" \
       "${GOBUILD[@]}" "$OUT/$tool" .)
  elif command -v docker >/dev/null 2>&1; then
    docker run --rm -u "$(id -u):$(id -g)" \
      -e HOME=/tmp -e GOCACHE=/tmp/gocache -e GOMODCACHE=/tmp/gomod \
      -e CGO_ENABLED=0 -e GOOS=linux -e GOARCH="$ARCH" -e GOFLAGS=-mod=readonly -e GOTOOLCHAIN=local \
      -v "$HERE/$tool":/src:ro -v "$OUT":/out -w /src \
      "golang:$GO_VERSION" "${GOBUILD[@]}" "/out/$tool" .
  else
    echo "build.sh: need go or docker to build $tool" >&2; exit 1
  fi
done

echo "== tdl v$TDL_VERSION (linux/$ARCH)"
TMP="$(mktemp -d)"; trap 'rm -rf "$TMP"' EXIT
curl -fsSL "$TDL_URL" -o "$TMP/tdl.tar.gz"
echo "$TDL_SHA256  $TMP/tdl.tar.gz" | sha256sum -c - >/dev/null || {
  echo "build.sh: tdl archive sha256 mismatch ($TDL_URL)" >&2; exit 1; }
tar -xzf "$TMP/tdl.tar.gz" -C "$TMP" tdl
install -m 0755 "$TMP/tdl" "$OUT/tdl"

echo "built into $OUT:"
(cd "$OUT" && sha256sum getmedia getcontacts getchatmembers tdl)
