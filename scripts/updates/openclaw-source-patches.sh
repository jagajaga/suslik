#!/usr/bin/env bash
# SPDX-License-Identifier: AGPL-3.0-only
# Build OpenClaw from its own source with the installation's source patches (scripts/image_patches.py says what one
# is), for an image that is built FROM it: openclaw-browser/build.sh calls this before it builds the derived image.
#
#   openclaw-source-patches.sh BASE PATCHES_DIR [--check]
#
#   BASE         upstream's image, e.g. ghcr.io/openclaw/openclaw:2026.11.4. Its labels name the exact commit
#                (org.opencontainers.image.revision); that commit's source is what gets patched.
#   PATCHES_DIR  the folder with the `series` file and one folder per patch.
#   --check      apply, build and test, keep no image (the assistant's proposals, selfadmin/imagepatch.py).
#
# Prints one "IMAGE-PATCH <name>: applied|skipped-upstream-has-it|failed[: why]" line per patch, then on the last
# line of stdout the image to build FROM: BASE itself when no patch applies (an empty series, or upstream has them
# all), else mybot/openclaw-patched:<version>-<hash>, which is BASE with /app/dist and /app/extensions replaced by
# the ones built from the patched source. Exit 1 when a patch does not apply, a test fails or the build fails.
#
# How, and where the network is:
#   1. the source of exactly BASE's commit, fetched with git (upstream's content only; cached per commit);
#   2. every patch in order, in a container made from BASE with no network, no capabilities, only the copy of the
#      source writable. A patch may only change source files (image_patches.py changeable), never a manifest, the
#      lockfile or a build script, so the steps below that install dependencies do what upstream's do;
#   3. upstream's own Dockerfile up to its `runtime-assets` stage (the dist and extensions its image ships), with
#      every RUN that can see patched source cut off from the network (image_patches.py dockerfile), plus one stage
#      that runs the applied patches' tests and the tests of every extension they touched (vitest, no network). A
#      patch's own test must pass; a touched extension's failing test counts unless it passes alone (flaky on a busy
#      host) or fails on upstream's own files too (image_patches.py run-tests), and each one is named in the output;
#   4. BASE with that dist and those extensions: upstream's node_modules, scripts and labels stay as released.
set -euo pipefail

BASE="${1:?usage: openclaw-source-patches.sh BASE PATCHES_DIR [--check]}"
PATCHES="$(cd "${2:?usage: openclaw-source-patches.sh BASE PATCHES_DIR [--check]}" && pwd)"
CHECK="${3:-}"
HERE="$(cd "$(dirname "$(readlink -f "${BASH_SOURCE[0]}")")" && pwd)"
RULES="$HERE/../image_patches.py"
REPO="${OPENCLAW_SOURCE_REPO:-https://github.com/openclaw/openclaw.git}"
CACHE="${OPENCLAW_SOURCE_CACHE:-$HOME/.cache/openclaw-source}"
BUILDER="${OPENCLAW_PATCH_BUILDER:-suslik-openclaw-patches}"
MEMORY="${OPENCLAW_PATCH_BUILD_MEMORY:-12g}"
CPUS="${OPENCLAW_PATCH_BUILD_CPUS:-4}"
die() { echo "IMAGE-PATCH series: failed: $1" >&2; exit 1; }

# An empty layer: upstream's image as it is.
if [ -z "$(sed -e 's/#.*//' -e '/^[[:space:]]*$/d' "$PATCHES/series" 2>/dev/null)" ]; then
  echo "$BASE"; exit 0
fi
python3 "$RULES" validate "$PATCHES" >&2 || die "a patch does not meet the rules (above)"

