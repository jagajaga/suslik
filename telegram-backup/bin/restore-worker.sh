#!/usr/bin/env bash
# SPDX-License-Identifier: AGPL-3.0-only
# Restore one friend's FULL dialog with the old account (TELEGRAM_EXPORT_SELF_ID) into the
# vault as Telegram/<Name>/<Name>-Restored.md. Auto-detects the friend's user id
# (FromID of an outgoing message) and titles the note with the name from YOUR
# address book (config/users.json); falls back to a name passed from the web form.
# Pushes notes -> bridge -> devices, media -> S3 (+Dropbox), notifies the control
# bot, then deletes the friend's session. Detached: survives the friend closing the tab.
#
# Usage: restore-worker.sh <session_dir> [fallback_name] [chat_id]
#   RESTORE_NO_KILL=1 -> keep the session (dry-runs)
set -uo pipefail
. "$(dirname "${BASH_SOURCE[0]}")/_common.sh"
tb_require VAULT_HOST_DIR RCLONE_BIN MEDIA_REMOTE TELEGRAM_EXPORT_SELF_ID
cd "$ROOT" || exit 1
RCLONE="$RCLONE_BIN"
MEDIA_DEST="${MEDIA_REMOTE}Telegram/media"
MIRROR="${TELEGRAM_MEDIA_MIRROR_REMOTE:-}"
[ -f "$S3_ENV_FILE" ] && { set -a; . "$S3_ENV_FILE"; set +a; }
[ -f config/bot.env ] && { set -a; . config/bot.env; set +a; }

SESS="${1:?session_dir required}"
FALLBACK_NAME="${2:-}"
CHAT="${3:-$TELEGRAM_EXPORT_SELF_ID}"
STORAGE="type=bolt,path=$SESS/session.bolt"
BRIDGE_VAULT="$VAULT_HOST_DIR"
INT64_MAX=9223372036854775807
TOKEN=$(basename "$SESS")

mkdir -p logs
LOG="logs/restore-$(date +%F-%H%M%S)-$$.log"; exec >> "$LOG" 2>&1

notify(){ [ -n "${TG_BOT_TOKEN:-}" ] && curl -s \
  "https://api.telegram.org/bot$TG_BOT_TOKEN/sendMessage" \
  --data-urlencode "chat_id=${TG_BOT_OWNER:-${TELEGRAM_OWNER_ID:-}}" --data-urlencode "text=$1" >/dev/null 2>&1 || true; }

SESSION_KILLED=0
kill_session(){
  [ "$SESSION_KILLED" = 1 ] && return                      # idempotent: explicit call + EXIT trap
  [ "${RESTORE_NO_KILL:-0}" = 1 ] && { echo "RESTORE_NO_KILL=1 -> leaving session in place"; SESSION_KILLED=1; return; }
  rm -rf "$SESS" && echo "session deleted (auth key destroyed -> session unusable)"; SESSION_KILLED=1
}
trap kill_session EXIT   # safety net: ALWAYS kill the session, even on error/crash

mkslug(){ printf '%s' "$1" | tr '/:\\",' '_____' | tr -d '\000-\037' \
            | sed -E 's/[[:space:]]+/_/g; s/_+/_/g; s/^[._]+|[._]+$//g' \
            | perl -CS -ne 'chomp; print substr($_,0,60)'; }

echo "=== RESTORE token=$TOKEN chat=$CHAT $(date -u +%FT%TZ) ==="
WORK="data/restore/$TOKEN"; rm -rf "$WORK"; mkdir -p "$WORK/messages" "$WORK/media"

echo "[1/8] cache dialogs (peer resolution) + export full dialog ..."
# Populate tdl's peer cache first so it can resolve the user — including a DELETED
# account, which can't be looked up fresh but IS in the dialog list. Mirrors backup.sh.
# Retry: just after login tdl may still hold the bolt session lock for a moment.
CHATLS_OK=0
for a in 1 2 3 4 5; do
  # NB: -o is a FORMAT flag ([table,json]) — use `-o json > file`, not `-o <file>`
  # (the latter exits 1). chats.json is real JSON we later use to auto-detect the name.
  "$TDL" chat ls -o json --storage "$STORAGE" > "$WORK/chats.json" 2>>"$LOG" \
    && { echo "  dialogs cached (attempt $a)"; CHATLS_OK=1; break; }
  echo "  chat ls attempt $a failed; retry in 3s ..."; sleep 3
