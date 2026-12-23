#!/usr/bin/env bash
# SPDX-License-Identifier: AGPL-3.0-only
# Runs INSIDE the importer container for ONE number: download -> decrypt -> parse.
# Usage: import.sh <phone-number>.  Produces /wa/result.<N>.json and /wa/.media-dir.<N>.
# The host orchestrator (scripts/whatsapp-import.sh) loops numbers, then does S3 upload + render.
# Exit 4: the owner must give this number a key; 5: its Google account needs a sign-in; 6: its backup is still
# uploading from the phone (wabdd skips it until the phone finishes). Each way
# /wa/.reason.<N> names why in one word (the host turns it into this number's health status).
set -euo pipefail
WA=/wa
N="${1:?usage: import.sh <phone-number>}"
# Settings and keys: the importer's private file when there is one (the first host), else this
# container's environment (stack/compose.yml gives it the account from config/instance.env and
# the keys from its own secrets file).
CFG="$WA/whatsapp.env"
if [ -f "$CFG" ]; then
  # shellcheck disable=SC1090
  set -a; . "$CFG"; set +a
fi
SKIP_DOWNLOAD="${WHATSAPP_SKIP_DOWNLOAD:-0}"       # 1: decrypt and parse the backup already on disk
REASON="$WA/.reason.$N"
rm -f "$REASON"
because() { printf '%s\n' "$1" > "$REASON"; }     # why this number stopped, for its health status
# Each phone may back up to its own Google account: WHATSAPP_BACKUP_EMAIL_<number>, else the default.
EMAILVAR="WHATSAPP_BACKUP_EMAIL_$N"
EMAIL="${!EMAILVAR:-${WHATSAPP_BACKUP_EMAIL:-}}"
[ "$SKIP_DOWNLOAD" = 1 ] || [ -n "$EMAIL" ] || { echo "[$N] no Google account: set WHATSAPP_BACKUP_EMAIL (or $EMAILVAR)"; because no_account; exit 5; }
# WHATSAPP_APP_<number>=business: a WhatsApp Business number (wabdd_download.py asks as that app)
APPVAR="WHATSAPP_APP_$N"
APP="${!APPVAR:-}"
case "$APP" in ""|business) ;; *) echo "[$N] $APPVAR must be empty or business"; because bad_setting; exit 1 ;; esac
# Each phone has its OWN 64-character key: WHATSAPP_DECRYPTION_KEY_<number> wins, else the shared one.
KEYVAR="WHATSAPP_DECRYPTION_KEY_$N"
OWN_KEY=0; [ -n "${!KEYVAR:-}" ] && OWN_KEY=1
KEY="${!KEYVAR:-${WHATSAPP_DECRYPTION_KEY:-}}"
[ -n "$KEY" ] || { echo "[$N] no decryption key: ./install secret $KEYVAR"; because no_key; exit 4; }

# Use the MASTER token (aas_et/…): durable, auto-refreshes the short-lived access token each run.
# (A bare --token-file holds a ya29 access token that dies in ~1h -> daily downloads fail.)
MASTER="$WA/tokens/${EMAIL}_master.txt"
[ "$SKIP_DOWNLOAD" = 1 ] || [ -f "$MASTER" ] || { echo "[$N] not signed in to its Google account (no master token): ./install module login whatsapp --number $N"; because no_signin; exit 5; }

KEYFILE="$(mktemp "$WA/.key.XXXXXX")"; chmod 600 "$KEYFILE"
DLLOG="$(mktemp "$WA/.dl-log.XXXXXX")"
trap 'rm -f "$KEYFILE" "$DLLOG"' EXIT
printf '%s' "${KEY//[[:space:]]/}" > "$KEYFILE"

OUT="$WA/backups/$N"
# the backup in $OUT is CRYPT14 only (encrypted with a key WhatsApp's servers hold: this phone needs its own key)
crypt14_only() {
  ! find "$OUT/Databases" -name 'msgstore*.crypt15' 2>/dev/null | grep -q . \
    && find "$OUT/Databases" -name 'msgstore*.crypt14' 2>/dev/null | grep -q .
}
# WhatsApp keeps a FULL msgstore.db plus daily msgstore-increment-<k>.db deltas and renumbers them
# whenever it uploads a new full DB. wabdd never deletes local files, so drop the old increments
# (a few KB each, re-downloaded) — otherwise stale ones from the previous cycle linger.
rm -f "$WA/.backup-time.$N" "$WA/.increments.$N.json"     # this run's freshness evidence only
if [ "$SKIP_DOWNLOAD" = 1 ]; then
  echo "── [$N] download skipped (WHATSAPP_SKIP_DOWNLOAD=1): using the backup already in $OUT"
  [ -d "$OUT/Databases" ] || { echo "[$N] no backup in $OUT"; exit 1; }
