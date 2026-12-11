#!/usr/bin/env bash
# SPDX-License-Identifier: AGPL-3.0-only
# HOST orchestrator for the WhatsApp import (multi-number). Mirrors the Telegram media→S3 flow.
# Per number: container download+decrypt+parse, then host rclone uploads its DECRYPTED media to the
# rclone crypt remote `mediacrypt:` (encrypted client-side, private bucket, `enc/` prefix — same
# scheme as Telegram; no Dropbox mirror for WhatsApp, per request). Raw media never enters the vault.
# Finally renders ALL numbers in one pass -> vault WhatsApp/ + data/whatsapp-messages.jsonl (notes
# link to the decrypting media proxy, https://$DOMAIN/secure/media, never to a public S3 URL).
# Never touches the Telegram backfill, the graph, or the gateway. Idempotent.
# Each number may back up to its own Google account (WHATSAPP_BACKUP_EMAIL_<number>) and be a WhatsApp
# Business one (WHATSAPP_APP_<number>); one failing number never stops the others, and each run leaves
# that number's result in $WA_DATA/.status.<number>.json for the health monitor (docs/modules/whatsapp.md).
set -euo pipefail
ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$ROOT"
. config/instance_settings.sh    # also exports PUID/PGID/WHATSAPP_DATA_DIR for the importer compose file
WA_DATA="$ROOT/whatsapp-importer/data"
S3ENV="${MEDIA_S3_ENV:?set MEDIA_S3_ENV in config/instance.env}"
MEDIA=on
if [ "${STACK_LAYOUT:-legacy}" = hardened ]; then
  # An installation made by ./install: this script runs in the scheduler, and the two tools run
  # as the stack's own containers (stack/compose.yml), started through the socket proxy. The
  # importer gets the keys from its own secrets file; the account and the numbers are settings.
  [ -d "$WA_DATA" ] || { echo "FATAL: $WA_DATA is missing — ./install module add whatsapp" >&2; exit 1; }
  IMPORTER=(scripts/stack run --rm -T -e WHATSAPP_SKIP_DOWNLOAD -e WHATSAPP_INCLUDE_MEDIA)
  IMPORTER_SERVICE=whatsapp-importer
  RCLONE=(scripts/stack run --rm -T media-upload)
  WA_MEDIA_BASE="$(readlink -f "$WA_DATA")"                # the path the media-upload container sees
  : "${WHATSAPP_NUMBERS:?set WHATSAPP_NUMBERS in config/instance.env (the phone numbers, digits only)}"
  if instance_list MODULES | grep -qx media; then
    [ -f "$S3ENV" ] || { echo "FATAL: $S3ENV not found — ./install (it writes the media settings)" >&2; exit 1; }
    # shellcheck disable=SC1090
    set -a; . "$S3ENV"; set +a
  else
    MEDIA=off
    echo "media module is off: text only (media messages render as missing)"
    export WHATSAPP_INCLUDE_MEDIA=0
  fi
else
  IMPORTER=(docker-compose -f whatsapp-importer/docker-compose.yml run --rm -T)
  IMPORTER_SERVICE=wa
  RCLONE=("${RCLONE_BIN:-rclone}")
  WA_MEDIA_BASE="$WA_DATA"
  [ -f "$S3ENV" ] || { echo "FATAL: $S3ENV not found — refusing to run." >&2; exit 1; }
  [ -f "$WA_DATA/whatsapp.env" ] || { echo "FATAL: whatsapp.env missing." >&2; exit 1; }
  # shellcheck disable=SC1090
  set -a; . "$S3ENV"; . "$WA_DATA/whatsapp.env"; set +a
  : "${WHATSAPP_NUMBERS:?set WHATSAPP_NUMBERS in whatsapp.env}"
  command -v "${RCLONE[0]}" >/dev/null || { echo "FATAL: rclone not at ${RCLONE[0]}" >&2; exit 1; }
fi
export WHATSAPP_SKIP_DOWNLOAD="${WHATSAPP_SKIP_DOWNLOAD:-0}" WHATSAPP_INCLUDE_MEDIA="${WHATSAPP_INCLUDE_MEDIA:-1}"

S3_MEDIA="${MEDIA_REMOTE:-mediacrypt:}WhatsApp/media"   # encrypted at rest + private via the crypt remote
# F-028: media lives on the ENCRYPTED crypt remote, so the notes MUST link via the decrypting proxy
# (whatsapp-render enters proxy mode when MEDIA_PROXY_BASE + a readable HMAC secret are set, both from
# s3.env above). If that can't activate, whatsapp-render silently falls back to PUBLIC S3 URLs — a
# plaintext leak. Fail fast instead so the vault never gets public media links for encrypted media.
# The target must REALLY be an rclone crypt remote (not just named like one): plaintext must never
# reach the bucket.
if [ "$MEDIA" = on ]; then
"${RCLONE[@]}" listremotes --long | grep -qE "^${S3_MEDIA%%:*}:[[:space:]]+crypt[[:space:]]*$" \
  || { echo "FATAL: '${S3_MEDIA%%:*}:' is not an rclone crypt remote — refusing to upload media" >&2; exit 1; }
