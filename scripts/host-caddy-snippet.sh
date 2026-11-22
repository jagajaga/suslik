#!/usr/bin/env bash
# SPDX-License-Identifier: AGPL-3.0-only
# Print the block to add to a Caddy that already runs on this host and owns ports 80/443,
# so that it forwards the assistant's paths to this installation's auth proxy.
#
#   scripts/host-caddy-snippet.sh            print the snippet for DOMAIN
#   scripts/host-caddy-snippet.sh | sudo tee /etc/caddy/conf.d/mybot.caddy   (if your Caddyfile imports conf.d)
#
# Use it with AUTH_MODE=domain, EDGE_TLS=off and EDGE_BIND=127.0.0.1: the host's Caddy
# terminates TLS and this stack's proxy stays on loopback. It only prints; it changes nothing.
# If DOMAIN already has a site block, put the two inner directives into that block instead.
set -euo pipefail
ROOT="$(cd "$(dirname "$(readlink -f "${BASH_SOURCE[0]}")")/.." && pwd)"
. "$ROOT/config/instance_settings.sh"
: "${DOMAIN:?set DOMAIN in config/instance.env}"
upstream="${HOST_CADDY_UPSTREAM:-127.0.0.1:${EDGE_HTTP_PORT:-8080}}"
sync_domain="${SYNC_DOMAIN:-sync.$DOMAIN}"

cat <<SNIPPET
$DOMAIN {
	# The assistant's panels and its login portal; everything else on this site is yours.
	@mybot path /authelia* /api* /static* /locales* /secure*
	handle @mybot {
		reverse_proxy $upstream
	}
}
SNIPPET
if printf '%s' "${MODULES:-}" | tr ',' '\n' | grep -qx sync; then
cat <<SNIPPET

$sync_domain {
	reverse_proxy $upstream
}
SNIPPET
fi
