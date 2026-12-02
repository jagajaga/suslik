#!/usr/bin/env bash
# SPDX-License-Identifier: AGPL-3.0-only
# Build the pipeline's native tools into ../bin (gitignored) or into the directory given as $1:
#   getmedia, getcontacts, getchatmembers Go programs in this directory (gotd/td and bbolt; no tdl code), built with the pinned toolchain
#   tdl                     the export tool, iyear/tdl at the version tdl/go.mod pins (go.sum checks it), built
#                           here with a main that presents the owner's own Telegram application (tdl/main.go)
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
# the two platforms a release ships prebuilt. TARGETARCH (set by `docker buildx`)
# builds for the other one; the Go programs cross-compile, nothing is run.
set -euo pipefail

GO_VERSION=1.27.4

HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
OUT="${1:-$HERE/../bin}"
mkdir -p "$OUT"; OUT="$(cd "$OUT" && pwd)"

[ "$(uname -s)" = Linux ] || { echo "build.sh: only linux is pinned (got $(uname -s))" >&2; exit 1; }
case "${TARGETARCH:-$(uname -m)}" in
  amd64|x86_64)  ARCH=amd64 ;;
  arm64|aarch64) ARCH=arm64 ;;
  *) echo "build.sh: only linux/amd64 and linux/arm64 are pinned (got ${TARGETARCH:-$(uname -m)})" >&2; exit 1 ;;
esac
TOOLS=(getmedia getcontacts getchatmembers tdl)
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

echo "built into $OUT:"
(cd "$OUT" && sha256sum "${TOOLS[@]}")