docker image inspect "$BASE" >/dev/null 2>&1 || docker pull -q "$BASE" >/dev/null || die "could not pull $BASE"
label() { docker image inspect -f "{{index .Config.Labels \"$1\"}}" "$BASE"; }
REV="$(label org.opencontainers.image.revision)"
VERSION="$(label org.opencontainers.image.version)"
[[ $REV =~ ^[0-9a-f]{40}$ ]] || die "$BASE names no source commit (org.opencontainers.image.revision)"
[[ $VERSION =~ ^[0-9]{4}\.[0-9]{1,2}\.[0-9]{1,3}$ ]] || die "$BASE names no version"
BUILT_AT="$(docker run --rm --network none --entrypoint node "$BASE" -p 'require("/app/dist/build-info.json").builtAt' 2>/dev/null || true)"

# The same commit, patches and rules give the same image: built before (here, or elsewhere and loaded), it is used.
HASH="$( (echo "$REV"; sha256sum "$RULES" "$HERE/$(basename "$0")" | cut -d' ' -f1
          cd "$PATCHES" && find . -type f ! -name '*.bak-*' ! -name '*~' ! -name '*.orig' -print0 | sort -z | xargs -0 sha256sum) \
  | sha256sum | cut -c1-12)"
PATCHED="mybot/openclaw-patched:$VERSION-$HASH"
if [ "$CHECK" != "--check" ] && docker image inspect "$PATCHED" >/dev/null 2>&1 \
    && [ "$(docker image inspect -f '{{index .Config.Labels "org.opencontainers.image.revision"}}' "$PATCHED")" = "$REV" ]; then
  docker run --rm --network none --entrypoint cat "$PATCHED" /app/.suslik-image-patches.txt   # the states it was built with
  echo "$PATCHED"; exit 0
fi

# 1. The source of exactly that commit.
mkdir -p "$CACHE"
SRC_CACHE="$CACHE/$REV"
if [ "$(git -C "$SRC_CACHE" rev-parse -q --verify HEAD 2>/dev/null)" != "$REV" ]; then
  rm -rf "$SRC_CACHE.tmp" && git init -q "$SRC_CACHE.tmp"
  git -C "$SRC_CACHE.tmp" fetch -q --depth 1 "$REPO" "$REV" || die "could not fetch OpenClaw's source at $REV"
  git -C "$SRC_CACHE.tmp" -c advice.detachedHead=false checkout -q FETCH_HEAD
  [ "$(git -C "$SRC_CACHE.tmp" rev-parse HEAD)" = "$REV" ] || die "the fetched source is not $REV"
  rm -rf "$SRC_CACHE" && mv "$SRC_CACHE.tmp" "$SRC_CACHE"
fi
WORK="$(mktemp -d "${TMPDIR:-/tmp}/openclaw-patches.XXXXXX")"
trap 'rm -rf "$WORK"' EXIT
git clone -q --shared --no-checkout "$SRC_CACHE" "$WORK/src"
git -C "$WORK/src" -c advice.detachedHead=false checkout -q "$REV"
mkdir -p "$WORK/rules" && cp "$RULES" "$WORK/rules/image_patches.py"

# 2. The patches, in order, with no network.
sandbox() {
  docker run --rm --network none --cap-drop ALL --security-opt no-new-privileges:true --read-only \
    --memory 2g --pids-limit 512 --user "$(id -u):$(id -g)" --tmpfs /tmp:size=256m,mode=1777 -e HOME=/tmp \
    -e GIT_CONFIG_COUNT=1 -e GIT_CONFIG_KEY_0=safe.directory -e GIT_CONFIG_VALUE_0='*' \
    --label "suslik.purpose=openclaw-source-patches" \
    -v "$WORK/src:/src" -v "$PATCHES:/patches:ro" -v "$WORK/rules:/rules:ro" \
    --entrypoint python3 "$BASE" /rules/image_patches.py "$@"
}
set +e
sandbox apply /patches /src | tee "$WORK/states.txt"
applied=${PIPESTATUS[0]}
set -e
[ "$applied" -eq 0 ] || exit 1
if ! grep -q '"state": "applied"' "$WORK/src/.image-patches.json"; then
  echo "$BASE"; exit 0                                  # upstream has every one of them
