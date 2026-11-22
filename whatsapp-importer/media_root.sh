# SPDX-License-Identifier: AGPL-3.0-only
# shellcheck shell=bash
# media_root <backup-dir>: print the folder whose Media/ holds READABLE media (real names, plaintext),
# or nothing when there is none. Sourced by import.sh; tested by tests/test_wa_media_root.py.
#
# E2E-encrypted backups store media in <backup-dir>/Media as <sha256>.mcrypt1 (+ -metadata); `wabdd
# decrypt` writes the real files to <backup-dir>-decrypted/Media. Older backups keep plaintext media in
# <backup-dir>/Media. Pointing the exporter or the upload at the .mcrypt1 folder renders every media
# message as "(missing)", so prefer the decrypted tree and never pick a folder of only .mcrypt1 files.
media_root() {
  local out="${1%/}" d
  for d in "$out-decrypted" "$out"; do
    if [ -d "$d/Media" ] && find "$d/Media" -type f ! -name '*.mcrypt1' ! -name '*.mcrypt1-metadata' \
         -print -quit | grep -q .; then
      printf '%s\n' "$d"
      return 0
    fi
  done
}
