# SPDX-License-Identifier: AGPL-3.0-only
# The LinkedIn module's image: upstream linkedin-mcp-server, pinned by digest (module.json says the same digest in
# build.from, so a Dockerfile that drifts from it is refused), plus this folder's two jobs and a start script.
# Built on the owner's machine by `scripts/stack up` from this directory only: the session, the key and the saved
# credentials sit beside it, outside the build context, and never enter an image.
#
# Own fixes to upstream's files go in as more COPY layers here (and the digest in module.json moves with the base).
FROM stickerdaniel/linkedin-mcp-server:4.32.0@sha256:0f6df321f19be91454a665dcf858bfa557a36564bbae68b929ad2660e3d0c9ee

COPY --chown=0:0 --chmod=755 jobs/ /opt/suslik-module/
# tini and the upstream entrypoint as before; start.sh only clears Chromium's stale lock first.
ENTRYPOINT ["tini", "-e", "143", "--", "/opt/suslik-module/start.sh"]
