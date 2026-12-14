// SPDX-License-Identifier: AGPL-3.0-only
// The edge's Caddy (public-edge and desk-edge): the standard modules plus one, the rate limiter the asker site's
// one fixed limit needs (docs/CIRCLES.md §9.1). Built with go.mod and go.sum from this directory, so every module
// is the one pinned here; nothing is fetched by name at build time.
package main

import (
	caddycmd "github.com/caddyserver/caddy/v2/cmd"

	_ "github.com/caddyserver/caddy/v2/modules/standard"
	_ "github.com/mholt/caddy-ratelimit"
)

func main() {
	caddycmd.Main()
}
