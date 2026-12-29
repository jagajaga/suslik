# SPDX-License-Identifier: AGPL-3.0-only
# The front desk (the circles design, jagajaga/suslik#94, §4): one image, one entry point per component, chosen by
# the service's command in stack/compose.yml (gate.py, core.py, llm.py, llmproxy.py, export.py, daysign.py). The
# stdlib and requirements.in only. Every service runs it read-only, as a user of its own, with nothing but its own
# directories mounted.
FROM python:3.12.16-slim-trixie@sha256:df5f432ededef71dda688441d1e57f631b2427541ac6cce5cf65da41745d3f76

WORKDIR /app
COPY requirements.txt /tmp/requirements.txt
RUN pip install --no-cache-dir --require-hashes -r /tmp/requirements.txt && rm /tmp/requirements.txt
COPY . /app
RUN rm -f /app/requirements.txt /app/requirements.in /app/Dockerfile && python -m compileall -q /app

ENV PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1
USER 65534:65534
ENTRYPOINT ["python3"]
