#!/usr/bin/env bash
# SPDX-License-Identifier: AGPL-3.0-only
# Runs INSIDE the importer container for ONE number: download -> decrypt -> parse.
# Usage: import.sh <phone-number>.  Produces /wa/result.<N>.json and /wa/.media-dir.<N>.
# The host orchestrator (scripts/whatsapp-import.sh) loops numbers, then does S3 upload + render.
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
[ "$SKIP_DOWNLOAD" = 1 ] || : "${WHATSAPP_BACKUP_EMAIL:?set WHATSAPP_BACKUP_EMAIL (the Google account of the backup)}"
# Each phone has its OWN 64-digit key: WHATSAPP_DECRYPTION_KEY_<number> wins, else the shared one.
KEYVAR="WHATSAPP_DECRYPTION_KEY_$N"
KEY="${!KEYVAR:-${WHATSAPP_DECRYPTION_KEY:-}}"
[ -n "$KEY" ] || { echo "[$N] no decryption key (set $KEYVAR in whatsapp.env)"; exit 4; }

# Use the MASTER token (aas_et/…): durable, auto-refreshes the short-lived access token each run.
# (A bare --token-file holds a ya29 access token that dies in ~1h -> daily downloads fail.)
MASTER="$WA/tokens/${WHATSAPP_BACKUP_EMAIL:-}_master.txt"
[ "$SKIP_DOWNLOAD" = 1 ] || [ -f "$MASTER" ] || { echo "no master token at $MASTER — run: wabdd token \"$WHATSAPP_BACKUP_EMAIL\" --master-token $MASTER (paste the oauth_token cookie)"; exit 1; }

KEYFILE="$(mktemp "$WA/.key.XXXXXX")"; chmod 600 "$KEYFILE"
DLLOG="$(mktemp "$WA/.dl-log.XXXXXX")"
trap 'rm -f "$KEYFILE" "$DLLOG"' EXIT
printf '%s' "${KEY//[[:space:]]/}" > "$KEYFILE"

OUT="$WA/backups/$N"
# WhatsApp keeps a FULL msgstore.db plus daily msgstore-increment-<k>.db deltas and renumbers them
# whenever it uploads a new full DB. wabdd never deletes local files, so drop the old increments
# (a few KB each, re-downloaded) — otherwise stale ones from the previous cycle linger.
rm -f "${OUT}-decrypted"/Databases/msgstore-increment-*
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
  if WHATSAPP_BACKUP_NAME="$N" python /work/whatsapp-importer/wabdd_download.py "${DL[@]}" 2>&1 | tee "$DLLOG"; then
    ok=1; break
  fi
  # auth rejection is PERMANENT (Google revoked the master token, e.g. after a password
  # change) — retrying only wastes 8×20s and then misreports "backup NOT FOUND"
  if grep -q "AuthException: Login failed" "$DLLOG"; then
    echo "[$N] Google REJECTED the master token (BadAuthentication — revoked). Re-mint it:"
    echo "     whatsapp-importer/remint-token.sh   (one browser-cookie paste, then auto-verifies)"
    exit 1
  fi
  echo "── [$N] download attempt $attempt failed (transient 5xx?) — resuming in 20s"
  sleep 20
done
if [ "$ok" != "1" ]; then
  # diagnose: is the backup simply MID-UPLOAD on Drive (incomplete) vs genuinely gone?
  if WHATSAPP_BACKUP_NAME="$N" LIST_ONLY=1 python /work/whatsapp-importer/wabdd_download.py \
       --master-token "$MASTER" --output "$OUT" --include-uploading 2>&1 | grep -q "$N"; then
    echo "[$N] backup is MID-UPLOAD/incomplete on Drive (wabdd skips partial backups). Not downloaded —"
    echo "     finish a WhatsApp backup on that phone (Settings→Chats→Backup→Back up), then it'll sync."
  else
    echo "[$N] backup NOT FOUND on Drive (removed, or WhatsApp backup disabled on that phone)."
  fi
  exit 1
