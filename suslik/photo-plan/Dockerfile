# SPDX-License-Identifier: AGPL-3.0-only
FROM python:3.12.16-slim-trixie@sha256:d348349087e79cfc52b4a3eda389c62ff9cee8f71f01cafb9e0f4e3e7eb70c14
WORKDIR /app
COPY requirements.txt ./
RUN pip install --no-cache-dir --require-hashes --only-binary=:all: -r requirements.txt \
    && python -c "import pycolmap, numpy"
COPY drawing.py reconstruct.py dense.py learned.py worker.py ./
USER 1000:1000
CMD ["python", "-B", "worker.py"]
