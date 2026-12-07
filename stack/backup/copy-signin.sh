#!/bin/sh
# SPDX-License-Identifier: AGPL-3.0-only
# A copy's sign-in (scripts/backup_copies.py, docs/modules/backup.md "Copies of your backup"), run in the `backup`
# container by the connector service: rclone's own OAuth, finished by the owner's device.
#
#   copy-signin.sh MAILBOX BACKEND [rclone authorize flags...]
#
# It starts `rclone authorize BACKEND` (rclone's own client: Suslik holds no OAuth client of its own), asks rclone's
# local listener where to send the owner (a 307 to the provider) and writes that address to MAILBOX/url. The owner
# allows it in his browser; the provider sends the browser to rclone's redirect address (localhost:53682), which the
# app catches and the connector writes, checked, to MAILBOX/redirect. This script hands it to rclone's listener,
# rclone exchanges the code and prints the token, and the token goes to MAILBOX/token (mode 600). Nothing here is
# printed: the token, the code and rclone's own output stay in files only the installation's user can read, and the
# container (its /tmp is a tmpfs) is removed when this ends. MAILBOX/cancel stops it; it gives up after 15 minutes.
set -u
box=$1
backend=$2
shift 2
umask 077
out=/tmp/authorize.out
wait_s=${COPY_SIGNIN_WAIT_S:-900}
fail() { printf '%s\n' "$1" >"$box/failed.tmp" && mv "$box/failed.tmp" "$box/failed"; exit 1; }

rclone authorize "$backend" "$@" --auth-no-open-browser >"$out" 2>&1 &
pid=$!
i=0
local_url=
while [ "$i" -lt 30 ]; do
    local_url=$(grep -o 'http://127\.0\.0\.1:53682/auth?state=[A-Za-z0-9_-]*' "$out" 2>/dev/null | head -n 1)
    [ -n "$local_url" ] && break
    kill -0 "$pid" 2>/dev/null || fail start
    sleep 1
    i=$((i + 1))
done
[ -n "$local_url" ] || { kill "$pid" 2>/dev/null; fail start; }
state=${local_url##*state=}

# rclone's /auth answers with a 307 to the provider's consent page
printf 'GET /auth?state=%s HTTP/1.0\r\nHost: 127.0.0.1:53682\r\n\r\n' "$state" | nc 127.0.0.1 53682 \
    | tr -d '\r' | sed -n 's/^[Ll]ocation: //p' | head -n 1 >"$box/url.tmp"
[ -s "$box/url.tmp" ] || { kill "$pid" 2>/dev/null; fail start; }
mv "$box/url.tmp" "$box/url"

i=0
while [ ! -s "$box/redirect" ]; do
    [ -e "$box/cancel" ] && { kill "$pid" 2>/dev/null; exit 0; }
    kill -0 "$pid" 2>/dev/null || fail stopped
    [ "$i" -ge "$wait_s" ] && { kill "$pid" 2>/dev/null; fail expired; }
    sleep 1
    i=$((i + 1))
done

# the connector checked it: only state, code (and Google's scope), with characters of a query string
query=$(cat "$box/redirect")
case $query in *[!A-Za-z0-9._~%/+=\&-]*) kill "$pid" 2>/dev/null; fail refused ;; esac
printf 'GET /?%s HTTP/1.0\r\nHost: localhost:53682\r\n\r\n' "$query" | nc 127.0.0.1 53682 >/dev/null 2>&1
wait "$pid" || fail refused

# rclone prints the token between its own two markers
sed -n '/--->$/,/^<---End paste/p' "$out" | sed '1d;$d' | tr -d '\r' >"$box/token.tmp"
[ -s "$box/token.tmp" ] || fail refused
mv "$box/token.tmp" "$box/token"
