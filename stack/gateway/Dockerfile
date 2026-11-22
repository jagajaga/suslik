# SPDX-License-Identifier: AGPL-3.0-only
# The assistant's image: the upstream gateway at a pinned version, plus a browser it can
# actually start and the tailscale CLI the exit-node skill calls.
#
# Upstream ships no Chromium and lacks the libraries one needs. Debian's package brings both;
# the link below puts it at the path openclaw.json names (browser.executablePath), which is
# also where older gateways downloaded their own copy.
#
#   scripts/stack build openclaw-gateway
#   GATEWAY_BROWSER=0 in config/instance.env skips the browser (about 700 MB smaller);
#   then also set BROWSER_ENABLED=off.
ARG OPENCLAW_BASE=ghcr.io/openclaw/openclaw:2026.10.2@sha256:32490a7091ca02acde649af3a214704d5c0fa9d774890f6ab231a8c2c958c36f
FROM tailscale/tailscale:v1.104.1@sha256:87c55d6be56ad85b3d8bceca5f87f73de288c609131460dd1be1874c250cc41d AS tailscale-cli

FROM ${OPENCLAW_BASE}
ARG WITH_BROWSER=1
USER root
COPY --from=tailscale-cli /usr/local/bin/tailscale /usr/local/bin/tailscale
RUN if [ "$WITH_BROWSER" = 1 ]; then \
      apt-get update \
   && apt-get install -y --no-install-recommends chromium fonts-liberation ca-certificates \
   && rm -rf /var/lib/apt/lists/* \
   && mkdir -p /home/node/.cache/chromium/chrome-linux \
   && ln -sf /usr/bin/chromium /home/node/.cache/chromium/chrome-linux/chrome \
   && chown -R node:node /home/node/.cache \
   && /home/node/.cache/chromium/chrome-linux/chrome --version; \
    fi
USER node
