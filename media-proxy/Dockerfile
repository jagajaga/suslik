# SPDX-License-Identifier: AGPL-3.0-only
# Media decrypting proxy. Stdlib http.server + rclone for crypt decryption.
# rclone comes from its own image at the version the encrypting side uses (stack-init.py,
# telegram-backup), so both ends agree on the crypt format.
FROM rclone/rclone:1.76.0@sha256:7cbeec24a44f206067597c0368be4de90ae19a64d5113c7d1938bd737a81e466 AS rclone

FROM python:3.12.16-slim-trixie@sha256:5b5fe805d367f8f5a359ded6ab2652b7f9a206453ee6ee789c0045ba6ec15016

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
