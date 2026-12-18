#!/usr/bin/env bash
# SPDX-License-Identifier: AGPL-3.0-only
# The Telegram backup's Go programs as release assets (contract §6), reproducibly:
#
#   telegram-backup/tools/release-build.sh OUT_DIR
#
# Builds getmedia, getcontacts, getchatmembers and tdl for linux/amd64 and linux/arm64 in the golang image the
# Dockerfile pins (CGO_ENABLED=0, -trimpath), twice and offline after `go mod download`, and fails unless
# both builds give the same bytes. OUT_DIR gets <tool>-linux-<arch>, from the first build. With them a
# server builds the telegram-backup image without compiling (PREBUILT in tools/build.sh): compiling holds
# about 3 GB of memory, more than a 4 GB server has to spare. `scripts/dev go` runs the same build.
# Needs docker. Prints the sha256 of each file.
set -euo pipefail

HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
OUT="${1:?usage: release-build.sh OUT_DIR}"
mkdir -p "$OUT"; OUT="$(cd "$OUT" && pwd)"
# the toolchain the image compiles with, so a prebuilt program is the one the image would have built
GO_IMAGE="$(sed -n 's/^FROM --platform=\$BUILDPLATFORM \(golang:[^ ]*@sha256:[0-9a-f]\{64\}\) AS .*/\1/p' "$HERE/../Dockerfile")"
[ "$(printf '%s\n' "$GO_IMAGE" | grep -c .)" = 1 ] || { echo "release-build.sh: no single pinned golang image in the Dockerfile" >&2; exit 1; }

# In CI: the runners' slice on the CI box, 6 cores, named by its job, which removes it by that name however it
# ends (scripts/dev, cmd_go, says why).
docker run --rm ${GITHUB_RUN_ID:+--label "suslik.ci=$GITHUB_RUN_ID"} ${GITHUB_RUN_ID:+--cgroup-parent ghr-jobs.slice --cpus 6 --init --name "go-build-${GITHUB_JOB:-job}-$GITHUB_RUN_ID-$GITHUB_RUN_ATTEMPT"} -u "$(id -u):$(id -g)" -v "$HERE:/src:ro" -v "$OUT:/out" \
  -e HOME=/tmp -e GOCACHE=/tmp/gocache -e GOMODCACHE=/tmp/gomod -e GOFLAGS=-mod=readonly -e CGO_ENABLED=0 \
  "$GO_IMAGE" sh -ec '
    tools="getmedia getcontacts getchatmembers tdl"
    for tool in $tools; do (cd /src/$tool && go mod download); done
    export GOPROXY=off GOSUMDB=off GOTOOLCHAIN=local
    for run in 1 2; do
      rm -rf /tmp/gocache           # the second build compiles again, it does not reuse the first
      for arch in amd64 arm64; do for tool in $tools; do
        (cd /src/$tool && GOOS=linux GOARCH=$arch go build -trimpath -o /tmp/out-$run/$tool-linux-$arch .)
      done; done
    done
    (cd /tmp/out-1 && sha256sum *) > /tmp/1.sum; (cd /tmp/out-2 && sha256sum *) > /tmp/2.sum
    cmp /tmp/1.sum /tmp/2.sum || { echo "release-build.sh: two builds gave different bytes" >&2; exit 1; }
    cp /tmp/out-1/* /out/ && cat /tmp/1.sum'
