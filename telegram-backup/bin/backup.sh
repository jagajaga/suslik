#!/usr/bin/env bash
# SPDX-License-Identifier: AGPL-3.0-only
# Daily incremental backup of Telegram chats via tdl.
# - Auto-includes all private DMs.
# - Auto-includes every group with at most TELEGRAM_MAX_GROUP_MEMBERS members (default 25; owner,
#   2026-11-19: "no groups backup where there are more than 25 people"). Counts come from
#   config/group-sizes.json (bin/group-sizes.py); a group with no known count is left out.
#   The groups in `keep_groups` of config/chats.json are taken whatever their size.
#   The rule is tb_select in _common.sh (build-all.sh uses it too).
# - Channels only when picked via bin/pick-chats.sh (config/chats.json): the owner's own.
# - Per-chat watermark (highest seen message id) is stored in config/state.json.
# - Each run exports messages with id > watermark, downloads their media,
#   then advances the watermark.
set -euo pipefail

. "$(dirname "${BASH_SOURCE[0]}")/_common.sh"
STORAGE="type=bolt,path=$ROOT/config/session"
STATE_FILE="$ROOT/config/state.json"
TB_DATA_DIR="$ROOT/data"
LOG_DIR="$ROOT/logs"
TODAY="$(date +%Y-%m-%d)"
NOW_ISO="$(date -u +%Y-%m-%dT%H:%M:%SZ)"
LOG_FILE="$LOG_DIR/backup-$TODAY.log"

INT64_MAX=9223372036854775807

ONLY_IDS=""
NO_BACKFILL=0
MAX_SIZE_HUMAN="25MB"   # default cap on media file size
NO_SIZE_LIMIT=1   # default: download ALL media (server has space)
NO_MEDIA=0        # --no-media: export the messages only (notes-only installations)
while [[ $# -gt 0 ]]; do
  case "$1" in
    --only) ONLY_IDS="$2"; shift 2 ;;
    --only=*) ONLY_IDS="${1#*=}"; shift ;;
    --no-backfill) NO_BACKFILL=1; shift ;;
    --max-size) MAX_SIZE_HUMAN="$2"; NO_SIZE_LIMIT=0; shift 2 ;;
    --max-size=*) MAX_SIZE_HUMAN="${1#*=}"; NO_SIZE_LIMIT=0; shift ;;
    --no-size-limit) NO_SIZE_LIMIT=1; shift ;;
    --no-media) NO_MEDIA=1; shift ;;
    -h|--help)
      cat <<EOF
Usage: $(basename "$0") [options]
  --only IDS         Restrict to specific chat IDs (comma-separated).
  --no-backfill      For any chat first seen (watermark = 0), seed the
                     watermark to the current latest id WITHOUT downloading
                     the history.
  --max-size SIZE    Skip media files larger than SIZE (default: 25MB).
                     Accepts: 25MB, 500KB, 1G, or raw bytes.
  --no-size-limit    Disable the size cap entirely (download every file).
  --no-media         Export messages only; download no media at all.
EOF
      exit 0 ;;
    *) echo "unknown arg: $1" >&2; exit 2 ;;
  esac
done

# Parse human size to bytes.
to_bytes() {
  local s="${1//[[:space:]]/}"
  shopt -s nocasematch
  if   [[ "$s" =~ ^([0-9]+)(kb?|kib?)$ ]];     then echo $((${BASH_REMATCH[1]} * 1024))
  elif [[ "$s" =~ ^([0-9]+)(mb?|mib?)$ ]];     then echo $((${BASH_REMATCH[1]} * 1024 * 1024))
  elif [[ "$s" =~ ^([0-9]+)(gb?|gib?)$ ]];     then echo $((${BASH_REMATCH[1]} * 1024 * 1024 * 1024))
  elif [[ "$s" =~ ^[0-9]+$ ]];                 then echo "$s"
  else shopt -u nocasematch; echo "ERR" ; return 1
  fi
  shopt -u nocasematch
}
MAX_BYTES=$(to_bytes "$MAX_SIZE_HUMAN") || { echo "bad --max-size: $MAX_SIZE_HUMAN" >&2; exit 2; }

