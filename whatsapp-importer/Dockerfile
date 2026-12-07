# SPDX-License-Identifier: AGPL-3.0-only
# Isolated WhatsApp backup importer. Bundles the two third-party tools (pip deps — kept OUT of
# the stdlib host scripts and OUT of the internet-facing gateway):
#   * wabdd                        — download + decrypt crypt15 Google Drive backups
#   * whatsapp-chat-exporter       — parse msgstore.db -> result.json
# The stdlib renderer (scripts/whatsapp-render.py) runs here too via the mounted project.
FROM python:3.12.16-slim-trixie@sha256:5b5fe805d367f8f5a359ded6ab2652b7f9a206453ee6ee789c0045ba6ec15016

RUN apt-get update && apt-get install -y --no-install-recommends bash ca-certificates \
    && rm -rf /var/lib/apt/lists/*

# These tools handle the backup key, so every package is locked with its hash
# (requirements.in -> requirements.txt with `make lock`). --no-deps: the lock is complete, and it carries pins that
# win over a dependency's own (requirements.override.in: protobuf past wa-crypt-tools' cap).
COPY requirements.txt /tmp/requirements.txt
RUN pip install --no-cache-dir --no-deps --require-hashes -r /tmp/requirements.txt && rm /tmp/requirements.txt \
    && python -c "import google.protobuf, wa_crypt_tools.proto.backup_prefix_pb2, wa_crypt_tools.proto.C15_IV_pb2" 

# whatsapp-chat-exporter 0.13.0 (latest) crashes the whole export when a shared contact card belongs to
# a chat it did not load ('NoneType' object has no attribute 'get_message'); every daily import failed
# from 2026-06-11 on. Skip such cards instead. The assert makes a future version that changes this
# code fail the build rather than silently drop the patch.
COPY patch_vcard.py /tmp/patch_vcard.py
RUN python /tmp/patch_vcard.py && rm /tmp/patch_vcard.py

# wabdd 0.1.7 decrypts the 16-byte AES-GCM tag of every .mcrypt1 media file as data (16 junk bytes
# appended, tag never verified). Strip + verify it; the assert fails the build if upstream changes.
COPY patch_wabdd.py /tmp/patch_wabdd.py
RUN python /tmp/patch_wabdd.py && rm /tmp/patch_wabdd.py

WORKDIR /work
# No ENTRYPOINT: `docker-compose run wa <cmd>` runs <cmd> directly (e.g. `wabdd token …`).
# Plain `run wa` drops to a shell for the interactive token step.
CMD ["bash"]
