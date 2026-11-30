# SPDX-License-Identifier: AGPL-3.0-only
# shellcheck shell=bash
# Sourced by every shell script in this directory. Code lives in the repo; the pipeline's
# DATA lives in the data home named by TELEGRAM_BACKUP_DIR (config/ data/ logs/ vault/).
#
# After sourcing:
#   BIN          this directory (scripts + the tools built by ../tools/build.sh)
#   ROOT         the data home of this run's account (TELEGRAM_BACKUP_DIR, or accounts/<TELEGRAM_ACCOUNT> in it)
#   TDL          $BIN/tdl
#   S3_ENV_FILE  the media pipeline's settings file (MEDIA_S3_ENV, else $ROOT/config/s3.env)
# plus every key of config/instance.env, exported (environment wins over the file).

BIN="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
_tb_repo="$(cd "$BIN/../.." && pwd)"
# shellcheck source=/dev/null
. "${MYBOT_CONFIG_DIR:-$_tb_repo/config}/instance_settings.sh" || {
  echo "telegram-backup: cannot load instance settings (${MYBOT_CONFIG_DIR:-$_tb_repo/config})" >&2
  exit 1
}
unset _tb_repo

# tb_require KEY...  -- stop with a clear message when a required setting is empty.
tb_require() {
  local k missing=0
  for k in "$@"; do
    if [ -z "${!k:-}" ]; then
      echo "telegram-backup: required setting $k is not set (config/instance.env)" >&2
      missing=1
    fi
  done
  [ "$missing" = 0 ] || exit 1
}

# The Telegram application the helpers (getmedia, getcontacts) present: TG_API_ID and
# TG_API_HASH. An installation made by ./install passes them in the environment (its secrets);
# the older layout keeps them in the data home, config/telegram-app.env (mode 600). The
# environment wins. Only these two keys are read from that file.
tb_load_app() {
  local file="$1" line
  [ -f "$file" ] || return 0
  while IFS= read -r line || [ -n "$line" ]; do
    if [[ $line =~ ^(TG_API_ID|TG_API_HASH)=([0-9A-Za-z]*)$ ]] && [ -z "${!BASH_REMATCH[1]:-}" ]; then
      export "${BASH_REMATCH[1]}=${BASH_REMATCH[2]}"
    fi
  done < "$file"
}

# tb_select targets|report  < the chat list (`tdl chat ls -o json`)
# Which chats the backup takes. One rule for backup.sh (what it exports) and build-all.sh (whose
# members go into the name directory, config/users.json):
#   private chats  always;
#   groups         when config/group-sizes.json (bin/group-sizes.py) has a member count of at most
#                  TELEGRAM_MAX_GROUP_MEMBERS (default 25; owner, 2026-11-19: "no groups backup where
#                  there are more than 25 people"); a group whose count is unknown is left out;
#                  except the groups listed in `keep_groups` of config/chats.json, taken whatever
#                  their size (the owner's explicit "keep");
#   channels       only when picked (`picked` in config/chats.json: bin/pick-chats.sh, the bot's /chats).
# `targets` prints [{id, type, name}]; `report` prints the run's line naming the groups left out
# and the ones keep_groups keeps although they are over the limit or of unknown size.
tb_select() {
  local mode="$1" chats="$ROOT/config/chats.json" sizes_file="$ROOT/config/group-sizes.json"
  local picked='[]' keep='[]' sizes='{}'
  if [ -f "$chats" ]; then
    picked="$(jq -c '[.picked[]?.id]' "$chats")" || return 1
    keep="$(jq -c '[.keep_groups[]? | if type == "object" then .id else . end | tonumber]' "$chats")" || return 1
  fi
  if [ -s "$sizes_file" ] && jq -e 'type == "object"' "$sizes_file" >/dev/null 2>&1; then
    sizes="$(jq -c 'map_values(.members)' "$sizes_file")"
  fi
  jq -cr --arg mode "$mode" --argjson picked "$picked" --argjson keep "$keep" --argjson sizes "$sizes" \
         --argjson max "${TELEGRAM_MAX_GROUP_MEMBERS:-25}" '
    def count: $sizes[(.id | tostring)] // null;
    def kept: .id | IN($keep[]);
    def small: count as $n | $n != null and $n <= $max;
    def shown: "\(.visible_name) (\(count // "unknown"))";
    if $mode == "targets" then
      [.[] | select(.type == "private" or (.type == "group" and (small or kept))
                    or (.type != "group" and (.id | IN($picked[]))))
           | {id, type, name: .visible_name}]
    else
      [.[] | select(.type == "group" and (small | not))] as $big
      | ($big | map(select(kept | not))) as $out
      | ($big | map(select(kept))) as $kept
      | "\($out | length) group(s) left out (over \($max) members or count unknown): \($out | map(shown) | join(", "))"
        + "; \($kept | length) kept anyway (keep_groups in config/chats.json): \($kept | map(shown) | join(", "))"
    end'
}

tb_require TELEGRAM_BACKUP_DIR
# Which of the owner's accounts this run is (docs/modules/telegram.md, "Several accounts"): TELEGRAM_ACCOUNT empty
# or `main` is the default account, whose data home is TELEGRAM_BACKUP_DIR itself; another label's is
# TELEGRAM_BACKUP_DIR/accounts/<label>. TELEGRAM_BACKUP_DIR is then pointed at that home, so every script and
# helper of this run (the Python ones read it from the settings) works on that account only.
#   TB_ACCOUNT    the label, empty for the default account
#   TB_HOME       TELEGRAM_BACKUP_DIR as configured (the default account's home)
TB_ACCOUNT="${TELEGRAM_ACCOUNT:-}"
[ "$TB_ACCOUNT" = main ] && TB_ACCOUNT=""
if [ -n "$TB_ACCOUNT" ] && ! [[ $TB_ACCOUNT =~ ^[a-z0-9][a-z0-9-]{0,31}$ ]]; then
  echo "telegram-backup: account label '$TB_ACCOUNT' is not lowercase letters, digits and -, at most 32" >&2
  exit 1
fi
TB_HOME="${TB_HOME:-$TELEGRAM_BACKUP_DIR}"
if [ -n "$TB_ACCOUNT" ]; then ROOT="$TB_HOME/accounts/$TB_ACCOUNT"; else ROOT="$TB_HOME"; fi
export TB_ACCOUNT TB_HOME TELEGRAM_BACKUP_DIR="$ROOT"
[ -d "$ROOT" ] || { echo "telegram-backup: data home $ROOT (TELEGRAM_BACKUP_DIR${TB_ACCOUNT:+, account $TB_ACCOUNT}) does not exist" >&2; exit 1; }
tb_load_app "$ROOT/config/telegram-app.env"
[ -z "$TB_ACCOUNT" ] || tb_load_app "$TB_HOME/config/telegram-app.env"   # the one application of all accounts
# shellcheck disable=SC2034  # these two are read by the scripts that source this file
TDL="$BIN/tdl"
# shellcheck disable=SC2034
S3_ENV_FILE="${MEDIA_S3_ENV:-$ROOT/config/s3.env}"
