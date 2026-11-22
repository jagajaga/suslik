#!/usr/bin/env bash
# SPDX-License-Identifier: AGPL-3.0-only
# Import a friend's Telegram Desktop export (Google Drive) into the vault as -Restored notes.
# Phase 1: download -> extract (zip/7z) -> detect JSON/HTML -> convert -> render -> VERIFY.
# usage: import-p1.sh <drive_id> <slug> <name>
set -uo pipefail
. "$(dirname "${BASH_SOURCE[0]}")/_common.sh"
tb_require TELEGRAM_EXPORT_SELF_ID OWNER_NAME
cd "$ROOT" || exit 1
[ -f "$S3_ENV_FILE" ] && { set -a; . "$S3_ENV_FILE"; set +a; }
DID="$1"; SLUG="$2"; NAME="$3"; SELF="$TELEGRAM_EXPORT_SELF_ID"
WORK="data/_import"; STAGE="$WORK/stage"; ARC="/tmp/_import.bin"; B="${SEVENZIP_BIN:-7zz}"

echo "[0] download ..."
curl -sL "https://drive.usercontent.google.com/download?id=$DID&export=download&confirm=t" -o "$ARC"
echo "  size: $(wc -c < "$ARC") | type: $(file -b "$ARC" | cut -c1-40)"
if file "$ARC" | grep -qiE 'HTML'; then echo "  NOT public — set sharing to anyone-with-link"; exit 1; fi

echo "[1] extract ..."
rm -rf "$WORK"; mkdir -p "$WORK"
"$B" x "$ARC" -o"$WORK/unz" -y >/dev/null 2>&1 || { echo "  extract failed"; exit 1; }
RJ=$(find "$WORK/unz" -name result.json 2>/dev/null | head -1)
if [ -n "$RJ" ]; then
  EXPORT_DIR=$(dirname "$RJ")
  FRIEND=$(python3 - "$RJ" "$SELF" <<'PY'
import json,sys
from collections import Counter
d=json.load(open(sys.argv[1])); self="user"+sys.argv[2]
c=Counter(m.get("from_id") for m in d.get("messages",[]) if m.get("type")=="message")
cand=[f for f,_ in c.most_common() if isinstance(f,str) and f.startswith("user") and f!=self]
print(cand[0][4:] if cand else "")
PY
)
  echo "  format=JSON  export_dir=$EXPORT_DIR  chat_id=$(python3 -c "import json,sys;print(json.load(open(sys.argv[1])).get('id'))" "$RJ")  friend_id=$FRIEND"
  python3 "$BIN/tg-desktop-import.py" --export-dir "$EXPORT_DIR" --work "$WORK" --friend-id "$FRIEND" --self-id "$SELF"
else
  EXPORT_DIR=$(find "$WORK/unz" -type d -name 'ChatExport_*' | head -1)
  FRIEND=$(python3 -c "import json,sys;d=json.load(open('config/users.json'));print(next((k for k,v in d.items() if v==sys.argv[1]),''))" "$NAME")
  echo "  format=HTML  export_dir=$EXPORT_DIR  friend_id(users.json)=$FRIEND"
  [ -z "$FRIEND" ] && echo "  !! friend id not in users.json — supply manually"
  python3 "$BIN/tg-html-import.py" --export-dir "$EXPORT_DIR" --work "$WORK" --friend-id "$FRIEND" --self-id "$SELF"
fi
echo "  media staged: $(find "$WORK/media" -type f 2>/dev/null | wc -l)"

echo "[2] render ..."
python3 "$BIN/build-vault.py" --msgdir "$WORK/messages" --mediadir "$WORK/media" \
  --vault vault --slug "$SLUG" --name "$NAME" --ctype private --users config/users.json \
  ${S3_PUBLIC_BASE:+--media-base-url "$S3_PUBLIC_BASE"} --media-stage "$STAGE" \
  --chat-id "$FRIEND" --peer-self --suffix=-Restored --move 2>&1 | tail -2
F=$(ls vault/Telegram/"$SLUG"/*-Restored*.md 2>/dev/null | head -1)
echo "=== VERIFY ($F) ==="
echo "  senders (need BOTH):"; grep -aoE "· ($OWNER_NAME|$NAME)" "$F" 2>/dev/null | sort | uniq -c | sed 's/^/    /'
echo "  media: embeds=$(grep -ac '!\[' "$F" 2>/dev/null) links=$(grep -acE '^\[' "$F" 2>/dev/null) missing=$(grep -ac '_(missing)_' "$F" 2>/dev/null)"
echo "  notes: $(ls vault/Telegram/"$SLUG"/*-Restored*.md 2>/dev/null | wc -l) year files | staged: $(find "$STAGE" -type f 2>/dev/null | wc -l) files, $(du -sh "$STAGE" 2>/dev/null | cut -f1)"
# shellcheck disable=SC2010  # a count for a log line; the names are slugs
echo "  existing normal note present: $(ls vault/Telegram/"$SLUG"/*.md 2>/dev/null | grep -vc Restored)"