else
rm -f "$OUT"/Databases/msgstore-increment-*
echo "── [$N] download (media included: ${WHATSAPP_INCLUDE_MEDIA:-1})"
DL=(--master-token "$MASTER" --output "$OUT")
[ "${WHATSAPP_INCLUDE_MEDIA:-1}" = "1" ] || DL+=(--exclude "Media/*")
# Google's backup API throws transient 5xx on big media; wabdd has no internal retry but DOES
# skip already-downloaded files (md5 check), so re-running resumes. Retry until it completes.
ok=0
for attempt in $(seq 1 8); do
  if WHATSAPP_BACKUP_NAME="$N" WHATSAPP_APP="$APP" python /work/whatsapp-importer/wabdd_download.py "${DL[@]}" 2>&1 | tee "$DLLOG"; then
    if ! grep -q "^Backup: $N (" "$DLLOG"; then
      echo "[$N] download did not confirm the requested phone"
      because wrong_backup
      exit 1
    fi
    ok=1; break
  fi
  grep -q "backups/$N is still uploading" "$DLLOG" && break
  # auth rejection is PERMANENT (Google revoked the master token, e.g. after a password
  # change) — retrying only wastes 8×20s and then misreports "backup NOT FOUND"
  if grep -q "AuthException: Login failed" "$DLLOG"; then
    if [ "$APP" = business ]; then
      echo "[$N] Google refused a WhatsApp Business token for this account (the Business download is"
      echo "     unproven: docs/modules/whatsapp.md). If other numbers of this account still download, the"
      echo "     sign-in is fine and Business backups cannot be read this way."
    else
      echo "[$N] Google REJECTED the master token (BadAuthentication — revoked). Sign in again:"
      echo "     ./install module login whatsapp --number $N   (whatsapp-importer/remint-token.sh $N on a host with whatsapp.env)"
    fi
    because signin_refused
    exit 5
  fi
  echo "── [$N] download attempt $attempt failed (transient 5xx?) — resuming in 20s"
  sleep 20
done
if [ "$ok" != "1" ]; then
  # diagnose: is the backup simply MID-UPLOAD on Drive (incomplete) vs genuinely gone?
  uploading=0
  # grep reads the whole listing (not -q): stopping at the first match closed the pipe under a listing still being
  # written, and with pipefail its broken pipe read as "not found".
  if WHATSAPP_BACKUP_NAME="$N" WHATSAPP_APP="$APP" LIST_ONLY=1 python /work/whatsapp-importer/wabdd_download.py \
       --master-token "$MASTER" --output "$OUT" --include-uploading 2>&1 | grep "$N" >/dev/null; then
    echo "[$N] backup is MID-UPLOAD/incomplete on Drive (wabdd skips partial backups). Not downloaded —"
    echo "     finish a WhatsApp backup on that phone (Settings→Chats→Backup→Back up), then it'll sync."
    # wabdd said so itself: the phone has not finished uploading it (not a failure of the import)
    grep -q "backups/$N is still uploading" "$DLLOG" && uploading=1
  else
    echo "[$N] backup NOT FOUND on Drive (removed, WhatsApp backup disabled on that phone, or it backs up"
    echo "     to another Google account: set $EMAILVAR)."
    because not_found
  fi
  # A phone known to wait for its own key (the last run said so, or the backup an earlier run downloaded is CRYPT14),
  # still without one: no download can import it until the key is added, so it still needs its key; a download that
  # fails meanwhile (its backup mid-upload) is not a failure of the import.
  was=""
  if [ "$OWN_KEY" = 0 ]; then
    if grep -q '"state": "needs_key"' "$WA/.status.$N.json" 2>/dev/null; then
      was="$(sed -nE 's/.*"why": "([a-z_]+)".*/\1/p' "$WA/.status.$N.json" | head -1)"; was="${was:-crypt14}"
    elif crypt14_only; then
      was=crypt14
    fi
  fi
  if [ -n "$was" ]; then
    echo "[$N] still needs its own 64-character key, as before: ./install secret $KEYVAR"
    because "$was"
    exit 4
  fi
  # 2026-12-09: +6107's backup stayed mid-upload for days and the whole import read "failed" ("It stopped with an
  # error"), though the other phones imported and its earlier messages stay. The phone has to finish it: say that.
  if [ "$uploading" = 1 ]; then
    because uploading
    exit 6
  fi
  exit 1
fi

# when Drive last received this backup (for the host's "newest message too old" check)
grep -oE "^Backup: $N \([0-9T:.-]+Z\)" "$DLLOG" | tail -1 | grep -oE "[0-9T:.-]+Z" > "$WA/.backup-time.$N" || true
fi

