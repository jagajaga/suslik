# SPDX-License-Identifier: AGPL-3.0-only
FROM python:3.12.16-slim-trixie@sha256:df5f432ededef71dda688441d1e57f631b2427541ac6cce5cf65da41745d3f76
WORKDIR /app
COPY requirements.txt ./
RUN pip install --no-cache-dir --require-hashes --only-binary=:all: -r requirements.txt \
    && python -c "import pycolmap, numpy"
COPY drawing.py reconstruct.py dense.py learned.py worker.py ./
USER 1000:1000
CMD ["python", "-B", "worker.py"]
