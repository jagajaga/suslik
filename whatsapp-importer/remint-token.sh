#!/usr/bin/env bash
# SPDX-License-Identifier: AGPL-3.0-only
# Re-mint the wabdd Google MASTER token after Google revokes it (importer logs show
# "AuthException: Login failed" / BadAuthentication on every download attempt).
# ONE interactive step: paste the oauth_token cookie from a browser logged into the
# backup account. Everything else (exchange, save, verify, list backups) is automatic.
set -euo pipefail
cd "$(dirname "${BASH_SOURCE[0]}")"

ENV_FILE=data/whatsapp.env
[ -f "$ENV_FILE" ] || { echo "missing $ENV_FILE"; exit 1; }
# remint-token.sh [<number>]: the Google account of that number (WHATSAPP_BACKUP_EMAIL_<number>), else the default
N="${1:-}"
case "$N" in ""|[0-9]*) ;; *) echo "usage: remint-token.sh [<number>]"; exit 1 ;; esac
EMAIL=""
[ -z "$N" ] || EMAIL="$(grep -E "^WHATSAPP_BACKUP_EMAIL_${N}=" "$ENV_FILE" | head -1 | cut -d= -f2-)"
[ -n "$EMAIL" ] || EMAIL="$(grep -E '^WHATSAPP_BACKUP_EMAIL=' "$ENV_FILE" | head -1 | cut -d= -f2-)"
[ -n "$EMAIL" ] || { echo "WHATSAPP_BACKUP_EMAIL not set in $ENV_FILE"; exit 1; }

cat <<MSG
Re-minting the Google master token for: $EMAIL

  1. In a browser where you are logged into $EMAIL, open:
       https://accounts.google.com/EmbeddedSetup
  2. Sign in if asked, continue until you see a terms/"I agree" page (no need to
     go further). Open DevTools -> Application -> Cookies -> accounts.google.com
     and copy the VALUE of the "oauth_token" cookie (it is single-use and expires
     in minutes, so paste it right away).

MSG
read -rsp 'Paste oauth_token cookie (input hidden): ' COOKIE; echo
[ -n "$COOKIE" ] || { echo "empty cookie — aborting"; exit 1; }

# cookie travels via stdin only: never in argv (ps-safe), never in the environment
printf '%s' "$COOKIE" | docker-compose run --rm -T wa \
  python /work/whatsapp-importer/remint_token.py "$EMAIL"
unset COOKIE

echo "── verifying end-to-end: listing WhatsApp backups on Drive with the new token"
docker-compose run --rm -T -e LIST_ONLY=1 wa \
  python /work/whatsapp-importer/wabdd_download.py \
    --master-token "/wa/tokens/${EMAIL}_master.txt" \
    --output /wa/backups/.verify --include-uploading

echo "✅ token re-minted and verified."
echo "   Run the import now with:  cd .. && scripts/whatsapp-daily.sh"
echo "   (or wait for the 13:00 timer — check the fresh daily-<date>.log afterwards)"
