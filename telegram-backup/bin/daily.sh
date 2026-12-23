#!/usr/bin/env bash
# SPDX-License-Identifier: AGPL-3.0-only
# Daily end-to-end pipeline (cron 12:00 + bot /run):
#   1. incremental export of new messages + download ALL new media (no cap)
#   2. render notes + organize media by type (idempotent), staged OUTSIDE the vault
#   3. notes -> bridge vault (CouchDB -> LiveSync -> devices)
#   4. ALL media -> S3 (public), mirrored to Dropbox
# Media is NEVER stored in the vault or CouchDB, and (after a clean upload) not on
# local disk either. Devices sync only the lightweight notes, which link to S3 URLs.
# S3 mode is MANDATORY: media must never be staged in the vault at any step.
#
#   daily.sh              the whole pipeline
#   daily.sh --no-export  skip step 1 (no Telegram session needed): render and publish what is
#                         already in data/ — after a manual export, and for the install test
#   daily.sh --check      print what a run would do with the current settings and exit;
#                         with --online also ask Telegram whether the session is signed in
#
# Notes-only mode (no media is downloaded, media messages render as "(missing)"): when
# TELEGRAM_MEDIA=off, or on an installation made by ./install whose `media` module is off.
#
# TELEGRAM_ACCOUNT=<label> runs it for one of the owner's extra accounts (docs/modules/telegram.md,
# "Several accounts"): its data home is accounts/<label>/, its notes go to Telegram/_<label>/ in the vault
# and its media to Telegram/media/_<label>/ in the store. Without it: the default account, as always.
set -uo pipefail
. "$(dirname "${BASH_SOURCE[0]}")/_common.sh"
EXPORT=1 CHECK=0 ONLINE=0
for arg in "$@"; do
  case "$arg" in
    --no-export) EXPORT=0 ;;
    --check) CHECK=1 ;;
    --online) ONLINE=1 ;;
    *) echo "daily.sh: unknown argument $arg" >&2; exit 2 ;;
  esac
done
MEDIA_MODE=on
if [ "${TELEGRAM_MEDIA:-on}" = off ]; then
  MEDIA_MODE=off
elif [ "${STACK_LAYOUT:-legacy}" = hardened ] && ! instance_list MODULES | grep -qx media; then
  MEDIA_MODE=off
fi
if [ "$MEDIA_MODE" = on ]; then tb_require VAULT_HOST_DIR RCLONE_BIN MEDIA_REMOTE; else tb_require VAULT_HOST_DIR; fi
cd "$ROOT" || exit 1
BRIDGE_VAULT="$VAULT_HOST_DIR"
# Where this account's notes go in the vault: Telegram/ for the default account, Telegram/_<label>/ for an
# extra one (no chat folder starts with `_`: backup.sh's slug drops it, so the two never meet).
NOTES_DEST="$BRIDGE_VAULT/Telegram${TB_ACCOUNT:+/_$TB_ACCOUNT}"
# Encrypted media remote (primary) and the optional secondary mirror (empty = no mirror).
MEDIA_DEST="${MEDIA_REMOTE:-}Telegram/media${TB_ACCOUNT:+/_$TB_ACCOUNT}"
DROPBOX="${TELEGRAM_MEDIA_MIRROR_REMOTE:-}"
[ -n "$DROPBOX" ] && [ -n "$TB_ACCOUNT" ] && DROPBOX="${DROPBOX%/}/_$TB_ACCOUNT"
RCLONE="${RCLONE_BIN:-rclone}"
# S3 publishing config (MEDIA_S3_ENV, default config/s3.env: S3_REMOTE, S3_PREFIX, S3_PUBLIC_BASE).
[ -f "$S3_ENV_FILE" ] && { set -a; . "$S3_ENV_FILE"; set +a; }
# What the owner does when Telegram has signed the server out (the app's button, or the installer's command).
SIGN_IN_AGAIN="sign in again: the app, Settings > Connections > Telegram account, or ./install module login telegram${TB_ACCOUNT:+ $TB_ACCOUNT}"
if [ "$CHECK" = 1 ]; then
  echo "account:      ${TB_ACCOUNT:-main}"
  echo "data home:    $ROOT"
  # The session file exists from the first attempt on, signed in or not; only Telegram knows.
  echo "session file: $([ -e config/session ] && echo present || echo "absent (never signed in)")"
  if [ "$ONLINE" = 1 ]; then
    # never beside a run: Telegram drops a session used from two places at once
    if ! tb_session_lock "${TELEGRAM_SESSION_LOCK_WAIT:-60}"; then
      echo "signed in:    not asked (a run is using the session; ask again later)"
    else
      tb_session_state
      case "$TB_SESSION" in
        in) echo "signed in:    yes" ;;
        never) echo "signed in:    no (never signed in; the export step will fail; sign in first)" ;;
        out) echo "signed in:    no, Telegram signed this server out ($TB_SESSION_WHY); $SIGN_IN_AGAIN" ;;
        *) echo "signed in:    unknown (Telegram did not answer; the export step may fail)" ;;
      esac
    fi
  elif [ -f "$TB_SIGNED_OUT" ]; then
    echo "signed in:    no, Telegram signed this server out ($(jq -r '.reason // "?"' "$TB_SIGNED_OUT" 2>/dev/null)); $SIGN_IN_AGAIN"
  fi
  echo "notes go to:  $NOTES_DEST"
  if [ "$MEDIA_MODE" = off ]; then
    echo "media:        off (notes only; media messages render as missing)"
  elif [ -z "${S3_REMOTE:-}" ]; then
    echo "media:        NOT CONFIGURED: $S3_ENV_FILE does not set S3_REMOTE; a run would refuse to start"; exit 1
  else
    echo "media:        $MEDIA_DEST, links $([ -n "${MEDIA_PROXY_BASE:-}" ] && [ -r "${MEDIA_HMAC_SECRET_FILE:-/nonexistent}" ] && echo "through the decrypting proxy" || echo "NOT through the proxy")"
    echo "mirror:       ${DROPBOX:-none}"
  fi
  exit 0
