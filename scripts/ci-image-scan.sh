#!/usr/bin/env bash
# SPDX-License-Identifier: AGPL-3.0-only
# Scan an image built into the runner's daemon as scan/NAME:ci (.github/workflows/images.yml and
# the pull-request image job of test.yml): one Trivy JSON report (every severity, also the base
# image's), an SPDX SBOM, and the gate (scripts/ci-scan-gate.py). Writes into scan/.
#
#   TRIVY_IMAGE=... scripts/ci-image-scan.sh NAME BASE [SUMMARY_FILE]
set -euo pipefail
NAME="$1" BASE="$2" SUMMARY="${3:-/dev/null}"
: "${TRIVY_IMAGE:?the pinned Trivy image}"
mkdir -p scan trivy-cache
trivy() { docker run --rm -v /var/run/docker.sock:/var/run/docker.sock -v "$PWD/trivy-cache:/root/.cache" -v "$PWD/scan:/scan" "$TRIVY_IMAGE" "$@"; }
trivy image --quiet --scanners vuln --format json --output "/scan/$NAME.trivy.json" "scan/$NAME:ci"
trivy image --quiet --format spdx-json --output "/scan/$NAME.spdx.json" "scan/$NAME:ci"
docker pull --quiet "$BASE"
docker image inspect "$BASE" --format '{{json .RootFS.Layers}}' > "scan/$NAME.base-layers.json"
python3 scripts/ci-scan-gate.py "scan/$NAME.trivy.json" "scan/$NAME.base-layers.json" --name "$NAME" --base "$BASE" \
  --summary "$SUMMARY"
