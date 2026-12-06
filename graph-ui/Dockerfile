# SPDX-License-Identifier: AGPL-3.0-only
# People-merge graph-curation UI. Stdlib http.server + the Bolt driver (`neo4j` package). Minimal surface.
FROM python:3.12.16-slim-trixie@sha256:5b5fe805d367f8f5a359ded6ab2652b7f9a206453ee6ee789c0045ba6ec15016

WORKDIR /app
# Dependencies come from the lock file: exact versions, and pip refuses an archive whose hash
# is not listed (requirements.in -> requirements.txt with `make lock`).
COPY requirements.txt /tmp/requirements.txt
RUN pip install --no-cache-dir --require-hashes -r /tmp/requirements.txt && rm /tmp/requirements.txt
COPY app.py nickname_detect.py index.html ./

ENV PANEL_DATA=/data \
    PANEL_PORT=8000 \
    GRAPHITI_GROUP_ID=main \
    NEO4J_URI=bolt://memgraph:7687 \
    PYTHONUNBUFFERED=1

# Unprivileged (host bind-mounts /data as uid 1000).
USER 1000:1000
EXPOSE 8000

HEALTHCHECK --interval=30s --timeout=4s --retries=3 \
  CMD ["python", "-c", "import urllib.request,sys; sys.exit(0 if urllib.request.urlopen('http://127.0.0.1:8000/healthz',timeout=3).read()==b'ok' else 1)"]

CMD ["python", "app.py"]
