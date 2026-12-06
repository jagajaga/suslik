# SPDX-License-Identifier: AGPL-3.0-only
# The graph's embedder: voyage-4-nano (MongoDB/voyage-4-nano, Apache-2.0) on the CPU behind OpenAI's
# /v1/embeddings (server.py). The weights are fetched here, at build time, at one pinned revision
# and checked against their checksums; at run time it needs no internet.
FROM python:3.12.16-slim-trixie@sha256:5b5fe805d367f8f5a359ded6ab2652b7f9a206453ee6ee789c0045ba6ec15016

# The model: repository revision (a commit, never a branch) and the sha256 of its weights and of the
# code it runs with trust_remote_code (modeling_qwen3_bidirectional.py).
ARG VOYAGE_REF=587d8d6dcaec029a9779c2098d6af020e4a07c01
ARG VOYAGE_SHA256_WEIGHTS=3dae0c63c81dcab79ac213af331940a1bf2b8a53ec8646be878552890291ad30
ARG VOYAGE_SHA256_CODE=425304da2571d17bf04add3b70fab46d4b7d4466abbe118ef553ccb6fe8fadfe

WORKDIR /app
# Dependencies come from the lock file: exact versions, and pip refuses an archive whose hash
# is not listed (requirements.in -> requirements.txt with `make lock`). torch is the CPU-only build.
COPY requirements.txt /tmp/requirements.txt
RUN pip install --no-cache-dir --require-hashes -r /tmp/requirements.txt && rm /tmp/requirements.txt

COPY fetch_model.py /tmp/fetch_model.py
RUN HF_HOME=/tmp/hf HF_HUB_DISABLE_TELEMETRY=1 python /tmp/fetch_model.py MongoDB/voyage-4-nano \
      "$VOYAGE_REF" /models/voyage-4-nano "$VOYAGE_SHA256_WEIGHTS" "$VOYAGE_SHA256_CODE" \
 && rm -rf /tmp/fetch_model.py /tmp/hf && chmod -R a+rX /models
COPY server.py ./

# Offline at run time; the model's own code is copied into a module cache, which lives in /tmp
# (the container's root filesystem is read-only).
ENV PORT=8000 \
    PYTHONUNBUFFERED=1 \
    EMBEDDER_MODEL_DIR=/models/voyage-4-nano \
    HF_HUB_OFFLINE=1 \
    TRANSFORMERS_OFFLINE=1 \
    HF_HUB_DISABLE_TELEMETRY=1 \
    HF_HOME=/tmp/hf \
    HF_MODULES_CACHE=/tmp/hf/modules

USER 1000:1000
EXPOSE 8000

HEALTHCHECK --interval=20s --timeout=5s --retries=4 --start-period=120s \
  CMD ["python", "-c", "import urllib.request,sys; sys.exit(0 if urllib.request.urlopen('http://127.0.0.1:8000/health',timeout=4).status==200 else 1)"]

CMD ["python", "server.py"]
