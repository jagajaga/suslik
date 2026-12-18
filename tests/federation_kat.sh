#!/usr/bin/env bash
# SPDX-License-Identifier: AGPL-3.0-only
# RFC 9420's interop vectors against the exact MLS library federation/ pins (docs/CIRCLES.md §10, §16.5):
#
#   1. openmls at its release tag, fetched by commit. The tag must still name that commit, and
#      federation/Cargo.lock must pin the version that commit's openmls/Cargo.toml says.
#   2. The MLS working group's vectors (mlswg/mls-implementations, test-vectors/) at a pinned commit. For every
#      file name both trees have, the working group's file replaces openmls's own copy, and the copy openmls
#      builds is then checked byte-identical to it. openmls carries regenerations of its own for some
#      (crypto-basics, message-protection, psk_secret, transcript-hashes) and reformatted copies of others
#      (deserialization, tree-operations): what runs here is the working group's text, not openmls's.
#   3. openmls's own known-answer tests over those files (the vectors are compiled in, so the swap comes first),
#      with the libcrux provider federation uses, the post-quantum ciphersuites feature it enables and every
#      ciphersuite, in the pinned Rust image, capped. Every vector family below must have run and passed.
#
#   tests/federation_kat.sh          a fresh scratch directory, removed at the end
#   FEDERATION_KAT_DIR=DIR ...       keep the clones and the cargo cache in DIR (CI: the job's RUNNER_TEMP)
#   FEDERATION_CPUS, FEDERATION_MEMORY   the container's caps (default 4 CPUs, 8g)
#
# Moving openmls (federation/Cargo.toml) means moving OPENMLS_TAG and OPENMLS_COMMIT here in the same change:
# the lock check below fails until they agree.
set -euo pipefail
ROOT="$(cd "$(dirname "$(readlink -f "${BASH_SOURCE[0]}")")/.." && pwd)"

OPENMLS_REPO=https://github.com/openmls/openmls.git
OPENMLS_TAG=v0.9.2
OPENMLS_COMMIT=8a8f83b4b61fc45f28facec25e914992b3465de6
MLSWG_REPO=https://github.com/mlswg/mls-implementations.git
MLSWG_COMMIT=66e31c515528f7e69c4ad440fcedb733f4b0bf33    # main, 2026-11-24
# the builder federation/Dockerfile pins: the toolchain the service itself is built with
RUST_IMAGE="$(sed -n 's/^FROM \(rust:[^ ]*@sha256:[0-9a-f]\{64\}\) AS build$/\1/p' "$ROOT/federation/Dockerfile")"
FEATURES=libcrux-provider,draft-ietf-mls-pq-ciphersuites,all-ciphersuites
# The vector families that must have run: a test path fragment | the files it reads.
FAMILIES=(
  "kat_treemath::read_test_vectors_tm|tree-math"
  "kat_crypto_basics::read_test_vectors|crypto-basics"
  "kat_vl::read_test_vectors_deserialize|deserialization"
  "secret_tree::read_test_vectors_st|secret-tree"
  "kat_message_protection::read_test_vectors_mp|message-protection"
  "key_schedule::read_test_vectors_key_schedule|key-schedule"
  "psk_secret::read_test_vectors_ps|psk_secret"
  "kat_tree_validation::read_test_vectors_tree_validation|tree-validation"
  "kat_tree_operations::read_test_vectors_tree_operations|tree-operations"
  "kat_treekem::read_test_vectors_treekem|treekem"
  "transcript_hashes::read_test_vectors_transcript|transcript-hashes"
  "messages::read_test_vectors_messages|messages"
  "welcome::test_read_vectors|welcome"
  "passive_client::test_read_vectors|passive-client-welcome passive-client-handling-commit passive-client-random"
)

[ -n "$RUST_IMAGE" ] || { echo "federation_kat: no pinned rust builder in federation/Dockerfile" >&2; exit 1; }
say() { printf '\n== %s ==\n' "$*"; }
die() { echo "federation_kat: $*" >&2; exit 1; }

if [ -n "${FEDERATION_KAT_DIR:-}" ]; then
  work="$FEDERATION_KAT_DIR"; mkdir -p "$work"
else
  work="$(mktemp -d)"
  # shellcheck disable=SC2064  # expand now
  trap "rm -rf '$work'" EXIT
fi

# A repository at exactly one commit, fetched by that commit (a moved tag or branch cannot change it).
fetch() {   # dir url commit
  local dir="$1" url="$2" commit="$3"
  if [ "$(git -C "$dir" rev-parse -q --verify HEAD 2>/dev/null)" != "$commit" ]; then
    rm -rf "$dir"
    git init -q "$dir"
    git -C "$dir" fetch -q --depth 1 "$url" "$commit"
    git -C "$dir" -c advice.detachedHead=false checkout -q FETCH_HEAD
  fi
  git -C "$dir" checkout -q -- .            # undo the previous run's swap
  [ "$(git -C "$dir" rev-parse HEAD)" = "$commit" ] || die "$url is not at $commit"
}

