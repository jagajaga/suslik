# SPDX-License-Identifier: AGPL-3.0-only
# The scheduler: Python for the repo's job scripts, plus the docker CLI and compose plugin they
# call. The code is not baked in — the checkout is mounted, so an update is `git pull`.
FROM docker:29.10.1-cli@sha256:4e60c31615e83523afbb59773b25d055c0da9edcd5f80a4c6a6eebad49de1a25 AS dockercli

FROM python:3.12.16-slim-bookworm@sha256:44cf1793efa7c7a476bb0f2cff81443f4a072c90c1cb127e2924933daa3e8c64
RUN apt-get update \
 && apt-get install -y --no-install-recommends \
      bash ca-certificates curl git jq publicsuffix rsync util-linux tzdata zstd \
 && rm -rf /var/lib/apt/lists/*
# The job scripts' own Python dependencies, from the hashed lock (stack/scheduler/requirements.in):
# anyascii (names) and Babel (CLDR's country names; scripts/maps_timeline.py runs here).
COPY requirements.txt /tmp/requirements.txt
RUN pip install --no-cache-dir --require-hashes -r /tmp/requirements.txt && rm /tmp/requirements.txt
COPY --from=dockercli /usr/local/bin/docker /usr/local/bin/docker
COPY --from=dockercli /usr/local/libexec/docker/cli-plugins/docker-compose /usr/local/libexec/docker/cli-plugins/docker-compose
# The job scripts say `docker-compose ...`; here that means "this installation's stack".
COPY docker-compose-shim /usr/local/bin/docker-compose
RUN chmod 0755 /usr/local/bin/docker-compose \
 && git config --system --add safe.directory '*'
ENV PYTHONUNBUFFERED=1 LANG=C.UTF-8
CMD ["python3", "stack/scheduler/scheduler.py"]