fi

# when Drive last received this backup (for the host's "newest message too old" check)
grep -oE "^Backup: $N \([0-9T:.-]+Z\)" "$DLLOG" | tail -1 | grep -oE "[0-9T:.-]+Z" > "$WA/.backup-time.$N" || true
fi

if ! find "$OUT/Databases" -name 'msgstore*.crypt15' 2>/dev/null | grep -q . \
   && find "$OUT/Databases" -name 'msgstore*.crypt14' 2>/dev/null | grep -q .; then
  echo "[$N] NEEDS KEY: backup is CRYPT14 (encrypted with a key held by WhatsApp's servers, not a"
  echo "      64-digit key). On THAT phone: WhatsApp > Settings > Chats > Chat backup > End-to-end"
  echo "      encrypted backup > Turn on > 'Use 64-digit encryption key instead', save the key, tap"
  echo "      Back up; then put it in whatsapp.env as WHATSAPP_DECRYPTION_KEY_$N=<64 hex>."
  exit 4
fi

echo "── [$N] decrypt"
wabdd decrypt --key-file "$KEYFILE" dump "$OUT"      # writes to ${OUT}-decrypted/
DEC="${OUT}-decrypted"

# The decrypted DB lands in $DEC/Databases/msgstore.db and contacts in $DEC/Backups/wa.db. Media of
# an E2E backup is <sha256>.mcrypt1 in $OUT/Media and decrypts (real names) into $DEC/Media; older
# backups keep plaintext media in $OUT/Media. media_root picks the readable tree (empty = none).
DB="$(find "$DEC" -name 'msgstore.db' | head -1)"
if [ ! -f "$DB" ]; then
  if find "$OUT/Databases" -name 'msgstore*.crypt14' 2>/dev/null | grep -q .; then
    echo "[$N] backup is CRYPT14 (older, Google-account-key encrypted) — the 64-hex key only"
    echo "      decrypts CRYPT15 (E2E) backups. To import this number: enable 'End-to-end"
    echo "      encrypted backup' with a 64-digit key in WhatsApp on that phone, let one backup"
    echo "      run, then add ITS 64-digit key. Skipping $N."
  else
    echo "[$N] msgstore.db not found in $DEC (decrypt produced nothing)"
  fi
  exit 1
fi
WADB="$(find "$DEC" -name 'wa.db' | head -1 || true)"

# shellcheck source=media_root.sh
. /work/whatsapp-importer/media_root.sh
MROOT="$(media_root "$OUT")"

echo "── [$N] parse -> result.$N.json (media root: ${MROOT:-none})"
# Bring the decrypted DB into $OUT (scratch copy, removed below).
cd "$OUT"
cp -f "$DB" ./msgstore.db
[ -n "$WADB" ] && cp -f "$WADB" ./wa.db || true
# -m points the parser at the folder containing the READABLE Media/ so present media resolves to real
# file paths (…/Media/WhatsApp Images/IMG-….jpg); absent (old) media is correctly marked missing.
wtsexporter -a -d msgstore.db $([ -f ./wa.db ] && echo "-w ./wa.db") -m "${MROOT:-$OUT}" \
  --json "$WA/result.$N.json" --no-html --no-banner
rm -f ./msgstore.db ./wa.db

echo "── [$N] apply incremental backups (msgstore-increment-*.db)"
python /work/whatsapp-importer/wa_increments.py "$WA/result.$N.json" "$DEC/Databases" \
  --media-root "${MROOT:+$MROOT/Media}" --status "$WA/.increments.$N.json"

MEDIA_DIR="${MROOT:+$MROOT/Media}"      # host uploads THIS tree (never the .mcrypt1 folder)
printf '%s\n' "$MEDIA_DIR" > "$WA/.media-dir.$N"
echo "✅ [$N] parsed -> /wa/result.$N.json (media: ${MEDIA_DIR:-none})"
