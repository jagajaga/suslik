#!/bin/sh
# SPDX-License-Identifier: AGPL-3.0-only
# Start the LinkedIn MCP server. Chromium's lock in the saved profile names the container it was taken in; a new
# container (every `up` after a change makes one) is another host to Chromium, which then refuses the profile. Nothing
# else uses the profile while this container starts, so the lock is stale: clear it, then run upstream's entrypoint.
rm -f "$HOME/.linkedin-mcp/profile/SingletonLock" "$HOME/.linkedin-mcp/profile/SingletonCookie" \
  "$HOME/.linkedin-mcp/profile/SingletonSocket"
exec linkedin-mcp-entrypoint python -m linkedin_mcp_server "$@"