if crypt14_only; then
  echo "[$N] NEEDS KEY: backup is CRYPT14 (encrypted with a key held by WhatsApp's servers, not a"
  echo "      64-character key). On THAT phone: WhatsApp > Settings > Chats > Chat backup > End-to-end"
  echo "      encrypted backup > Turn on > 'Use 64-digit encryption key instead', save the key, tap"
  echo "      Back up; then: ./install secret $KEYVAR"
  because crypt14
  exit 4
fi

not_opened() {   # the key did not open the database: a number on the default key needs its own
  if [ "$OWN_KEY" = 0 ]; then
    echo "[$N] the default key (WHATSAPP_DECRYPTION_KEY) does not open this phone's backup: it needs its"
    echo "     own 64-character key: ./install secret $KEYVAR"
    because wrong_key
    exit 4
  fi
  echo "[$N] decrypt FAILED with $KEYVAR (a wrong key, or a damaged download)"
  because decrypt_failed
  exit 1
}
echo "── [$N] decrypt"
# wabdd can exit 0 with no database or with unreadable bytes. Stage the new database
# and increments together so a failed restore never replaces the last good set.
LIVE="${OUT}-decrypted"
DEC="$(mktemp -d "$WA/.restore.XXXXXX")"
cleanup() {
  rm -f "$KEYFILE" "$DLLOG"
  if [ -d "$DEC/previous" ] && [ ! -e "$LIVE/Databases" ]; then
    mv "$DEC/previous" "$LIVE/Databases" || return 1
  fi
  rm -rf -- "$DEC"
}
trap cleanup EXIT
# Reuse the media cache without making a second copy of every attachment.
mkdir -p "$LIVE/Media"
ln -s "$LIVE/Media" "$DEC/Media"
wabdd decrypt --key-file "$KEYFILE" dump "$OUT" --output "$DEC" || not_opened
DB="$DEC/Databases/msgstore.db"
if [ ! -s "$DB" ] || ! python3 - "$DB" <<'PYTHON'
import sqlite3
import sys
from pathlib import Path

try:
    with sqlite3.connect(Path(sys.argv[1]).as_uri() + "?mode=ro&immutable=1", uri=True) as db:
        db.execute("SELECT 1 FROM chat LIMIT 1").fetchone()
except sqlite3.DatabaseError:
    sys.exit(1)
PYTHON
then
  echo "[$N] restore did not produce a readable WhatsApp database"
  not_opened
fi
WADB="$(find "$DEC" -name 'wa.db' | head -1 || true)"

# shellcheck source=media_root.sh
. /work/whatsapp-importer/media_root.sh
MROOT="$(media_root "$OUT")"

echo "── [$N] parse -> result.$N.json (media root: ${MROOT:-none})"
# The full backup and its increments are parsed into a new file that replaces result.$N.json only when
# both succeeded: a failed step leaves the previous result (with the increments it had) for the render,
# never one cut back to the last full backup.
NEW="$WA/result.$N.json.new"
rm -f "$NEW"
# Keep exporter scratch files inside this restore, away from earlier downloads.
cd "$DEC"
# -m points the parser at the folder containing the READABLE Media/ so present media resolves to real
# file paths (…/Media/WhatsApp Images/IMG-….jpg); absent (old) media is correctly marked missing.
contacts=()
[ -z "$WADB" ] || contacts=(-w "$WADB")
wtsexporter -a -d "$DB" "${contacts[@]}" -m "${MROOT:-$OUT}" \
  --json "$NEW" --no-html --no-banner
cd "$WA"

echo "── [$N] apply incremental backups (msgstore-increment-*.db)"
# Every downloaded increment must be decrypted and readable: otherwise this number fails (its health says why)
# instead of reporting the full backup's last message as the newest.
if ! python /work/whatsapp-importer/wa_increments.py "$NEW" "$DEC/Databases" --encrypted-dir "$OUT/Databases" \
     --media-root "${MROOT:+$MROOT/Media}" --status "$WA/.increments.$N.json"; then
  echo "[$N] the daily increment backups could not be read: messages after the last full backup are NOT imported"
  rm -f "$NEW" "$WA/.increments.$N.json"
  because increments_unread
  exit 1
fi
if [ -d "$LIVE/Databases" ]; then mv "$LIVE/Databases" "$DEC/previous"; fi
mv "$DEC/Databases" "$LIVE/Databases"
if [ -d "$DEC/Backups" ]; then
  mkdir -p "$LIVE/Backups"
  cp -a "$DEC/Backups/." "$LIVE/Backups/"
fi
mv -f "$NEW" "$WA/result.$N.json"

MEDIA_DIR="${MROOT:+$MROOT/Media}"      # host uploads THIS tree (never the .mcrypt1 folder)
printf '%s\n' "$MEDIA_DIR" > "$WA/.media-dir.$N"
echo "✅ [$N] parsed -> /wa/result.$N.json (media: ${MEDIA_DIR:-none})"