mkdir -p "$TB_DATA_DIR" "$LOG_DIR"
[[ -f "$STATE_FILE" ]] || echo '{}' > "$STATE_FILE"

# Prevent concurrent runs from clobbering state.json (last-writer-wins would
# drop watermarks). mkdir is atomic, so it doubles as a lock.
LOCK_DIR="$ROOT/config/.lock"
if ! mkdir "$LOCK_DIR" 2>/dev/null; then
  echo "Another backup run appears to be in progress (lock: $LOCK_DIR)." >&2
  echo "If you're sure none is running, remove it: rm -rf '$LOCK_DIR'" >&2
  exit 1
fi
trap 'rm -rf "$LOCK_DIR"' EXIT

# Tee everything to the log file too.
exec > >(tee -a "$LOG_FILE") 2>&1

log()  { printf '[%s] %s\n' "$(date +%H:%M:%S)" "$*"; }
# Build a safe filesystem slug. Keeps Unicode (Cyrillic, emoji) intact and only
# neutralizes path-/shell-unsafe characters, collapsing whitespace to '_'.
# Returns empty if nothing meaningful survives (caller falls back to chat type).
slug() {
  local out
  out=$( { printf '%s' "$1" \
           | tr '/:\\",' '_____' \
           | tr -d '\000-\037' \
           | sed -E 's/[[:space:]]+/_/g; s/_+/_/g; s/^[._]+|[._]+$//g' \
           | perl -CS -ne 'chomp; print substr($_, 0, 60)'; } 2>/dev/null ) || true
  [[ -z "$out" || "$out" =~ ^_+$ ]] && out=""
  printf '%s' "$out"
}

log "=== Backup run started at $NOW_ISO ==="

# 1) Build the list of chats to back up: every 'private' + every 'group' + every picked channel.
log "Fetching chat list from Telegram..."
if ! ALL_CHATS="$("$TDL" chat ls -o json --storage "$STORAGE" 2>&1)" \
   || ! jq -e 'type == "array"' <<<"$ALL_CHATS" >/dev/null 2>&1; then
  log "ERROR: could not fetch chat list (auth expired or network down?)."
  log "       Try: $TDL login -T qr --storage '$STORAGE'"
  log "       tdl said: $(printf '%s' "$ALL_CHATS" | head -3 | tr '\n' ' ')"
  exit 1
fi

if [[ -n "$ONLY_IDS" ]]; then
  # --only names the chats itself: the size rule does not apply.
  log "Restricting to --only $ONLY_IDS"
  TARGETS="$(jq -c --arg s "$ONLY_IDS" '($s | split(",") | map(tonumber)) as $only
    | [.[] | select(.id | IN($only[])) | {id, type, name: .visible_name}]' <<<"$ALL_CHATS")"
else
  # Private chats; groups of at most TELEGRAM_MAX_GROUP_MEMBERS or in keep_groups; picked channels.
  TARGETS="$(tb_select targets <<<"$ALL_CHATS")"
  log "$(tb_select report <<<"$ALL_CHATS")"
fi

TOTAL=$(jq 'length' <<<"$TARGETS")
log "Targets: $TOTAL chats ($(jq '[.[] | select(.type=="private")] | length' <<<"$TARGETS") private, $(jq '[.[] | select(.type!="private")] | length' <<<"$TARGETS") groups/channels)"

# 2) For each chat: export new messages, download media, update watermark.
NEW_TOTAL=0
ERR_TOTAL=0

# Read all rows into an array up front so no pipe stays open across iterations
# (TTY-mode tdl was inheriting and stomping the iterator FD).
ROWS=()
while IFS= read -r row; do
  ROWS+=("$row")
done < <(jq -c '.[]' <<<"$TARGETS")

