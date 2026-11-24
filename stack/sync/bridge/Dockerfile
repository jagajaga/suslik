# SPDX-License-Identifier: AGPL-3.0-only
# Obsidian LiveSync bridge: keeps a CouchDB LiveSync database and a plain vault directory in
# step. Upstream livesync-bridge plus three local changes (README.md in this directory).
FROM denoland/deno:2.9.8@sha256:a0d88a7fcbd44f062cba2748e19df67d30290ad12aa203c7c1e0b12462c483f0

RUN apt-get update && \
    apt-get install -y git curl python3 && \
    rm -rf /var/lib/apt/lists/*

WORKDIR /app
# Upstream at a pinned commit, plus the local changes applied here. `git apply` stops the
# build when upstream has moved under the patch, and the checksums prove the result is the
# tree the patch was tested on. To move the pin: README.md in this directory.
ARG BRIDGE_REPO=https://github.com/vrtmrz/livesync-bridge.git
ARG BRIDGE_REF=95e8ce6d567e1b928a1c269711c5df1330f2727d
COPY bridge.patch patched.sha256 /patches/
RUN git clone --recursive "${BRIDGE_REPO}" . && \
    git checkout "${BRIDGE_REF}" && git submodule update --init --recursive && \
    git apply --verbose /patches/bridge.patch && \
    sha256sum -c /patches/patched.sha256 && \
    sed -i '/"trystero":/d' deno.jsonc && DENO_FUTURE=1 deno install --allow-import

# The two switches of PeerStorage.ts (README.md) must be there.
RUN grep -q 'BRIDGE_IGNORE' /app/PeerStorage.ts && grep -q 'BRIDGE_DISPATCH_CONCURRENCY' /app/PeerStorage.ts
# Fetch everything the patched files import now: the running bridge has no route to the internet.
RUN deno cache main.ts

# The file watcher misses bulk and offline deletions; this reconciles CouchDB with the vault.
COPY reconcile-deletions.py /app/reconcile-deletions.py

COPY entrypoint.sh /entrypoint.sh
RUN chmod +x /entrypoint.sh

ENTRYPOINT ["/entrypoint.sh"]
