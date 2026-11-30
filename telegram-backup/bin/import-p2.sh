#!/usr/bin/env bash
# SPDX-License-Identifier: AGPL-3.0-only
# Phase 2: upload staged media -> S3 (move, drains local) + manifest + bridge + verify,
# delete all local copies, mirror to Dropbox in background.
# usage: import-p2.sh <slug>
set -uo pipefail
. "$(dirname "${BASH_SOURCE[0]}")/_common.sh"
tb_require VAULT_HOST_DIR RCLONE_BIN MEDIA_REMOTE
cd "$ROOT" || exit 1
[ -f "$S3_ENV_FILE" ] && { set -a; . "$S3_ENV_FILE"; set +a; }
RCLONE="$RCLONE_BIN"
MEDIA_DEST="${MEDIA_REMOTE}Telegram/media"
MIRROR="${TELEGRAM_MEDIA_MIRROR_REMOTE:-}"
SLUG="$1"; WORK="data/_import"; STAGE="$WORK/stage"; ARC="/tmp/_import.bin"
echo "[4] media -> S3 (move) ..."
"$RCLONE" move "$STAGE/$SLUG" "$MEDIA_DEST/$SLUG" \
  --transfers 8 --delete-empty-src-dirs --stats 0 || echo "  S3 upload errors"
echo "  S3 files: $("$RCLONE" lsf -R --files-only "$MEDIA_DEST/$SLUG" 2>/dev/null | wc -l)"
echo "[5] manifest ..."
MTMP="config/.manifest.$$.tmp"
"$RCLONE" lsf -R --files-only "$MEDIA_DEST" > "$MTMP" 2>/dev/null && [ -s "$MTMP" ] && mv "$MTMP" config/media-manifest.txt || rm -f "$MTMP"
echo "[6] push notes -> bridge ..."
python3 "$BIN/owned_notes.py" copy vault/Telegram "$VAULT_HOST_DIR/Telegram${TB_ACCOUNT:+/_$TB_ACCOUNT}" --only "$SLUG" \
  --ledger data/owned-notes.json --exclude-dir media
echo "[7] verify S3 URL ..."
# The notes link to the decrypting proxy (MEDIA_PROXY_BASE, from the media settings file).
if [ -n "${MEDIA_PROXY_BASE:-}" ]; then
  PROXY_RE=$(printf '%s' "${MEDIA_PROXY_BASE%/}" | sed 's/[][\.*^$()+?{}|]/\\&/g')
  URL=$(grep -ohE "$PROXY_RE/m/[^\") ]+" vault/Telegram/"$SLUG"/*-Restored*.md 2>/dev/null | head -1)
  curl -s -o /dev/null -w "  HTTP %{http_code}\n" "$URL"
else
  echo "  MEDIA_PROXY_BASE unset -> skipped"
fi
echo "[8] REMOVE local copies ..."
du -sh "$WORK" "$ARC" 2>/dev/null | sed 's/^/  freeing: /'
rm -rf "$WORK"; rm -f "$ARC"
echo "  work gone? $([ -e "$WORK" ] && echo no || echo yes) | archive gone? $([ -e "$ARC" ] && echo no || echo yes)"
echo "[9] Dropbox mirror (bg) ..."
if [ -n "$MIRROR" ]; then
  setsid nohup "$RCLONE" copy "$MEDIA_DEST/$SLUG" "$MIRROR/$SLUG" --transfers 4 --tpslimit 8 --stats 0 >/dev/null 2>&1 < /dev/null &
  echo "  launched (pid $!)"
else
  echo "  TELEGRAM_MEDIA_MIRROR_REMOTE unset -> no secondary mirror"
fi
echo "=== DONE ==="; ls vault/Telegram/"$SLUG"/ | sed 's/^/  /'
