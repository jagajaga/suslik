#!/usr/bin/env bash
# SPDX-License-Identifier: AGPL-3.0-only
# Reorganize the whole backup into the final Obsidian vault structure.
#   vault/Telegram/<dir>/<dir>.md (+ per-year for big chats)
#   <media-stage>/<dir>/<type>/...   (media staged OUTSIDE the vault; published to S3)
# <dir> is the chat's own folder from bin/vault-dirs.py: its slug, or <slug>_<id> when another chat
# with the same name holds the slug (config/vault-dirs.json).
# Pass --move to relocate media (default: copy, for safe dry runs).
set -uo pipefail
. "$(dirname "${BASH_SOURCE[0]}")/_common.sh"
ST="type=bolt,path=$ROOT/config/session"
VAULT="$ROOT/vault"; META="$ROOT/config/chats-meta.json"; USERS="$ROOT/config/users.json"
MOVE="${1:-}"
mkdir -p "$ROOT/config" "$VAULT"
# Scratch files of this run only: two runs at once (or two test jobs on one CI host) sharing fixed
# /tmp names would merge each other's name directories.
WORK="$(mktemp -d -t tg-build-all.XXXXXX)" || exit 1
trap 'rm -rf "$WORK"' EXIT

# Optional S3 publishing: if config/s3.env sets S3_PUBLIC_BASE, link media to that
# public URL instead of relative vault paths.
[ -f "$S3_ENV_FILE" ] && { set -a; . "$S3_ENV_FILE"; set +a; }
MEDIA_URL=()
[ -n "${S3_PUBLIC_BASE:-}" ] && MEDIA_URL=(--media-base-url "$S3_PUBLIC_BASE")
# If a media manifest (the store's listing) exists, let the renderer resolve links even when
# the media is no longer stored on local disk: with a public base, or through the proxy.
{ [ -n "${S3_PUBLIC_BASE:-}" ] || [ -n "${MEDIA_PROXY_BASE:-}" ]; } && [ -f "$ROOT/config/media-manifest.txt" ] && \
  MEDIA_URL+=(--media-manifest "$ROOT/config/media-manifest.txt")
# Stage media OUTSIDE the vault so the vault is ALWAYS notes-only (no media folder in
# any code path). Default to data/media-stage when the caller didn't pick a dir.
MEDIA_STAGE="${MEDIA_STAGE:-$ROOT/data/media-stage}"; mkdir -p "$MEDIA_STAGE"
MEDIA_URL+=(--media-stage "$MEDIA_STAGE")

echo "[1/3] chat metadata..."
# Keep the previous list when Telegram cannot be asked (not signed in, network): the chats
# already exported still render with their names. Not asked at all when Telegram has signed this
# server out, or when daily.sh could not get the session's lock (TB_NO_TELEGRAM; _common.sh).
ASK_TELEGRAM=1
if [ -n "${TB_NO_TELEGRAM:-}" ] || [ -f "$TB_SIGNED_OUT" ]; then ASK_TELEGRAM=0; fi
if [ "$ASK_TELEGRAM" = 0 ]; then
  echo "  Telegram not asked; using the previous chat list"
  [ -s "$META" ] || echo '[]' > "$META"
elif "$TDL" chat ls -o json --storage "$ST" > "$META.tmp" 2>/dev/null && jq -e 'type == "array"' "$META.tmp" >/dev/null 2>&1; then
  mv "$META.tmp" "$META"
else
  rm -f "$META.tmp"
  echo "  chat list unavailable; using the previous one"
  [ -s "$META" ] || echo '[]' > "$META"
fi

echo "[2/3] user directory (DM contacts + members of the groups/channels the backup takes)..."
# Only the chats backup.sh takes (tb_select): a group over TELEGRAM_MAX_GROUP_MEMBERS is not backed
# up, so its members are not collected either.
if [ "$ASK_TELEGRAM" = 0 ]; then
  echo "  Telegram not asked; keeping the previous directory"
  [ -s "$USERS" ] || echo '{}' > "$USERS"
elif TAKEN="$(tb_select targets < "$META" | jq -r '.[] | select(.type != "private") | .id')"; then
  jq 'map(select(.type=="private")) | map({(.id|tostring): .visible_name}) | add' "$META" > "$WORK/udm.json"
  echo '{}' > "$WORK/ugrp.json"
  while read -r gid; do
    [ -n "$gid" ] || continue
    "$TDL" chat users -c "$gid" -o "$WORK/m.json" --storage "$ST" </dev/null >/dev/null 2>&1 || continue
    jq -s '(.[0]) * (((.[1].users // .[1]) // []) | map({(.id|tostring): ((.first_name//"")+(if (.last_name//"")!="" then " "+.last_name else "" end))}) | add // {})' \
       "$WORK/ugrp.json" "$WORK/m.json" > "$WORK/ugrp2.json" && mv "$WORK/ugrp2.json" "$WORK/ugrp.json"
  done <<<"$TAKEN"
  jq -s '(.[0]//{}) * (.[1]//{})' "$WORK/udm.json" "$WORK/ugrp.json" > "$USERS"
else
  echo "  the chat rule failed (config/chats.json, config/group-sizes.json?); keeping the previous directory"
  [ -s "$USERS" ] || echo '{}' > "$USERS"
fi
echo "  directory: $(jq 'length' "$USERS") names"

echo "[3/3] rendering all chats ${MOVE:+(moving media)}..."
# Each export's own vault folder. Without it two chats of the same name would share a folder again
# (the last one rendered overwrites the other's note), so stop rather than render.
declare -A VDIR=()
if ! DIRS="$(python3 "$BIN/vault-dirs.py" "$ROOT")"; then
  echo "  vault folders unknown (bin/vault-dirs.py failed); not rendering"
  exit 1
fi
while IFS=$'\t' read -r b vd; do [ -n "$b" ] && VDIR["$b"]="$vd"; done <<<"$DIRS"
for d in "$ROOT"/data/messages/*/; do
  [ -d "$d" ] || continue
  base=$(basename "$d"); id=${base%%__*}
  slug="${VDIR[$base]:-}"
  [ -n "$slug" ] || continue   # no messages exported yet
  meta=$(jq -c --arg id "$id" '.[] | select((.id|tostring)==$id)' "$META")
  name=$(jq -r '.visible_name // empty' <<<"$meta"); ctype=$(jq -r '.type // empty' <<<"$meta")
  [ -z "$name" ] && name="${base#*__}"; [ -z "$ctype" ] && ctype="private"
  python3 "$BIN/build-vault.py" --msgdir "$d" --mediadir "$ROOT/data/media/$base" \
    --vault "$VAULT" --slug "$slug" --name "$name" --ctype "$ctype" --users "$USERS" \
    ${MEDIA_URL[@]+"${MEDIA_URL[@]}"} $MOVE
done
echo "done -> $VAULT/Telegram"
