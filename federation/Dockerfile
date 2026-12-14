# SPDX-License-Identifier: AGPL-3.0-only
# federation and fed-signer (docs/CIRCLES.md §10, §13): one codebase, two binaries, one image; compose runs each
# with its own user, networks and volumes. The builder is the pinned Rust toolchain; the runtime is the matching
# Debian release, slim, run as an unnamed non-root UID with a read-only root and no capabilities (compose).
FROM rust:1.100.1-slim-bookworm@sha256:e7e97f5b70b6b2ddad4aa07a235d2cf56863618ea254483aebf9e93fbac6f3bc AS build
WORKDIR /src
COPY Cargo.toml Cargo.lock ./
COPY proto proto
COPY signer signer
COPY server server
# The cores cargo may use (the CI box is shared: tests/federation-e2e/run.py caps it); unset, every core.
ARG BUILD_JOBS
# --locked: exactly the crates Cargo.lock names (openmls =0.9.2 and its release's crates, see Cargo.toml)
RUN cargo build --release --locked ${BUILD_JOBS:+--jobs "$BUILD_JOBS"} --bin federation --bin fed-signer \
 && install -D -m 0755 target/release/federation /out/federation \
 && install -D -m 0755 target/release/fed-signer /out/fed-signer \
 && install -d -o 64011 -g 0 -m 0700 /dirs/var/lib/fed-signer \
 && install -d -o 64011 -g 0 -m 0711 /dirs/run/fed-signer

FROM debian:12.15-slim@sha256:e67eeead736ff7bbe258ef088bff683635c561b1fcfefad0806c1df4ab49ce0e
COPY --from=build /out/ /usr/local/bin/
# fed-signer's volumes take these owners when Docker first creates them: its key directory is its own (0700), and
# its socket directory lets federation through to the socket (0660, the stack's group)
COPY --from=build /dirs/ /
USER 65532:65532
EXPOSE 8460 8461
ENTRYPOINT ["/usr/local/bin/federation"]
HEALTHCHECK --interval=20s --timeout=4s --retries=4 --start-period=30s CMD ["/usr/local/bin/federation", "--check"]