say "openmls $OPENMLS_TAG ($OPENMLS_COMMIT) and the working group's vectors ($MLSWG_COMMIT)"
tagged="$(git ls-remote "$OPENMLS_REPO" "refs/tags/$OPENMLS_TAG^{}" "refs/tags/$OPENMLS_TAG" | sort -k2 | awk 'END { print $1 }')"
[ "$tagged" = "$OPENMLS_COMMIT" ] || die "$OPENMLS_TAG names $tagged now, not $OPENMLS_COMMIT"
fetch "$work/openmls" "$OPENMLS_REPO" "$OPENMLS_COMMIT"
fetch "$work/mlswg" "$MLSWG_REPO" "$MLSWG_COMMIT"

version="$(sed -n 's/^version = "\(.*\)"$/\1/p' "$work/openmls/openmls/Cargo.toml" | head -1)"
locked="$(awk '/^\[\[package\]\]/ { n = "" } /^name = "openmls"$/ { n = 1; next } n && /^version = / { gsub(/"/, "", $3); print $3; exit }' \
  "$ROOT/federation/Cargo.lock")"
[ -n "$version" ] && [ "$version" = "$locked" ] \
  || die "federation/Cargo.lock pins openmls $locked, $OPENMLS_TAG is openmls $version: move both together"
echo "federation/Cargo.lock pins openmls $locked = $OPENMLS_TAG ($OPENMLS_COMMIT)"

say "the working group's vectors in place of openmls's copies"
ours="$work/openmls/openmls/test_vectors"
theirs="$work/mlswg/test-vectors"
shared=0
for f in "$theirs"/*.json; do
  n="$(basename "$f")"
  [ -f "$ours/$n" ] || continue
  if cmp -s "$f" "$ours/$n"; then state=same; else state=replaced; fi
  cp "$f" "$ours/$n"
  cmp -s "$f" "$ours/$n" || die "$n is not the working group's after the copy"
  printf '  %-36s %-9s sha256 %s\n' "$n" "$state" "$(sha256sum < "$ours/$n" | cut -c1-16)"
  shared=$((shared + 1))
done
for fam in "${FAMILIES[@]}"; do
  for n in ${fam#*|}; do
    [ -f "$theirs/$n.json" ] || die "the working group has no $n.json at $MLSWG_COMMIT"
    cmp -s "$theirs/$n.json" "$ours/$n.json" || die "$n.json differs from the working group's"
  done
done
echo "$shared files shared with the working group; every one openmls builds is byte-identical to it"

say "openmls's known-answer tests (features $FEATURES), in $RUST_IMAGE"
mkdir -p "$work/cargo/home" "$work/cargo/target"
name="federation-kat-${GITHUB_RUN_ID:-dev}-${GITHUB_RUN_ATTEMPT:-$$}"
log="$work/kat.log"
filters=(read_test_vectors passive_client::test_read_vectors welcome::test_read_vectors)
set +e
docker run ${GITHUB_RUN_ID:+--label "suslik.ci=$GITHUB_RUN_ID"} ${GITHUB_RUN_ID:+--cgroup-parent ghr-jobs.slice} --rm --name "$name" --cpus "${FEDERATION_CPUS:-4}" --memory "${FEDERATION_MEMORY:-8g}" \
  --user "$(id -u):$(id -g)" -e HOME=/tmp -e CARGO_HOME=/cargo/home -e CARGO_TARGET_DIR=/cargo/target -e CARGO_TERM_COLOR=never \
  -e CARGO_BUILD_JOBS="${FEDERATION_CPUS:-4}" -v "$work/openmls:/src:ro" -v "$work/cargo:/cargo" -w /src "$RUST_IMAGE" \
  cargo test --locked -p openmls --lib --features "$FEATURES" -- "${filters[@]}" 2>&1 | tee "$log"
rc=${PIPESTATUS[0]}
set -e
[ "$rc" = 0 ] || die "openmls's known-answer tests failed (exit $rc)"

say "every vector family ran and passed"
grep -q '^test result: ok\.' "$log" || die "no test result in the log"
! grep -E '^test .* \.\.\. (FAILED|ignored)$' "$log" || die "a known-answer test failed or was ignored"
for fam in "${FAMILIES[@]}"; do
  frag="${fam%%|*}"
  ran="$(grep -cE "^test [^ ]*${frag}[^ ]* \.\.\. ok$" "$log" || true)"
  [ "$ran" -gt 0 ] || die "no test of ${frag} ran"
  printf '  %-60s %3s passed  (%s)\n' "$frag" "$ran" "${fam#*|}"
done
echo "openmls $version passes the RFC 9420 vectors of the MLS working group at $MLSWG_COMMIT"
