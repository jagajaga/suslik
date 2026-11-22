# SPDX-License-Identifier: AGPL-3.0-only
# shellcheck shell=bash
# Instance settings for bash — the twin of config/instance_settings.py (same file, same rules).
#
#   . "$ROOT/config/instance_settings.sh"     # exports every KEY in instance.env not already set
#   mapfile -t labels < <(instance_list GMAIL_ACCOUNT_LABELS)
#
# Format and lookup order are documented in instance_settings.py: environment wins over the
# file; MYBOT_INSTANCE_ENV / MYBOT_CONFIG_DIR override the location. A malformed file makes
# the source fail (non-zero) so `set -e` scripts stop instead of running with half a config.

instance_settings_file() {
  local dir="${MYBOT_CONFIG_DIR:-$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)}"
  printf '%s\n' "${MYBOT_INSTANCE_ENV:-$dir/instance.env}"
}

instance_settings_load() {
  local file n=0 line key value
  file="$(instance_settings_file)"
  [ -f "$file" ] || return 0
  while IFS= read -r line || [ -n "$line" ]; do
    n=$((n + 1))
    line="${line#"${line%%[![:space:]]*}"}"
    line="${line%"${line##*[![:space:]]}"}"
    [[ -z $line || $line == \#* ]] && continue
    if [[ ! $line =~ ^([A-Z][A-Z0-9_]*)[[:space:]]*=(.*)$ ]]; then
      echo "instance_settings: $file:$n: expected KEY=value" >&2
      return 1
    fi
    key="${BASH_REMATCH[1]}"
    value="${BASH_REMATCH[2]}"
    value="${value#"${value%%[![:space:]]*}"}"
    if [[ ${#value} -ge 2 && $value == \"*\" ]]; then
      value="${value:1:${#value}-2}"
    fi
    if [[ $value == *[\"\$\\\`]* ]]; then
      echo "instance_settings: $file:$n: $key contains a forbidden character" >&2
      return 1
    fi
    [ -n "${!key+x}" ] || export "$key=$value"
  done < "$file"
}

# Print a comma-separated setting one item per line (items trimmed, empties dropped).
instance_list() {
  local item
  local -a items
  IFS=',' read -ra items <<< "${!1-}"
  for item in "${items[@]}"; do
    item="${item#"${item%%[![:space:]]*}"}"
    item="${item%"${item##*[![:space:]]}"}"
    [ -n "$item" ] && printf '%s\n' "$item"
  done
  return 0
}

instance_settings_load
