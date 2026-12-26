# SPDX-License-Identifier: AGPL-3.0-only
# The Camoucat module's image: the camoucat npm package at the locked version, the browser release that package is
# paired with, the location database, the captcha solver with its Python half, and this folder's HTTP server and relay.
# module.json says the same base in build.from. Built on the owner's machine; nothing is fetched at run time, where the container has no way to.
FROM node:24.24.0-bookworm-slim@sha256:57701ab7c5e907b8a28c043c4ae5dad66156fc2016bc05602f07d688cf2c0202

WORKDIR /app
COPY package.json package-lock.json requirements.txt ./
RUN npm ci --omit=dev --ignore-scripts \
 && node_modules/.bin/playwright-core install-deps firefox \
 && apt-get update && apt-get install -y --no-install-recommends python3-venv \
 && python3 -m venv /opt/captcha \
 && /opt/captcha/bin/pip install --no-cache-dir --only-binary :all: --no-deps --require-hashes -r requirements.txt \
 && rm -rf /var/lib/apt/lists/* /root/.npm
USER node
RUN node_modules/.bin/camoucat fetch \
 && node -e "import('camoucore/geolocation.js').then((g) => g.downloadMmdb())"
COPY captcha-python captcha.js exit.js server.js ./
CMD ["node", "server.js"]
