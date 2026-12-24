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
ARG OPENCLAW_BASE=ghcr.io/openclaw/openclaw:2026.11.4@sha256:f019ffc78c8866dc38c5e965e748a474989c0bdd132ed307a87ae606d829bd26
FROM tailscale/tailscale:v1.106.4@sha256:f35eb2bb8142b452a8f3bd04b163406200c3a28cb11437b539efdec9bad23a9c AS tailscale-cli

FROM ${OPENCLAW_BASE}
ARG WITH_BROWSER=1
# The oldest Chromium this image may ship: Debian's security fix that the image scan asks for.
# Raising it is also what makes a cached build of this layer install a fresh one; a newer
# security release is fine. (Debian keeps only the newest in its index, so not an exact pin.)
ARG CHROMIUM_MIN=156.0.8078.108-1~deb12u1
USER root
COPY --from=tailscale-cli /usr/local/bin/tailscale /usr/local/bin/tailscale
RUN if [ "$WITH_BROWSER" = 1 ]; then \
      apt-get update \
   && apt-get install -y --no-install-recommends chromium fonts-liberation ca-certificates \
   && installed="$(dpkg-query -W -f '${Version}' chromium)" \
   && if ! dpkg --compare-versions "$installed" ge "$CHROMIUM_MIN"; then \
        echo "chromium $installed is older than CHROMIUM_MIN $CHROMIUM_MIN" >&2; exit 1; fi \
   && rm -rf /var/lib/apt/lists/* \
   && mkdir -p /home/node/.cache/chromium/chrome-linux \
   && ln -sf /usr/bin/chromium /home/node/.cache/chromium/chrome-linux/chrome \
   && chown -R node:node /home/node/.cache \
   && /home/node/.cache/chromium/chrome-linux/chrome --version; \
    fi
# The skills' Python dependencies (stack/gateway/requirements.in) for the image's own python3, from
# the hashed lock. Debian's pip installs them and is removed again (hence --break-system-packages:
# Debian marks its python as managed by apt).
COPY requirements.txt /tmp/requirements.txt
RUN apt-get update \
 && apt-get install -y --no-install-recommends python3-pip \
 && python3 -m pip install --no-cache-dir --require-hashes --break-system-packages -r /tmp/requirements.txt \
 && apt-get purge -y --auto-remove python3-pip \
 && rm -rf /var/lib/apt/lists/* /tmp/requirements.txt \
 && python3 -c "import anyascii, openpyxl, docx, PIL.Image, reportlab, defusedxml, numpy, onnxruntime"
# OpenClaw's bundled 0.164 client omits Astra from ChatGPT model discovery.
RUN npm install --prefix /opt/suslik-codex --ignore-scripts --no-audit --no-fund @openai/codex@0.180.0
USER node
# Verify both executables as the gateway user. Model discovery alone works even
# when the native helper needed for every Codex tool call is missing.
RUN /opt/suslik-codex/node_modules/.bin/codex --version \
 && /opt/suslik-codex/node_modules/@openai/codex-linux-*/vendor/*/bin/codex-code-mode-host --help >/dev/null
