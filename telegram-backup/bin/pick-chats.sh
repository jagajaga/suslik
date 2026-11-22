#!/usr/bin/env bash
# SPDX-License-Identifier: AGPL-3.0-only
# Pick which groups/channels to back up, via an editor checklist that REMEMBERS
# your previous selection. Private DMs are always included automatically.
#
# Re-run any time: chats you picked before come pre-checked with [x]; just
# toggle the ones you want to add/remove, then save and close the editor.
set -euo pipefail

. "$(dirname "${BASH_SOURCE[0]}")/_common.sh"
STORAGE="type=bolt,path=$ROOT/config/session"
CHATS_FILE="$ROOT/config/chats.json"

command -v jq >/dev/null || { echo "jq required (brew install jq)" >&2; exit 1; }

# Pick an editor: $VISUAL, then $EDITOR, then nano, then vi.
ED="${VISUAL:-${EDITOR:-}}"
if [[ -z "$ED" ]]; then
  if command -v nano >/dev/null; then ED="nano"; else ED="vi"; fi
fi

echo "Fetching chat list..." >&2
ALL_JSON="$("$TDL" chat ls -o json --storage "$STORAGE")"

# IDs already selected (so we can pre-check them).
PREV_IDS_JSON='[]'
[[ -f "$CHATS_FILE" ]] && PREV_IDS_JSON="$(jq '[.picked[]?.id]' "$CHATS_FILE" 2>/dev/null || echo '[]')"

# Build the checklist. One line per group/channel, [x] if previously picked.
# The id immediately follows the checkbox so parsing is robust regardless of
# the (possibly Unicode) chat name.
CHECKLIST="$(mktemp -t tg-pick.XXXXXX)"
trap 'rm -f "$CHECKLIST"' EXIT

{
  echo "# Telegram backup — choose groups/channels to include."
  echo "# Put 'x' in the brackets to INCLUDE a chat:  [x]   leave [ ] to skip."
  echo "# Private DMs are ALWAYS backed up automatically (not listed here)."
  echo "# Save and close this file when done. Lines starting with # are ignored."
  echo "#"
  jq -r --argjson prev "$PREV_IDS_JSON" '
    .[]
    | select(.type == "group" or .type == "channel")
    | . as $c
    | (if ($prev | index($c.id)) then "x" else " " end) as $mark
    | "[\($mark)] \($c.id)\t\($c.type)\t\($c.visible_name // "-")\(if (.username // "-") == "-" then "" else "  (@" + .username + ")" end)"
  ' <<<"$ALL_JSON" | sort -t$'\t' -k2,2 -k3,3f \
    | awk -F'\t' '{ printf "%-50s %-8s %s\n", $1, $2, $3 }'
} > "$CHECKLIST"

NUM_CHATS=$(grep -cE '^\[' "$CHECKLIST" || true)
if [[ "$NUM_CHATS" -eq 0 ]]; then
  echo "No groups or channels found." >&2
  exit 0
fi

echo "Opening checklist in '$ED' ($NUM_CHATS chats; previously-picked are pre-checked)..." >&2
"$ED" "$CHECKLIST"

# Parse checked ids: lines starting with [x] (case-insensitive), id is first
# number after the checkbox.
CHECKED_IDS=()
while IFS= read -r line; do
  if [[ "$line" =~ ^\[[xX]\][[:space:]]+([0-9]+) ]]; then
    CHECKED_IDS+=("${BASH_REMATCH[1]}")
  fi
done < "$CHECKLIST"

CHECKED_JSON="$(printf '%s\n' "${CHECKED_IDS[@]:-}" \
  | jq -R 'select(length>0) | tonumber' | jq -s '.')"

# Rebuild picked[] from the live chat list so type/name/username stay accurate.
PICKED_JSON="$(jq -c --argjson ids "$CHECKED_JSON" '
  [ .[] | select(.id as $i | $ids | index($i))
        | {id, type, name: .visible_name, username: (if (.username // "-") == "-" then "" else .username end)} ]
' <<<"$ALL_JSON")"

mkdir -p "$ROOT/config"
# Keep every other key of the file (keep_groups: the groups backed up whatever their size).
{ [[ -s "$CHATS_FILE" ]] && cat "$CHATS_FILE" || echo '{}'; } \
  | jq --argjson picked "$PICKED_JSON" '. + {private_dms_auto: true, picked: $picked}' > "$CHATS_FILE.tmp"
mv "$CHATS_FILE.tmp" "$CHATS_FILE"

# Report what changed.
ADDED="$(jq -r --argjson prev "$PREV_IDS_JSON" '[.picked[].id] - $prev | length' "$CHATS_FILE")"
REMOVED="$(jq -r --argjson prev "$PREV_IDS_JSON" '$prev - [.picked[].id] | length' "$CHATS_FILE")"
TOTAL="$(jq '.picked | length' "$CHATS_FILE")"

echo
echo "Saved: $TOTAL groups/channels selected (+$ADDED added, -$REMOVED removed)."
echo "Plus all private DMs (always included). Config: $CHATS_FILE"