for row in "${ROWS[@]}"; do
  [[ -z "$row" ]] && continue
  CHAT_ID=$(jq -r '.id' <<<"$row")
  CHAT_TYPE=$(jq -r '.type' <<<"$row")
  CHAT_NAME=$(jq -r '.name' <<<"$row")
  SAFE="$(slug "$CHAT_NAME")"
  CHAT_SLUG="${CHAT_ID}__${SAFE:-$CHAT_TYPE}"
  # Top-level split: text under data/messages/<chat>, media under
  # data/media/<chat> — so 'data/media' can be made Dropbox online-only in one
  # action while 'data/messages' stays local.
  EXPORT_DIR="$TB_DATA_DIR/messages/$CHAT_SLUG"
  MEDIA_DIR="$TB_DATA_DIR/media/$CHAT_SLUG"
  mkdir -p "$EXPORT_DIR" "$MEDIA_DIR"

  WATERMARK=$(jq -r --arg k "$CHAT_ID" '.[$k].last_msg_id // 0' "$STATE_FILE")
  FROM=$((WATERMARK + 1))
  EXPORT_TMP="$EXPORT_DIR/.tmp-$TODAY.json"

  log "[$CHAT_TYPE $CHAT_ID] $CHAT_NAME  (watermark=$WATERMARK)"

  # --no-backfill: on first sight of a chat, just learn the current latest id
  # and skip downloading history.
  if [[ "$NO_BACKFILL" -eq 1 && "$WATERMARK" -eq 0 ]]; then
    if "$TDL" chat export -c "$CHAT_ID" -T last -i 1 --all -o "$EXPORT_TMP" \
         --storage "$STORAGE" >/dev/null 2>&1 \
       && [[ -s "$EXPORT_TMP" ]]; then
      SEED=$(jq '[.messages[].id] | (max // 0)' "$EXPORT_TMP" 2>/dev/null || echo 0)
    else
      SEED=0
    fi
    rm -f "$EXPORT_TMP"
    jq --arg k "$CHAT_ID" --argjson id "$SEED" --arg t "$NOW_ISO" \
       '.[$k] = {last_msg_id: $id, last_run: $t, seeded: true}' \
       "$STATE_FILE" > "$STATE_FILE.tmp"
    mv "$STATE_FILE.tmp" "$STATE_FILE"
    log "    seeded watermark to $SEED (no history downloaded)"
    continue
  fi

  # Full-fidelity archive: --raw keeps the complete MTProto struct (sender,
  # replies, reactions, formatting, forwards, edits, album grouping, media
  # details); --with-content also keeps top-level readable text/date/file.
  if ! "$TDL" chat export \
        -c "$CHAT_ID" \
        -T id -i "$FROM,$INT64_MAX" \
        --all --raw --with-content \
        -o "$EXPORT_TMP" \
        --storage "$STORAGE" 2>&1 | sed 's/^/    /'; then
    log "    ERROR exporting chat $CHAT_ID, skipping"
    rm -f "$EXPORT_TMP"
    ERR_TOTAL=$((ERR_TOTAL + 1))
    continue
  fi

  COUNT=$(jq '.messages | length' "$EXPORT_TMP" 2>/dev/null || echo 0)
  if [[ "$COUNT" -eq 0 ]]; then
    log "    no new messages"
    rm -f "$EXPORT_TMP"
    continue
  fi

  MAX_ID=$(jq '[.messages[].id] | max' "$EXPORT_TMP")
  log "    $COUNT new messages (up to id $MAX_ID)"
  NEW_TOTAL=$((NEW_TOTAL + COUNT))

  # Count total media messages in this batch (regardless of size).
  TOTAL_MEDIA=$(jq '[.messages[] | select(.file != "" and .file != null)] | length' "$EXPORT_TMP")

  if [[ "$NO_MEDIA" -eq 1 && "$TOTAL_MEDIA" -gt 0 ]]; then
    log "    $TOTAL_MEDIA media message(s) not downloaded (--no-media)"
    TOTAL_MEDIA=0
  elif [[ "$TOTAL_MEDIA" -eq 0 ]]; then
    log "    (no media in this batch)"
  else
    # Build the download manifest. With size limit, do a second filtered
    # export. Without, reuse the full export.
    if [[ "$NO_SIZE_LIMIT" -eq 1 ]]; then
      DL_MANIFEST="$EXPORT_TMP"
      SMALL_MEDIA="$TOTAL_MEDIA"
    else
      DL_MANIFEST="$EXPORT_DIR/.dl-$TODAY.json"
      if ! "$TDL" chat export \
            -c "$CHAT_ID" \
            -T id -i "$FROM,$INT64_MAX" \
            --all \
            -f "Media.Size > 0 and Media.Size <= $MAX_BYTES" \
            -o "$DL_MANIFEST" \
            --storage "$STORAGE" >/dev/null 2>&1; then
        log "    WARN: size-filter export failed, downloading everything in batch"
        DL_MANIFEST="$EXPORT_TMP"
        SMALL_MEDIA="$TOTAL_MEDIA"
      else
        SMALL_MEDIA=$(jq '[.messages[] | select(.file != "" and .file != null)] | length' "$DL_MANIFEST")
      fi
    fi

    SKIPPED=$(( TOTAL_MEDIA - SMALL_MEDIA ))
    log "    media: $SMALL_MEDIA to download, $SKIPPED skipped (>$MAX_SIZE_HUMAN)"

    if [[ "$SMALL_MEDIA" -gt 0 ]]; then
      # Bounded: a download that stalls (11-11: one group sat at 0 B for 115 h) held the daily lock for
      # a week and every later run skipped. --skip-same makes the next run resume where this one stopped.
      if ! timeout --kill-after=60 "${TELEGRAM_DOWNLOAD_TIMEOUT:-3600}" "$TDL" download \
            -f "$DL_MANIFEST" \
            -d "$MEDIA_DIR" \
            --skip-same \
            --storage "$STORAGE" 2>&1 | sed 's/^/    /'; then
        log "    WARN: media download had errors (watermark NOT advanced; will retry next run)"
        mv -f "$EXPORT_TMP" "$EXPORT_DIR/$TODAY.partial.json"
        [[ "$DL_MANIFEST" != "$EXPORT_TMP" ]] && rm -f "$DL_MANIFEST"
        ERR_TOTAL=$((ERR_TOTAL + 1))
        continue
      fi
    fi
    [[ "$DL_MANIFEST" != "$EXPORT_TMP" ]] && rm -f "$DL_MANIFEST"
  fi

  # Move the export JSON into place and advance the watermark.
  FINAL="$EXPORT_DIR/$TODAY.json"
  if [[ -f "$FINAL" ]]; then
    # Append today's batch into the existing dated file if rerunning same day.
    jq -s '{id: .[0].id, messages: (.[0].messages + .[1].messages)}' \
       "$FINAL" "$EXPORT_TMP" > "$FINAL.merge"
    mv "$FINAL.merge" "$FINAL"
    rm -f "$EXPORT_TMP"
  else
    mv "$EXPORT_TMP" "$FINAL"
  fi

  # Update state. F-011: only overwrite state.json if jq SUCCEEDED and produced non-empty valid
  # JSON — otherwise a jq/parse/disk error would move a truncated .tmp over state.json and wipe
  # every chat's watermark. Guarded (in `if`, exempt from set -e) so one bad chat keeps prior state.
  if jq --arg k "$CHAT_ID" --argjson id "$MAX_ID" --arg t "$NOW_ISO" \
        '.[$k] = {last_msg_id: $id, last_run: $t}' \
        "$STATE_FILE" > "$STATE_FILE.tmp" \
     && [[ -s "$STATE_FILE.tmp" ]] && jq -e . "$STATE_FILE.tmp" >/dev/null 2>&1; then
    mv "$STATE_FILE.tmp" "$STATE_FILE"
  else
    echo "WARN: state update for chat $CHAT_ID failed jq/validation — keeping previous state.json" >&2
    rm -f "$STATE_FILE.tmp"
  fi
done

log "=== Done. New messages: $NEW_TOTAL.  Chats with errors: $ERR_TOTAL.  Log: $LOG_FILE ==="
[[ "$ERR_TOTAL" -eq 0 ]]
