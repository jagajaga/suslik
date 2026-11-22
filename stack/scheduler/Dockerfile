# SPDX-License-Identifier: AGPL-3.0-only
# The scheduler: Python for the repo's job scripts, plus the docker CLI and compose plugin they
# call. The code is not baked in — the checkout is mounted, so an update is `git pull`.
FROM docker:29.9.0-cli@sha256:1a4c7cb63513f349bdad01fcc6e0f3f2f67d37b9da86f14dc0d4a0942eecda00 AS dockercli

FROM python:3.12.15-slim-bookworm@sha256:6a0e06f5ba0b373d051aabd3fffb9b873f27f9a2a3a14bcbe37dee6f0e3bbc70
RUN apt-get update \
 && apt-get install -y --no-install-recommends \
      bash ca-certificates curl git jq rsync util-linux tzdata \
 && rm -rf /var/lib/apt/lists/*
COPY --from=dockercli /usr/local/bin/docker /usr/local/bin/docker
COPY --from=dockercli /usr/local/libexec/docker/cli-plugins/docker-compose /usr/local/libexec/docker/cli-plugins/docker-compose
# The job scripts say `docker-compose ...`; here that means "this installation's stack".
COPY docker-compose-shim /usr/local/bin/docker-compose
RUN chmod 0755 /usr/local/bin/docker-compose \
 && git config --system --add safe.directory '*'
ENV PYTHONUNBUFFERED=1 LANG=C.UTF-8
CMD ["python3", "stack/scheduler/scheduler.py"]
