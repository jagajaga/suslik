# SPDX-License-Identifier: AGPL-3.0-only
# Tiny, dependency-free secrets panel. Stdlib http.server only — minimal attack surface.
FROM python:3.12.16-slim-trixie@sha256:d348349087e79cfc52b4a3eda389c62ff9cee8f71f01cafb9e0f4e3e7eb70c14

WORKDIR /app
COPY app.py .

ENV PANEL_DATA=/data \
    PANEL_PORT=8000 \
    PYTHONUNBUFFERED=1

# Run unprivileged (host bind-mounts /data as the human user, uid 1000).
USER 1000:1000
EXPOSE 8000

# Liveness without adding curl to the image.
HEALTHCHECK --interval=30s --timeout=4s --retries=3 \
  CMD ["python", "-c", "import urllib.request,sys; sys.exit(0 if urllib.request.urlopen('http://127.0.0.1:8000/healthz',timeout=3).read()==b'ok' else 1)"]

CMD ["python", "app.py"]
