-- SPDX-License-Identifier: AGPL-3.0-only
import Gate.Csp

deriving instance DecidableEq for SourceExpr

#guard renderDirective connectSrc = b!"connect-src https://api.hetzner.cloud https://api.hetzner.com https://api.digitalocean.com https://api.anthropic.com https://api.openai.com https://api.elevenlabs.io https://api.deepseek.com https://api.fireflies.ai https://ntfy.sh https://*.sslip.io https://*.nip.io"
-- the key services and the relay, by exact name only
#guard cspAllows connectSrc b!"https" b!"api.anthropic.com"
#guard cspAllows connectSrc b!"https" b!"ntfy.sh"
#guard !cspAllows connectSrc b!"https" b!"x.ntfy.sh"
#guard !cspAllows connectSrc b!"https" b!"anthropic.com"
#guard !cspAllows connectSrc b!"https" b!"evil.api.openai.com"
#guard cspAllows connectSrc b!"https" b!"203-0-113-7.sslip.io"
-- the install's name prefix: one label, or (CSP3 `*.` matches any depth) more
#guard cspAllows connectSrc b!"https" b!"k7m2qx-203-0-113-7.sslip.io"
#guard cspAllows connectSrc b!"https" b!"k7m2qx-203-0-113-7.nip.io"
#guard cspAllows connectSrc b!"https" b!"a.k7m2qx-203-0-113-7.sslip.io"
#guard cspAllows connectSrc b!"https" b!"api.hetzner.cloud"
#guard cspAllows connectSrc b!"https" b!"api.hetzner.com"
#guard !cspAllows connectSrc b!"https" b!"x.api.hetzner.com"
#guard !cspAllows connectSrc b!"http"  b!"api.hetzner.cloud"
#guard !cspAllows connectSrc b!"https" b!"sslip.io"            -- bare suffix is not *.sslip.io
#guard !cspAllows connectSrc b!"https" b!"evilsslip.io"
#guard !cspAllows connectSrc b!"https" b!"api.hetzner.cloud.example.com"
#guard parseDirective (renderDirective connectSrc) = some connectSrc