fi
mkdir -p logs
LOG="logs/daily-$(date +%F).log"
exec >> "$LOG" 2>&1

# single-run lock for the whole pipeline
LOCK="$ROOT/config/.daily.lock"
if ! mkdir "$LOCK" 2>/dev/null; then echo "$(date) another daily run in progress, skipping"; exit 0; fi
trap 'rmdir "$LOCK" 2>/dev/null' EXIT

echo "================ DAILY RUN $(date -u +%FT%TZ) ================"
[ -z "$TB_ACCOUNT" ] || echo "account: $TB_ACCOUNT"
# What this run saved, for the apps' "Back up now" line (scripts/action_outcome.py): the chats whose saved messages
# changed since it began, as its last line `RESULT <n> chat`.
RUN_MARK=$(mktemp "${TMPDIR:-/tmp}/tg-run.XXXXXX")
run_result() {
  local n=0
  [ -d "$ROOT/data/messages" ] && n=$(find "$ROOT/data/messages" -type f -newer "$RUN_MARK" -printf '%h\n' 2>/dev/null | sort -u | wc -l)
  rm -f "$RUN_MARK"
  echo "RESULT $n chat"
}

# The owner can pause the backup in the apps (Memory ▸ Telegram ▸ Backup; scripts/sources.py in the checkout this
# runs from). Without that script (the backup's own image) nothing is paused.
if [ "$EXPORT" = 1 ] && [ -f "$BIN/../../scripts/sources.py" ] && command -v python3 >/dev/null; then
  why=$(cd "$BIN/../.." && python3 scripts/sources.py allowed backup telegram 2>/dev/null)
  if [ $? = 1 ]; then rm -f "$RUN_MARK"; echo "skipped: $why"; echo "================ DAILY RUN DONE $(date -u +%FT%TZ) ================"; exit 0; fi
fi

# Media goes to S3 (public) + Dropbox, never the vault/CouchDB. Fail fast otherwise so
# a misconfigured run can't fall back to staging media inside the vault.
if [ "$MEDIA_MODE" = on ] && [ -z "${S3_REMOTE:-}" ]; then
  echo "FATAL: S3_REMOTE unset (config/s3.env missing?). Refusing to run so media never lands in the vault."
  exit 1
fi
# Stage media OUTSIDE the vault so the vault stays notes-only.
MEDIA_STAGE="data/media-stage"; export MEDIA_STAGE; mkdir -p "$MEDIA_STAGE"

EXPORT_RC=0
# The session's own lock around the Telegram steps (fd 9; group-sizes, backup.sh, build-all, getcontacts and
# export-groups inherit it): a sign-in or an online check never uses the session beside this run (_common.sh).
if ! tb_session_lock "${TELEGRAM_SESSION_LOCK_WAIT:-600}"; then
  echo "  the Telegram session was busy (a sign-in or a check) for 10 minutes: Telegram is not asked this run"
  export TB_NO_TELEGRAM=1
  if [ "$EXPORT" = 1 ]; then EXPORT=0 EXPORT_RC=1; fi
