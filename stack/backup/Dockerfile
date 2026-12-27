# SPDX-License-Identifier: AGPL-3.0-only
# The backup tools of module `backup`: restic and rclone, and python3 for the Dropbox add-on. scripts/backup.py
# (run by the scheduler) starts this container for every restic and rclone call; what it may
# read and write is the service's mounts in stack/compose.yml.
ARG RESTIC_IMAGE=restic/restic:0.18.0@sha256:4cf4a61ef9786f4de53e9de8c8f5c040f33830eb0a10bf3d614410ee2fcb6120
ARG RCLONE_IMAGE=rclone/rclone:1.75.2@sha256:2687085f718d3c628f7fdfb77c52a1d344332aed543110bb88088f2c70d43eb5
FROM ${RCLONE_IMAGE} AS rclone

FROM ${RESTIC_IMAGE}
COPY --from=rclone /usr/local/bin/rclone /usr/local/bin/rclone
# python3: the Dropbox add-on (stack/dropbox/server.py) runs in this image too, for its rclone.
RUN apk add --no-cache python3 && restic version && rclone version
ENTRYPOINT []
CMD ["restic", "version"]
