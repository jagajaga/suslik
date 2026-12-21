# SPDX-License-Identifier: AGPL-3.0-only
# Pinned by version and digest (scripts/pins.py check); move both together.
FROM node:24.24.0-alpine@sha256:deb5d6677935319519001805859a80efb24b45a7e9e291f574809f3b938eba6f
ENV NODE_ENV=production
WORKDIR /app
# pdftotext: universal search reads the text of PDFs (find.js extractPdfs). xkeyboard-config + xkbcli + xorgproto:
# the OS's keyboard layouts and keysym characters, for words typed on the wrong layout (keyboard.js).
RUN apk add --no-cache poppler-utils xkeyboard-config xkbcli xorgproto
COPY package.json package-lock.json ./
RUN npm ci --omit=dev && npm cache clean --force
COPY src ./src
COPY assets ./assets
# The connector definition schema (src/connector-def.js): a copy of the repository's
# connectors/schema.json, kept identical by test/connector-def.test.js, because this image is
# built from suslik/ alone.
COPY connectors ./connectors
COPY contracts ./contracts
RUN ln -s /app/src/cli.js /usr/local/bin/suslik-admin && chmod +x /app/src/cli.js
USER node
ENV SUSLIK_DATA_DIR=/data \
    SUSLIK_SECRET_KEY_FILE=/keys/secret.key \
    SUSLIK_RELEASES_TOKEN_FILE=/keys/releases-token \
    SUSLIK_ANTHROPIC_KEY_FILE=/keys/anthropic.key \
    SUSLIK_OPENAI_KEY_FILE=/keys/openai.key \
    SUSLIK_ELEVENLABS_KEY_FILE=/keys/elevenlabs.key \
    PORT=8000 \
    SUSLIK_BOT_HOST=0.0.0.0
EXPOSE 8000
HEALTHCHECK --interval=30s --timeout=5s CMD wget -qO- http://127.0.0.1:8000/healthz >/dev/null || exit 1
CMD ["node", "src/main.js"]