fi
if [ "$EXPORT" = 1 ]; then
  # Signed out (2026-12-01: AUTH_KEY_UNREGISTERED on every call, two days of runs that looked fine): said once,
  # as FATAL (the health check alerts), recorded for the app (Sign in), and no Telegram step runs.
  tb_session_state
  if [ "$TB_SESSION" = out ]; then
    echo "FATAL: Telegram signed this server out of the account ($TB_SESSION_WHY). Nothing is taken from Telegram until you $SIGN_IN_AGAIN"
    EXPORT=0 EXPORT_RC=1
  fi
fi
if [ "$EXPORT" = 1 ]; then
  echo "[0/6] group member counts (backup.sh leaves out groups over ${TELEGRAM_MAX_GROUP_MEMBERS:-25}) ..."
  python3 "$BIN/group-sizes.py" || echo "  group-sizes had errors (keeping the previous counts)"
  echo "[1/6] incremental export + download all media ..."
  if [ "$MEDIA_MODE" = on ]; then bash "$BIN/backup.sh"; else bash "$BIN/backup.sh" --no-media; fi
  EXPORT_RC=$?
  [ "$EXPORT_RC" = 0 ] || echo "  backup.sh reported errors (continuing)"
elif [ "$EXPORT_RC" = 0 ]; then
  echo "[1/6] export skipped (--no-export)"
fi

# What the last copy put in the notes is what staging held before this render: a note still equal to it
# is this job's (owned_notes.py adopts it into its ledger); anything else there is the user's and stays.
mkdir -p data
python3 "$BIN/owned_notes.py" hashes vault/Telegram --exclude-dir media > data/.staging-before.json \
  || echo "{}" > data/.staging-before.json

echo "[2/6] render notes + organize media (staged outside the vault) ..."
bash "$BIN/build-all.sh" --move || echo "  build-all reported errors (continuing)"
tb_session_unlock

echo "[3/6] sync notes -> bridge vault (only notes this job wrote and nobody edited are replaced) ..."
# Never deletes, never puts a folder where a file is, never replaces a note the user edited or made. Each
# account has its own data home, so its own ledger, and its own notes folder (Telegram/ or Telegram/_<label>/).
python3 "$BIN/owned_notes.py" copy vault/Telegram "$NOTES_DEST" --ledger data/owned-notes.json \
  --before data/.staging-before.json --exclude-dir media || echo "  notes copy had errors (continuing)"

if [ "$MEDIA_MODE" = off ]; then
  echo "[4-6/6] media is off: notes only"
  run_result
  echo "================ DAILY RUN DONE $(date -u +%FT%TZ) ================"
  exit "$EXPORT_RC"
fi

# S3 mode: notes link to public S3 URLs; media lives in S3 (+ Dropbox backup),
# NOT in CouchDB and NOT on local disk. Devices sync only the lightweight notes.
S3_OK=1
echo "[4/6] upload ALL media -> ENCRYPTED S3 (mediacrypt, private), deleting each local file as it lands ..."
# `move` (not copy): rclone removes each staged file the instant it's confirmed in S3,
# so local disk frees up DURING the upload instead of holding the full staging copy to
# the end of the run. Files that fail to upload stay on disk and retry next run.
"$RCLONE" move "$MEDIA_STAGE" "$MEDIA_DEST" \
  --transfers 8 --tpslimit 16 --delete-empty-src-dirs --stats 0 \
  || { S3_OK=0; echo "  S3 upload had errors (un-uploaded files kept locally for next run)"; }

