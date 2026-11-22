# SPDX-License-Identifier: AGPL-3.0-only
# Media decrypting proxy. Stdlib http.server + rclone for crypt decryption.
# rclone comes from its own image at the version the encrypting side uses (stack-init.py,
# telegram-backup), so both ends agree on the crypt format.
FROM rclone/rclone:1.75.2@sha256:2687085f718d3c628f7fdfb77c52a1d344332aed543110bb88088f2c70d43eb5 AS rclone

FROM python:3.12.15-slim-trixie@sha256:a0f57064cbdcd6285fa45f51237ab0b35ea8ebaed06a1f5973e89e19dfb86704

WORKDIR /app
COPY app.py ./
COPY --from=rclone /usr/local/bin/rclone /usr/local/bin/rclone

ENV PANEL_PORT=8000 \
    RCLONE_CONFIG=/config/rclone.conf \
    MEDIA_REMOTE=mediacrypt_test: \
    MEDIA_HMAC_SECRET_FILE=/config/hmac.secret \
    PYTHONUNBUFFERED=1

# Unprivileged; config and store are bind-mounted read-only (compose sets the user).
USER 1000:1000
EXPOSE 8000

HEALTHCHECK --interval=30s --timeout=4s --retries=3 \
  CMD ["python", "-c", "import urllib.request,sys; sys.exit(0 if urllib.request.urlopen('http://127.0.0.1:8000/healthz',timeout=3).read()==b'ok' else 1)"]

CMD ["python", "app.py"]
