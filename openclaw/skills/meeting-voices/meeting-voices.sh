#!/bin/sh
# SPDX-License-Identifier: AGPL-3.0-only
# Meeting Sync voice naming. Usage:
#   meeting-voices.sh name <voice-id|#N|N> <name...>
#   meeting-voices.sh skip <voice-id|#N|N>
#   meeting-voices.sh merge <voice-id> <into-voice-id>
#   meeting-voices.sh list | unknown
set -eu
CFG="${MYBOT_CONFIG_DIR:-$(dirname "$0")/../../../config}"   # in the gateway: /opt/mybot/config
BASE=${MEETING_SYNC_URL:-$(python3 "$CFG/instance_settings.py" get MEETING_SYNC_URL)}
TOKEN_FILE=${MEETING_SYNC_TOKEN_FILE:-/home/node/.config/openclaw/meeting-sync-token}
[ -r "$TOKEN_FILE" ] || { echo "⚠️ Meeting Sync token missing ($TOKEN_FILE)"; exit 1; }
TOKEN=$(cat "$TOKEN_FILE")

vid() {
  case "$1" in
    voice-*) echo "$1" ;;
    *) n=$(printf '%s' "$1" | tr -dc 0-9); [ -n "$n" ] || { echo "⚠️ not a voice id: $1" >&2; exit 1; }
       printf 'voice-%04d\n' "$n" ;;
  esac
}

call() {  # method path [json-body]
  if [ $# -ge 3 ]; then
    curl -sS -m 120 -X "$1" -H "Authorization: Bearer $TOKEN" -H 'Content-Type: application/json' \
      -d "$3" -w '\n%{http_code}' "$BASE$2"
  else
    curl -sS -m 60 -X "$1" -H "Authorization: Bearer $TOKEN" -w '\n%{http_code}' "$BASE$2"
  fi
}

report() {  # kind  (reads "body\nstatus" on stdin)
  python3 "$(dirname "$0")/report.py" "$1"
}

cmd=${1:-}; shift || true
case "$cmd" in
  name)
    [ $# -ge 2 ] || { echo "⚠️ usage: name <voice-id> <name>"; exit 1; }
    id=$(vid "$1"); shift
    body=$(python3 -c 'import json,sys; print(json.dumps({"name": " ".join(sys.argv[1:])}))' "$@")
    call POST "/v1/voices/$id/name" "$body" | report name ;;
  skip) id=$(vid "${1:?voice id}"); call POST "/v1/voices/$id/skip" '{}' | report skip ;;
  merge)
    [ $# -ge 2 ] || { echo "⚠️ usage: merge <voice-id> <into-voice-id>"; exit 1; }
    id=$(vid "$1"); into=$(vid "$2")
    call POST "/v1/voices/$id/merge" "{\"into\": \"$into\"}" | report merge ;;
  not)
    [ $# -ge 2 ] || { echo "⚠️ usage: not <voice-id> <name|me|voice-id>"; exit 1; }
    id=$(vid "$1"); shift
    body=$(python3 -c 'import json,sys; print(json.dumps({"person": " ".join(sys.argv[1:])}))' "$@")
    call POST "/v1/voices/$id/not" "$body" | report not ;;
  list) call GET /v1/voices | report list ;;
  unknown) call GET /v1/voices/unknown | report unknown ;;
  *) echo "⚠️ usage: meeting-voices.sh name|not|skip|merge|list|unknown ..."; exit 1 ;;
esac
