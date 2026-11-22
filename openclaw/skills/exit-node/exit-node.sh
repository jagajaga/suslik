#!/bin/sh
# SPDX-License-Identifier: AGPL-3.0-only
# exit-node — flip the bot's HEADLESS BROWSER between the server IP and the home exit node.
# Only web browsing is affected (it routes through the ts-openclaw Tailscale SOCKS5
# proxy); the bot's own traffic (Telegram, LLM) stays direct, so the bot stays fast.
# Toggles the exit node on the sidecar over the shared tailscaled socket.
#
#   exit-node.sh on       # browsing appears from home (exit node)
#   exit-node.sh off      # browsing appears from the server
#   exit-node.sh status   # current state + the IP the browser appears as
set -u

CFG="${MYBOT_CONFIG_DIR:-$(dirname "$0")/../../../config}"   # in the gateway: /opt/mybot/config
EXIT_NODE="${EXIT_NODE_HOST:-$(python3 "$CFG/instance_settings.py" get EXIT_NODE_HOST)}"   # tailnet IP or name
action="${1:-status}"

# What the browser appears as = the socks5 proxy's egress.
browser_ip() { curl -s --max-time 8 --socks5-hostname ts-openclaw:1055 http://api.ipify.org 2>/dev/null || echo unknown; }

if ! tailscale status >/dev/null 2>&1; then
  echo "⚠️ exit-node: can't reach the Tailscale sidecar (ts-openclaw). Is it running?" >&2
  exit 1
fi

case "$action" in
  on)
    tailscale set --exit-node="$EXIT_NODE" --exit-node-allow-lan-access=true || {
      echo "⚠️ exit-node: failed to enable (is the home exit node online?)" >&2; exit 1; }
    sleep 3
    echo "🟢 Browser exit ON — web browsing now appears from your home connection."
    echo "   Browser IP now: $(browser_ip)"
    ;;
  off)
    tailscale set --exit-node= || { echo "⚠️ exit-node: failed to disable" >&2; exit 1; }
    sleep 2
    echo "⚪ Browser exit OFF — web browsing back to the server IP."
    echo "   Browser IP now: $(browser_ip)"
    ;;
  status)
    # Authoritative: non-empty ExitNodeID = on (userspace status shows "idle; exit node").
    if tailscale debug prefs 2>/dev/null | grep -q '"ExitNodeID": "[^"]'; then
      echo "🟢 Browser exit ON  → browsing appears from $(browser_ip)"
    else
      echo "⚪ Browser exit OFF → browsing appears from $(browser_ip)"
    fi
    ;;
  *)
    echo "usage: exit-node.sh [on|off|status]" >&2; exit 2 ;;
esac
