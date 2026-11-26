# SPDX-License-Identifier: AGPL-3.0-only
# Telegram backup pipeline: scripts + native tools. Build context is this directory:
#   docker build -t mybot/telegram-backup:dev telegram-backup/
# At run time mount the repo's config/ at /opt/mybot/config (instance_settings.* + instance.env)
# and the data home at the path TELEGRAM_BACKUP_DIR names; set RCLONE_BIN=/usr/local/bin/rclone. Not wired into compose yet.

# The Go programs come from one of two stages, by TOOLS_STAGE (scripts/stack sets it; compose passes it):
#   tools-compile   compile them here (the default, and every image CI and a full release publish). The
#                   compile holds about 3 GB of memory, more than a 4 GB server has to spare.
#   tools-prebuilt  install the release's prebuilt programs from prebuilt/ (setup.sh fetched them for the
#                   server's architecture and checked them against SHA256SUMS; tools/build.sh checks them
#                   again): no Go toolchain, no compile. Only the chosen stage is built.
ARG TOOLS_STAGE=tools-compile

# The Go version here must equal GO_VERSION in tools/build.sh (build.sh enforces it via GOTOOLCHAIN).
# The tools stage runs on the build machine and cross-compiles for the target, so an arm64
# image does not compile Go under emulation.
FROM --platform=$BUILDPLATFORM golang:1.27.4-bookworm@sha256:ce59b41415e2524ae99926fe1f37ce48ba8c194dcbd2a56a65436cdcefa2bd34 AS tools-compile
ARG TARGETARCH
COPY tools/ /src/tools/
RUN echo "telegram-backup: no prebuilt Go tools for linux/${TARGETARCH:-$(dpkg --print-architecture)}: compiling them (about 3 GB of memory)" \
 && TARGETARCH="$TARGETARCH" /src/tools/build.sh /out

# What the prebuilt path and rclone need to download and unpack, on the image the final stage starts from.
FROM --platform=$BUILDPLATFORM python:3.12.15-slim-bookworm@sha256:6a0e06f5ba0b373d051aabd3fffb9b873f27f9a2a3a14bcbe37dee6f0e3bbc70 AS fetch
RUN apt-get update \
 && apt-get install -y --no-install-recommends ca-certificates curl unzip \
 && rm -rf /var/lib/apt/lists/*

FROM fetch AS tools-prebuilt
ARG TARGETARCH
COPY tools/build.sh /src/tools/build.sh
COPY prebuilt/ /src/prebuilt/
RUN echo "telegram-backup: the release's prebuilt Go tools for linux/${TARGETARCH:-$(dpkg --print-architecture)}" \
 && TARGETARCH="$TARGETARCH" PREBUILT=/src/prebuilt /src/tools/build.sh /out

FROM ${TOOLS_STAGE} AS tools

# rclone at the version the encrypting side was set up with (Debian's package is years older).
# One checksum per architecture, from https://downloads.rclone.org/v<version>/SHA256SUMS.
FROM fetch AS rclone
ARG TARGETARCH
ARG RCLONE_VERSION=1.75.2
ARG RCLONE_SHA256_AMD64=349ac8fba6ff65d6247043f1750cdcb518ec5d500ef91463a10d37c0ccdf3702
ARG RCLONE_SHA256_ARM64=7e1e8d69654941b7b7df84ee74c5f7fb09cce7d5496947fb7bf16b55ff427d10
RUN arch="${TARGETARCH:-$(dpkg --print-architecture)}" \
 && case "$arch" in amd64) sum="$RCLONE_SHA256_AMD64" ;; arm64) sum="$RCLONE_SHA256_ARM64" ;; \
      *) echo "no pinned rclone archive for $arch" >&2; exit 1 ;; esac \
 && curl -fsSL "https://downloads.rclone.org/v${RCLONE_VERSION}/rclone-v${RCLONE_VERSION}-linux-${arch}.zip" -o /tmp/rclone.zip \
 && echo "${sum}  /tmp/rclone.zip" | sha256sum -c - \
 && unzip -j /tmp/rclone.zip '*/rclone' -d /out-rclone && chmod 0755 /out-rclone/rclone

FROM python:3.12.15-slim-bookworm@sha256:6a0e06f5ba0b373d051aabd3fffb9b873f27f9a2a3a14bcbe37dee6f0e3bbc70
RUN apt-get update \
 && apt-get install -y --no-install-recommends \
      7zip ca-certificates curl file jq perl rsync util-linux \
 && rm -rf /var/lib/apt/lists/*
COPY requirements.txt /tmp/requirements.txt
RUN pip install --no-cache-dir --require-hashes -r /tmp/requirements.txt && rm /tmp/requirements.txt
WORKDIR /opt/mybot/telegram-backup
COPY bin/ bin/
COPY restore-app/ restore-app/
COPY --from=tools /out/ bin/
COPY --from=rclone /out-rclone/rclone /usr/local/bin/rclone
# tdl keeps its own state in ~/.tdl: give any --user a writable home.
RUN mkdir -m 1777 /var/lib/mybot
ENV HOME=/var/lib/mybot \
    MYBOT_CONFIG_DIR=/opt/mybot/config \
    PYTHONUNBUFFERED=1 \
    LANG=C.UTF-8
CMD ["bash", "bin/daily.sh"]