case "$S3_MEDIA" in
  *crypt:*)
    if [ -z "${MEDIA_PROXY_BASE:-}" ] || [ ! -r "${MEDIA_HMAC_SECRET_FILE:-/nonexistent}" ]; then
      echo "FATAL: media target '$S3_MEDIA' is encrypted but the media proxy is not configured" >&2
      echo "  (MEDIA_PROXY_BASE unset or HMAC secret unreadable) — refusing to emit public S3 links." >&2
      exit 1
    fi
    ;;
esac
fi
PRIMARY="${WHATSAPP_PRIMARY:-${WHATSAPP_NUMBERS%% *}}"     # its notes stay at WhatsApp/<chat>/, its media at WhatsApp/media/
FAILED=""                                                  # numbers whose download/parse failed
NEEDS_KEY=""                                               # crypt14 / no key: owner action needed
SIGNIN=""                                                  # its Google account needs a sign-in
UPLOADING=""                                               # its backup is still uploading from the phone
STALE=""                                                   # backup much newer than newest message
# This run's result for one number, read by scripts/healthcheck.py (whatsapp_number_problems):
# state ok | needs_key | signin | uploading | failed | stale, and the importer's one-word reason.
status() {
  local why; why="$(tr -dc 'a-z_' 2>/dev/null < "$WA_DATA/.reason.$1" || true)"
  printf '{"state": "%s", "why": "%s", "at": %s}\n' "$2" "$why" "$(date +%s)" > "$WA_DATA/.status.$1.json.tmp" \
    && mv -f "$WA_DATA/.status.$1.json.tmp" "$WA_DATA/.status.$1.json" || true
}
for N in $WHATSAPP_NUMBERS; do
  echo "================ $N ================"
  echo "[$N] container: download + decrypt + parse + apply increments"
  # this number's settings reach the container by name (docker reads their values from this environment)
  rc=0; "${IMPORTER[@]}" -e "WHATSAPP_BACKUP_EMAIL_$N" -e "WHATSAPP_APP_$N" "$IMPORTER_SERVICE" \
    bash /work/whatsapp-importer/import.sh "$N" || rc=$?
  if [ "$rc" = 4 ]; then
    echo "[$N] SKIPPED — needs its own 64-character backup key (see message above)" >&2
    NEEDS_KEY="$NEEDS_KEY $N"; status "$N" needs_key
    continue
  elif [ "$rc" = 5 ]; then
    echo "[$N] SKIPPED — its Google account needs a sign-in (see message above)" >&2
    SIGNIN="$SIGNIN $N"; status "$N" signin
    continue
  elif [ "$rc" = 6 ]; then
    echo "[$N] SKIPPED — its backup is still uploading from the phone; what was imported before stays" >&2
    UPLOADING="$UPLOADING $N"; status "$N" uploading
    continue
  elif [ "$rc" != 0 ]; then
    echo "[$N] import step FAILED (rc=$rc) — skipping this number, continuing with the rest" >&2
    FAILED="$FAILED $N"; status "$N" failed
    continue
  fi
  # Freshness: the backup on Drive must not be > WHATSAPP_STALE_HOURS (default 48; per number
  # WHATSAPP_STALE_HOURS_<N>, 0 = off for a quiet account) newer than the newest parsed message.
  HV="WHATSAPP_STALE_HOURS_$N"
  if [ "$WHATSAPP_SKIP_DOWNLOAD" = 1 ]; then
    echo "[$N] nothing was downloaded: no freshness check"
    status "$N" ok
  else
    if python3 scripts/whatsapp-freshness.py "$N" "$WA_DATA" --hours "${!HV:-${WHATSAPP_STALE_HOURS:-48}}"; then
      status "$N" ok
    else
      STALE="$STALE $N"; status "$N" stale
    fi
  fi

  MD="$(cat "$WA_DATA/.media-dir.$N" 2>/dev/null || true)"
  MD="${MD/#\/wa/$WA_MEDIA_BASE}"                        # /wa/... -> host path
  # the primary's media at WhatsApp/media/, another number's at WhatsApp/media/+<number>/ (two phones
  # both have an IMG-<date>-WA0000.jpg); scripts/whatsapp-render.py links them the same way
  DEST="$S3_MEDIA"; [ "$N" = "$PRIMARY" ] || DEST="$S3_MEDIA/+$N"
  if [ "$MEDIA" = off ]; then
    echo "[$N] media is off — nothing uploaded"
  elif [ -n "$MD" ] && [ -d "$MD" ]; then
    if [ "${WHATSAPP_KEEP_LOCAL:-0}" = "1" ]; then
      # daily/incremental: COPY new media to S3 (skips files already there) and KEEP the local
      # cache so tomorrow's wabdd download md5-skips unchanged media (only the DB + new media move).
      echo "[$N] media -> encrypted S3 ($DEST, incremental copy; local cache kept)"
      # --size-only: wabdd rewrites every decrypted file (fresh mtime) each run, and WhatsApp media
      # names are unique + immutable, so a same-size object is the same file — only new media uploads.
      "${RCLONE[@]}" copy "$MD" "$DEST" --size-only -v \
        --exclude '*.mcrypt1' --exclude '*-metadata' \
        --transfers 8 --tpslimit 16 --stats 60s --stats-one-line \
        || echo "  [$N] S3 copy had errors (will retry next run)"
    else
      # one-shot: MOVE to S3 (frees disk as it lands; raw media never enters the vault)
      echo "[$N] media -> encrypted S3 ($DEST); freeing local as it lands (no Dropbox per request)"
      "${RCLONE[@]}" move "$MD" "$DEST" --size-only -v \
        --exclude '*.mcrypt1' --exclude '*-metadata' \
        --transfers 8 --tpslimit 16 --delete-empty-src-dirs --stats 60s --stats-one-line \
        || echo "  [$N] S3 upload had errors (un-uploaded files kept for next run)"
    fi
  else
    echo "[$N] no media tree (text-only) — skipping S3"
  fi
