# SPDX-License-Identifier: AGPL-3.0-only
# Official image via AWS ECR Public: same content (and digest) as Docker Hub's python:3.12.15-slim-trixie,
# without its anonymous pull limits/outages. Pinned by version and digest (move both together); the BASE build arg
# can point at another mirror of the same image.
ARG BASE=public.ecr.aws/docker/library/python:3.12.15-slim-trixie@sha256:a0f57064cbdcd6285fa45f51237ab0b35ea8ebaed06a1f5973e89e19dfb86704
FROM ${BASE}
LABEL app=suslik-meetings

# ffmpeg: duration probe + shrinking audio for Telegram's 50 MB limit.
# pango/harfbuzz + Noto/DejaVu fonts: WeasyPrint PDF rendering with Cyrillic.
RUN apt-get update \
 && apt-get install -y --no-install-recommends ffmpeg libpango-1.0-0 libpangoft2-1.0-0 \
      libharfbuzz-subset0 fonts-noto-core fonts-dejavu-core \
 && rm -rf /var/lib/apt/lists/*

WORKDIR /srv
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY app ./app

USER 1000:1000
ENV PYTHONUNBUFFERED=1
EXPOSE 8000
HEALTHCHECK --interval=30s --timeout=5s --retries=3 \
  CMD python -c "import urllib.request,sys; sys.exit(0 if urllib.request.urlopen('http://127.0.0.1:8000/healthz', timeout=4).status == 200 else 1)"
CMD ["uvicorn", "app.main:build", "--factory", "--host", "0.0.0.0", "--port", "8000", "--proxy-headers", "--forwarded-allow-ips", "*"]