done
# chat ls never worked -> the session isn't authorized (login didn't really complete),
# NOT a "missing chat" problem. Say so clearly instead of blaming the chat list.
if [ "$CHATLS_OK" != 1 ]; then
  notify "❌ Restore failed: login didn't complete (session not authorized — e.g. wrong 2FA password). Ask them to log in again."; exit 1
fi
# Instant heads-up: login worked. The full-dialog export below can take a few minutes,
# so ping now (the friend's name isn't known until the export is parsed in step [2/7]).
notify "🔄 New restore: login OK — exporting the chat (can take a few minutes)…"
if ! "$TDL" chat export -c "$CHAT" -T id -i "0,$INT64_MAX" --all --with-content --raw \
       -o "$WORK/messages/export.json" --storage "$STORAGE"; then
  notify "❌ Restore failed: couldn't export the dialog (chat $CHAT). Is it in your chat list?"; exit 1
fi
NMSG=$(python3 -c "import json;print(len(json.load(open('$WORK/messages/export.json')).get('messages',[])))" 2>/dev/null || echo 0)
echo "  exported $NMSG messages"
[ "${NMSG:-0}" -eq 0 ] && { notify "⚠️ Logged in, but found no dialog with chat $CHAT. Nothing saved."; exit 0; }

echo "[2/8] identify friend + resolve name from your address book ..."
FRIEND_ID=$(python3 -c "
import json
ms=json.load(open('$WORK/messages/export.json')).get('messages',[])
ids=[((m.get('raw') or {}).get('FromID') or {}).get('UserID') for m in ms if (m.get('raw') or {}).get('Out')]
ids=[i for i in ids if i]
print(ids[0] if ids else '')" 2>/dev/null)
NAME=$(python3 -c "
import json,os
db=json.load(open('config/users.json')) if os.path.exists('config/users.json') else {}
print((db.get('$FRIEND_ID') or '').strip())" 2>/dev/null)
[ -z "$NAME" ] && NAME="$FALLBACK_NAME"
# Auto-detect: a friend you DON'T have in your address book still carries their own
# name in their dialog list — their "Saved Messages" entry, whose chat id == their own
# user id (== FRIEND_ID). Use it before falling back to a bare friend-<id> placeholder.
if [ -z "$NAME" ] && [ -n "$FRIEND_ID" ] && [ -s "$WORK/chats.json" ]; then
  NAME=$(python3 -c "
import json
try: chats=json.load(open('$WORK/chats.json'))
except Exception: chats=[]
if isinstance(chats,dict): chats=chats.get('chats') or []
fid=int('$FRIEND_ID')
print(next((((c or {}).get('visible_name') or '').strip() for c in chats if isinstance(c,dict) and c.get('id')==fid), ''))" 2>/dev/null)
  [ -n "$NAME" ] && echo "  auto-detected friend's own Telegram name: '$NAME'"
fi
[ -z "$NAME" ] && [ -n "$FRIEND_ID" ] && NAME="friend-$FRIEND_ID"
[ -z "$NAME" ] && NAME="friend-$CHAT"
slug=$(mkslug "$NAME"); [ -z "$slug" ] && slug="friend-$CHAT"
# Collision: if a -Restored note for this slug already exists for a DIFFERENT friend, suffix the id.
EXIST="vault/Telegram/$slug/$slug-Restored.md"
if [ -f "$EXIST" ] && [ "$(grep -m1 '^chat_id:' "$EXIST" | sed 's/chat_id:[[:space:]]*//')" != "$FRIEND_ID" ]; then
  slug="${slug}_${FRIEND_ID}"; echo "  slug collision -> using $slug"
fi
STAGE="$WORK/stage"   # per-token media staging (NOT the shared vault) -> concurrency-safe
echo "  friend_id=$FRIEND_ID  name='$NAME'  slug='$slug'"
# Tell the control bot a restore just started (earliest point we know the friend's name).
notify "⏳ Restore: $NAME — $NMSG messages exported, downloading media…"

echo "[3/8] download media (direct refs via getmedia) ..."
DL_RAW=$(python3 -c "import json;ms=json.load(open('$WORK/messages/export.json')).get('messages',[]);print(sum(1 for m in ms if ((m.get('raw') or {}).get('Media'))))" 2>/dev/null || echo 0)
DL_EXPECTED=$(python3 -c "import json;ms=json.load(open('$WORK/messages/export.json')).get('messages',[]);print(sum(1 for m in ms if (m.get('file') or '').strip()))" 2>/dev/null || echo 0)
echo "  media in chat: $DL_RAW raw · $DL_EXPECTED with a downloadable file ref"
# tdl's own `download -f` re-fetches each message from the dialog before downloading; for a
# DELETED account's dialog that re-fetch returns nothing -> 0 files. getmedia (our gotd-based
# tool) downloads straight from the file references already captured in the --raw export
# (no message re-fetch), so deleted-account media downloads fine.
"$BIN/getmedia" -storage "$SESS/session.bolt" -export "$WORK/messages/export.json" \
  -dir "$WORK/media" -dialog "$CHAT" 2>&1 | tail -8 || echo "  getmedia exited non-zero"
DL_GOT=$(find "$WORK/media" -type f 2>/dev/null | wc -l)
echo "  downloaded $DL_GOT media files (expected ~$DL_EXPECTED)"

# The Telegram session has done its only job (export + media download). Kill it NOW so it's
# never held during the S3/Dropbox uploads below — those are all local/S3/Dropbox and need
# no session. (For a huge chat the Dropbox mirror can take an hour; no reason to keep a live
# login that long.) The EXIT trap remains as a safety net.
kill_session

echo "[4/8] render note (-Restored, peer-self) ..."
python3 "$BIN/build-vault.py" --msgdir "$WORK/messages" --mediadir "$WORK/media" \
  --vault vault --slug "$slug" --name "$NAME" --ctype private --users config/users.json \
  ${S3_PUBLIC_BASE:+--media-base-url "$S3_PUBLIC_BASE"} --media-stage "$STAGE" \
  ${FRIEND_ID:+--chat-id "$FRIEND_ID"} --peer-self --suffix=-Restored --move

echo "[5/8] media -> encrypted S3 (mediacrypt; the note links point at the decrypting proxy) ..."
if [ -n "${S3_REMOTE:-}" ] && [ -d "$STAGE/$slug" ]; then
  # `move`: delete each local file the moment it's confirmed in S3 (frees disk during upload).
  "$RCLONE" move "$STAGE/$slug" "$MEDIA_DEST/$slug" \
    --transfers 8 --delete-empty-src-dirs --stats 0 || echo "  S3 upload errors"
  MTMP="config/.manifest.$$.tmp"
  if "$RCLONE" lsf -R --files-only "$MEDIA_DEST" \
        > "$MTMP" 2>/dev/null && [ -s "$MTMP" ]; then
    mv "$MTMP" config/media-manifest.txt
  else rm -f "$MTMP"; fi
fi

echo "[6/8] push note -> bridge vault -> devices ..."
python3 "$BIN/owned_notes.py" copy vault/Telegram "$BRIDGE_VAULT/Telegram${TB_ACCOUNT:+/_$TB_ACCOUNT}" --only "$slug" \
  --ledger data/owned-notes.json --exclude-dir media || echo "  notes copy had errors"

echo "[7/8] notify (note + media are already live on your devices via S3) ..."
if [ "${DL_GOT:-0}" -eq 0 ] && [ "${DL_RAW:-0}" -gt 0 ]; then
  # Chat has media but NONE could be fetched. Tell the owner honestly and KEEP the work
  # dir (export.json + log) so the cause is diagnosable on inspection / next run.
  notify "⚠️ $NAME: chat saved ($NMSG msgs) but media couldn't be downloaded (0 of $DL_RAW media; $DL_EXPECTED had a file ref). Work dir kept."
  echo "  media shortfall -> KEEPING work dir $WORK for diagnosis"
else
  notify "✅ chat with $NAME is restored and saved to Telegram/$slug/$slug-Restored.md ($NMSG messages, $DL_GOT media)"
  rm -rf "$WORK" && echo "  freed local work dir ($WORK)"
fi

# Backup the media to Dropbox LAST and best-effort. S3 is the primary store (the notes link
# to it and are already live on devices), so a slow / rate-limited Dropbox mirror no longer
# delays the restore or holds the session. Huge chats may throttle Dropbox
# (too_many_write_operations); whatever doesn't finish here is healed by the next daily
# S3->Dropbox sync.
echo "[8/8] mirror media S3 -> Dropbox (backup, best-effort) ..."
if [ -n "${S3_REMOTE:-}" ] && [ -n "$MIRROR" ] && [ "${DL_GOT:-0}" -gt 0 ]; then
  "$RCLONE" copy "$MEDIA_DEST/$slug" "$MIRROR/$slug" \
    --transfers 4 --tpslimit 8 --stats 0 || echo "  Dropbox mirror errors (S3 has it; daily run will heal)"
fi
echo "=== RESTORE DONE $(date -u +%FT%TZ) ==="
# session was killed right after [3] download; EXIT trap is a safety net