fi
# The plan (the patches' own tests, the touched extensions' suites, upstream's copy of each changed file) and the
# runner that sorts a suite's failures before they count (image_patches.py run-tests), both in the build context.
sandbox tests /patches /src >&2 || die "the patches' tests are not in the source"
cp "$RULES" "$WORK/src/.suslik-image-patches.py"

# 3. Upstream's build, offline from the patched source on, and the tests.
python3 "$RULES" dockerfile "$WORK/src/Dockerfile" > "$WORK/src/Dockerfile.suslik"
cat >> "$WORK/src/Dockerfile.suslik" <<'EOF'

FROM build AS suslik-patch-tests
RUN --network=none python3 .suslik-image-patches.py run-tests .suslik-patch-tests.json

FROM runtime-assets AS suslik-patched
COPY --from=suslik-patch-tests /tmp/suslik-patch-tests-passed /tmp/suslik-patch-tests-passed
EOF
# The plugin selection upstream's release images are built with, as that commit's own release workflow names it
# (OPENCLAW_EXTENSIONS=...): another selection gives another dist.
RELEASE_EXTENSIONS="${OPENCLAW_RELEASE_EXTENSIONS:-$(sed -n 's/^[[:space:]]*OPENCLAW_EXTENSIONS=\([A-Za-z0-9,_-]*\)[[:space:]]*$/\1/p' \
  "$WORK/src/.github/workflows/docker-release-prepare.yml" 2>/dev/null | head -n 1)}"
docker buildx inspect "$BUILDER" >/dev/null 2>&1 || docker buildx create --name "$BUILDER" --driver docker-container \
  --driver-opt "memory=$MEMORY" --driver-opt "memory-swap=$MEMORY" \
  --driver-opt "cpu-period=100000" --driver-opt "cpu-quota=$((CPUS * 100000))" >/dev/null
ASSETS="mybot/openclaw-patched-assets:$VERSION-$HASH"
OUT=(--output type=cacheonly)
[ "$CHECK" = "--check" ] || OUT=(--load -t "$ASSETS")
echo "==> Building OpenClaw $VERSION from source with the patches (upstream's Dockerfile, offline after the source)" >&2
docker buildx build --builder "$BUILDER" --progress plain -f "$WORK/src/Dockerfile.suslik" --target suslik-patched \
  --build-arg "GIT_COMMIT=$REV" --build-arg "OPENCLAW_DOCKER_BUILD_VERSION=$VERSION" --build-arg GITHUB_ACTIONS=true \
  --build-arg "OPENCLAW_EXTENSIONS=$RELEASE_EXTENSIONS" \
  ${BUILT_AT:+--build-arg "OPENCLAW_BUILD_TIMESTAMP=$BUILT_AT"} \
  "${OUT[@]}" "$WORK/src" >&2 || die "the build or a test failed with the patches (above)"
[ "$CHECK" = "--check" ] && { echo "$BASE"; exit 0; }

# 4. Upstream's image with the patched dist and extensions.
mkdir -p "$WORK/final"
grep -h '^IMAGE-PATCH ' "$WORK/states.txt" > "$WORK/final/image-patches.txt"
# Which tests failed and what each was taken for (flaky, fails upstream): in the build output and in the image.
docker run --rm --network none --entrypoint cat "$ASSETS" /tmp/suslik-patch-tests-passed > "$WORK/final/patch-tests.txt" \
  || die "the build did not keep the tests' report"
cat "$WORK/final/patch-tests.txt" >&2
cat > "$WORK/final/Dockerfile" <<EOF
FROM $ASSETS AS assets
FROM $BASE
USER root
RUN rm -rf /app/dist /app/extensions
COPY --from=assets --chown=node:node /app/dist /app/dist
COPY --from=assets --chown=node:node /app/extensions /app/extensions
COPY image-patches.txt /app/.suslik-image-patches.txt
COPY patch-tests.txt /app/.suslik-patch-tests.txt
USER node
EOF
docker build -q --network none -t "$PATCHED" "$WORK/final" >/dev/null || die "could not put the patched build into $BASE"
docker rmi "$ASSETS" >/dev/null 2>&1 || true
echo "$PATCHED"
