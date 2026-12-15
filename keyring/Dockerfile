# SPDX-License-Identifier: AGPL-3.0-only
# The keyring (docs/CIRCLES.md §11): per-contour keys, grants and envelopes. No network (network_mode: none); its
# callers reach it on their own Unix sockets. Built from the repository root (keyring/Dockerfile.dockerignore keeps the
# context to keyring/ and the two front-desk modules it verifies the owner's chains with).
FROM python:3.12.16-slim-trixie@sha256:5b5fe805d367f8f5a359ded6ab2652b7f9a206453ee6ee789c0045ba6ec15016

WORKDIR /app
COPY keyring/requirements.txt /tmp/requirements.txt
RUN pip install --no-cache-dir --require-hashes -r /tmp/requirements.txt && rm /tmp/requirements.txt
COPY keyring/krstore.py keyring/krserver.py keyring/krchain.py keyring/krcli.py keyring/krprofile.py ./
# the front desk's wire format and chain verifier, one implementation (frontdesk/PROTOCOL.md)
COPY frontdesk/proto.py frontdesk/chains.py ./

ENV PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1
USER 1000:1000
CMD ["python", "krserver.py"]
