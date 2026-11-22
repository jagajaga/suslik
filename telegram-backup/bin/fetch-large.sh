#!/usr/bin/env bash
# SPDX-License-Identifier: AGPL-3.0-only
# Fetch media that exceeded the size cap at backfill (default >25MB) and slot it
# into the vault, replacing "(missing)" links. Downloads from Telegram (no cap).
set -uo pipefail
. "$(dirname "${BASH_SOURCE[0]}")/_common.sh"
ST="type=bolt,path=$ROOT/config/session"
VAULT="$ROOT/vault"; USERS="$ROOT/config/users.json"; META="$ROOT/config/chats-meta.json"
[ -f "$S3_ENV_FILE" ] && { set -a; . "$S3_ENV_FILE"; set +a; }   # proxy-mode render env
CAP=${1:-26214400}                 # 25MB default
TMP="$ROOT/data/large-stage"
mkdir -p "$TMP"
total=0
for d in "$ROOT"/data/messages/*/; do
  [ -d "$d" ] || continue
  base=$(basename "$d"); id=${base%%__*}; slug=${base#*__}
  # manifest of just the oversized-media messages in this chat
  jq -s "{id: (.[0].id), messages: [.[].messages[] | select((.raw.Media.Document.Size // 0) > $CAP)]}" \
     "$d"*.json > "$TMP/$base.json" 2>/dev/null || continue
  n=$(jq '.messages|length' "$TMP/$base.json" 2>/dev/null || echo 0)
  if [ "${n:-0}" -eq 0 ]; then rm -f "$TMP/$base.json"; continue; fi
  echo "[$base] downloading $n oversized files..."
  total=$((total+n))
  "$TDL" download -f "$TMP/$base.json" -d "$TMP/$base" --skip-same --storage "$ST" 2>&1 | sed 's/^/    /'
  # integrate into the vault (moves new files into media/<Name>/<type>/, regenerates note)
  meta=$(jq -c --arg id "$id" '.[]|select((.id|tostring)==$id)' "$META")
  name=$(jq -r '.visible_name//empty' <<<"$meta"); ctype=$(jq -r '.type//empty' <<<"$meta")
  [ -z "$name" ] && name="$slug"; [ -z "$ctype" ] && ctype="private"
  python3 "$BIN/build-vault.py" --msgdir "$d" --mediadir "$TMP/$base" \
    --vault "$VAULT" --slug "$slug" --name "$name" --ctype "$ctype" --users "$USERS" --move
  rm -f "$TMP/$base.json"
done
rm -rf "$TMP"
echo "LARGE FETCH DONE — attempted $total files"