echo "[5/6] refresh S3 manifest + media-stats + free local media copy ..."
MTMP="config/.manifest.$$.tmp"
if "$RCLONE" lsf -R --files-only "$MEDIA_DEST" \
      > "$MTMP" 2>/dev/null && [ -s "$MTMP" ]; then
  mv "$MTMP" config/media-manifest.txt
  if [ "$S3_OK" = 1 ]; then
    # step [4/6]'s `move` already drained the stage as it uploaded; this just sweeps any
    # leftover empty dirs + the raw download dir so nothing lingers locally.
    rm -rf "${MEDIA_STAGE:?}"/* 2>/dev/null || true
    find data/media -mindepth 1 -delete 2>/dev/null || true
    echo "  local media cleared ($(wc -l < config/media-manifest.txt) files live in S3 + Dropbox)"
  else
    echo "  S3 upload incomplete -> kept un-uploaded media locally this run"
  fi
else
  rm -f "$MTMP"
  echo "  manifest refresh failed -> keeping local media this run"
fi
# media-stats for the bot, straight from S3 — refreshed HERE (before the slow Dropbox
# mirror) so /status shows the real size promptly even if Dropbox is throttled.
"$RCLONE" size "$MEDIA_DEST" --json 2>/dev/null | python3 -c '
import sys,json,time
try:
    d=json.load(sys.stdin)
    json.dump({"size":d.get("bytes",0),"files":d.get("count",0),"ts":time.time(),"where":"s3"},
              open("config/media-stats.json","w"))
except Exception: pass
' || true

# Add NEW Telegram contacts to Google Contacts (ADD-ONLY: create new + append a changed
# number to the existing same-name contact; never deletes/renames). No-op unless
# config/google.env exists. Best-effort. Runs BEFORE the Dropbox mirror so the bot's
# /status contacts line updates promptly.
# Telegram again (contacts, groups): under the session lock; not at all once Telegram has signed the server out.
TG_AGAIN=0
if [ ! -f "$TB_SIGNED_OUT" ] && [ -z "${TB_NO_TELEGRAM:-}" ]; then
  if tb_session_lock "${TELEGRAM_SESSION_LOCK_WAIT:-600}"; then TG_AGAIN=1; else echo "  the Telegram session was busy for 10 minutes: no contacts or groups this run"; fi
fi
if [ -f config/google.env ] && [ "$TG_AGAIN" = 1 ]; then
  echo "[contacts] Telegram contacts -> Google Contacts (add-only) ..."
  CJSON="config/.contacts.$$.json"
  if "$BIN/getcontacts" -storage config/session > "$CJSON" 2>>"$LOG" && [ -s "$CJSON" ]; then
    python3 "$BIN/sync-google-contacts.py" "$CJSON" 2>&1 || echo "  contacts sync had errors (backup unaffected)"
  else
    echo "  getcontacts failed; skipping contacts sync"
  fi
  rm -f "$CJSON"
fi

# Telegram groups and their members for meeting-sync's speaker matching (under the session lock, as above).
# The default account's only: the file is one list, and an extra account's run would replace it.
if [ -z "$TB_ACCOUNT" ] && [ "$TG_AGAIN" = 1 ]; then
  echo "[groups] Telegram groups -> data/telegram-groups.json ..."
  python3 "$BIN/export-groups.py" || echo "  export-groups had errors (backup unaffected)"
fi
tb_session_unlock

echo "[6/6] mirror media S3 -> Dropbox (secondary backup, runs LAST, best-effort) ..."
# S3 is primary; Dropbox is a backup. Doing it last means a slow/throttled Dropbox mirror
# (e.g. after a big restore backlog) never holds up notes, media-stats, or the contacts
# sync above. Low concurrency: Dropbox rejects bursty writes (too_many_write_operations);
# whatever doesn't finish here is healed by the next run's incremental mirror.
# --size-only: a stored media file never changes, and comparing dates asks S3 about every file one by one (80,000
# files at 8 requests a second = 3 h a day, always cut off by the cap below). Names and sizes come with the listing.
# Capped (TELEGRAM_MIRROR_MAX_DURATION, default 3h) for a big backlog: an uncapped mirror ran up to 7 h, past the
# scheduler's 6 h for the job (config/jobs.toml).
if [ -n "$DROPBOX" ]; then
  "$RCLONE" copy "$MEDIA_DEST" "$DROPBOX" \
    --size-only --transfers 4 --tpslimit 8 --stats 0 \
    --max-duration "${TELEGRAM_MIRROR_MAX_DURATION:-3h}" --cutoff-mode soft \
    || echo "  Dropbox copy had errors or ran out of time (S3 has it; next run heals)"
else
  echo "  TELEGRAM_MEDIA_MIRROR_REMOTE unset -> no secondary mirror"
fi

run_result
echo "================ DAILY RUN DONE $(date -u +%FT%TZ) ================"
# The notes and the media of earlier exports were handled either way; a failed export (not signed
# in, network) still fails the run, so the scheduler and the health monitor report it.
exit "$EXPORT_RC"