done

echo "================ contacts ================"
# refresh the Google Contacts phone→name map (all linked accounts) so senders show real names
python3 scripts/google-contacts.py || echo "  contacts refresh failed — using existing map if any"
CONTACTS="$WA_DATA/google-contacts.json"

echo "================ render ================"
INPUTS=()
for N in $WHATSAPP_NUMBERS; do
  [ -f "$WA_DATA/result.$N.json" ] && INPUTS+=("$WA_DATA/result.$N.json")
done
[ ${#INPUTS[@]} -gt 0 ] || { echo "no result.json produced" >&2; exit 1; }
# No --media-base-url: media links come ONLY from proxy mode (checked above). Without it the renderer
# would fall back to public S3 URLs; with no base it marks media "(missing)" instead.
# --prune: remove chat folders this render didn't write (e.g. after number→name renames), only when every
# file in them starts like a note of this job. Not proof that every number was read, or that no note was edited.
python3 scripts/whatsapp-render.py "${INPUTS[@]}" --primary "$PRIMARY" --prune \
  $([ -f "$CONTACTS" ] && echo "--contacts $CONTACTS")

# Media must never land in the vault (the bridge would sync images to every device): only notes.
VAULT_WA="${VAULT_DIR:-${VAULT_HOST_DIR:?set VAULT_HOST_DIR in config/instance.env}}/WhatsApp"
NON_MD="$(find "$VAULT_WA" -type f ! -name '*.md' 2>/dev/null | head -5)"
if [ -n "$NON_MD" ]; then
  echo "⚠️ WhatsApp import: non-note files found in the vault (media must stay out):" >&2
  printf '  %s\n' "$NON_MD" >&2
  exit 1
fi

# Surface download/parse failures: render whatever we have (cached result.json), but EXIT NON-ZERO
# so systemd's OnFailure -> Telegram alert fires. (Previously a failed download still exited 0 ->
# "complete" was misleading and you weren't alerted — e.g. an expired wabdd token.)
[ -z "$NEEDS_KEY" ] || echo "ℹ️ WhatsApp import: not imported, owner must provide a 64-character backup key for:$NEEDS_KEY" >&2
[ -z "$UPLOADING" ] || echo "ℹ️ WhatsApp import: not imported, the backup is still uploading from the phone for:$UPLOADING" >&2
[ -z "$SIGNIN" ] || echo "ℹ️ WhatsApp import: not imported, the Google account needs a sign-in (./install module login whatsapp --number <n>) for:$SIGNIN" >&2
if [ -n "$FAILED" ] || [ -n "$STALE" ] || [ -n "$SIGNIN" ]; then
  [ -z "$FAILED" ] || echo "⚠️ WhatsApp import: download/parse FAILED for:$FAILED (vault re-rendered from cached data, NOT refreshed)" >&2
  [ -z "$STALE" ] || echo "⚠️ WhatsApp import: newest parsed message is too old vs the backup for:$STALE (rendered what we have)" >&2
  exit 1
fi
echo "✅ WhatsApp import complete ($WHATSAPP_NUMBERS)"
