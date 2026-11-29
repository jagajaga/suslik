#!/usr/bin/env bash
# SPDX-License-Identifier: AGPL-3.0-only
# Keep linkedin-mcp signed in to the owner's LinkedIn without asking him.
#
# When the LinkedIn session expires, it is renewed here rather than by a manual re-login. linkedin-relogin.timer runs
# this every 10 minutes:
#   1. a check is due when linkedin-mcp logged an auth failure since the last run, or the last check is 6 hours old;
#   2. the check asks linkedin-mcp for the owner's own profile (read-only; scripts/linkedin_probe.py);
#   3. on an auth failure it stops linkedin-mcp and runs the tool's own --login with the owner's credentials typed in
#      (scripts/linkedin_autologin.py). The credentials live in ~/.config/suslik/linkedin-cred.json (0600, never mounted
#      into the bot) and are never printed. The tool keeps the old session if the login fails;
#   4. linkedin-mcp is started again and checked; the owner hears about it on Telegram either way.
# A verification code or captcha cannot be passed automatically: the owner is told to run `setup.sh login`, and no
# further automatic attempt is made for 12 hours, so LinkedIn does not see a loop of failed logins.
# Installed as a user unit: openclaw/linkedin-mcp/linkedin-relogin.{service,timer} in ~/.config/systemd/user
# (those files are kept in the maintainers' private repository and copied into the checkout on the first host).
set -u
cd "$(dirname "$(readlink -f "${BASH_SOURCE[0]}")")/.." || exit 1
. config/instance_settings.sh || exit 1
LOG=linkedin-relogin.log
STATE=.linkedin-relogin.state  # "<last check epoch> <last failed login epoch>"
CRED="$HOME/.config/suslik/linkedin-cred.json"
MCPDIR="${OPENCLAW_CONFIG_DIR:-${OPENCLAW_DIR:-$PWD/openclaw}}/linkedin-mcp"   # the assistant's home
IMG=suslik/linkedin-mcp:patched
C=linkedin-mcp
log() { echo "[$(date -u '+%F %T')Z] $*" >> "$LOG"; }
notify() { scripts/notify-telegram.sh "$1" >/dev/null 2>&1 || log "telegram notify failed"; }

exec 9>./.linkedin-relogin.lock
flock -n 9 || exit 0

now=$(date +%s)
[ -f "$STATE" ] && read -r last_check last_fail < "$STATE"
last_check=${last_check:-0}; last_fail=${last_fail:-0}
save() { echo "$last_check $last_fail" > "$STATE"; }

# Someone signing in by hand (setup.sh login) has the tool stopped: leave it alone.
[ "$(docker inspect -f '{{.State.Running}}' "$C" 2>/dev/null)" = true ] || { log "linkedin-mcp not running; skip"; exit 0; }

errors=$(docker logs --since 11m "$C" 2>&1 | grep -cE "Session expired|Authentication failed|Authentication not found")
# --now: check at once; --force-login: sign in again without checking (to test this script).
if [ "${errors:-0}" -eq 0 ] && [ $((now - last_check)) -lt 21600 ] && [ -z "${1:-}" ]; then exit 0; fi

# the probe joins linkedin-mcp's own network: suslik_default on the older layout, whatever setup.sh chose otherwise
NET=$(docker inspect -f '{{range $k, $v := .NetworkSettings.Networks}}{{$k}} {{end}}' "$C" 2>/dev/null | awk '{print $1}')
probe() {
  docker run --rm --network "${NET:-suslik_default}" -v "$PWD/scripts/linkedin_probe.py:/p.py:ro" -v "$MCPDIR/token:/t:ro" \
    python:3.12-alpine python /p.py 2>&1 | tail -1
}
if [ "${1:-}" = --force-login ]; then r=auth; else r=$(probe); last_check=$now; save; fi
log "check: $r (auth errors in log: ${errors:-0})"
[ "$r" = auth ] || exit 0

if [ $((now - last_fail)) -lt 43200 ]; then log "a login failed less than 12h ago; waiting for the owner"; exit 0; fi
[ -r "$CRED" ] || { log "no credentials at $CRED"; notify "LinkedIn signed Suslik out and there are no saved credentials to sign in again. Run setup.sh login."; exit 0; }

log "signing in again"
docker stop "$C" >/dev/null
# Chromium's lock names the stopped container's hostname, which the login container cannot check; it is stale now.
rm -f "$MCPDIR"/session/profile/Singleton{Lock,Cookie,Socket}
docker rm -f li-autologin >/dev/null 2>&1
docker run --rm --name li-autologin -v "$MCPDIR/session:/home/pwuser/.linkedin-mcp" -v "$CRED:/run/li-cred:ro" \
  -v "$PWD/scripts/linkedin_autologin.py:/autologin.py:ro" --entrypoint tini "$IMG" -e 143 -- \
  linkedin-mcp-entrypoint python /autologin.py ${LI_LOGIN_TIMEOUT:-180} 2>&1 | grep -E "autologin:|Cookies exported|Profile saved|timeout|rror|failed" \
  | cut -c1-300 > .linkedin-relogin.out
cat .linkedin-relogin.out >> "$LOG"
docker start "$C" >/dev/null
sleep 20
r=$(probe)
log "after login: $r"
if [ "$r" = ok ] && grep -q "Profile saved" .linkedin-relogin.out; then
  notify "LinkedIn had signed Suslik out; it signed in again by itself and LinkedIn works again."
elif [ "$r" = ok ]; then
  log "the new login failed but the old session still works"
else
  last_fail=$now; save
  notify "LinkedIn signed Suslik out and the automatic sign-in did not work (LinkedIn probably wants a verification code or captcha). Sign in by hand: ssh -L 6080:localhost:6080 to this server, then cd $MCPDIR && ./setup.sh login, then ./setup.sh run."
fi
