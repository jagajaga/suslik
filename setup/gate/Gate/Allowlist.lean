-- SPDX-License-Identifier: AGPL-3.0-only
import Gate.Bytes

/-!
# The allowlist: every place the gate may send to

This is THE one definition of destinations. The page's `connect-src` (`Gate.Csp`,
`lake exe gate-csp`) is derived from it and proven to permit exactly what it permits
(`csp_iff_allowlist`), and the gate's requests are proven to go only to hosts it
matches.
-/

/-- The cloud providers whose APIs the page talks to. -/
inductive Provider
  | hetzner
  | digitalocean
  deriving DecidableEq

/-- The wildcard DNS services that name the user's new server by its IP address. -/
inductive ServerDomain
  | sslip
  | nip

def providerHost : Provider → Bytes
  | .hetzner => b!"api.hetzner.cloud"
  | .digitalocean => b!"api.digitalocean.com"

/-- Hetzner's second API (Storage Boxes), which takes the same token as its Cloud API. -/
def hetznerApiHost : Bytes := b!"api.hetzner.com"

/-- The services whose keys the page can check before a create (`checkKey`): each one's API takes
only its own key, and only to read whether the key works. -/
inductive KeyService
  | anthropic
  | openai
  | elevenlabs
  | deepseek
  | fireflies
  deriving DecidableEq

def keyServiceHost : KeyService → Bytes
  | .anthropic => b!"api.anthropic.com"
  | .openai => b!"api.openai.com"
  | .elevenlabs => b!"api.elevenlabs.io"
  | .deepseek => b!"api.deepseek.com"
  | .fireflies => b!"api.fireflies.ai"

/-- The relay a Linux server reports its address to (`pollRelay`): ntfy.sh's public topics. -/
def relayHost : Bytes := b!"ntfy.sh"

def serverSuffix : ServerDomain → Bytes
  | .sslip => b!"sslip.io"
  | .nip => b!"nip.io"

/-- An allowed host: exactly `host`, or (`wildcard`) any name under `host`. -/
structure HostRule where
  host : Bytes
  wildcard : Bool

/-- Provider APIs by exact name (Hetzner has two); the key services' APIs and the relay by exact
name; the server's names under the wildcard DNS services. -/
def allowlist : List HostRule :=
  [ ⟨providerHost .hetzner, false⟩
  , ⟨hetznerApiHost, false⟩
  , ⟨providerHost .digitalocean, false⟩
  , ⟨keyServiceHost .anthropic, false⟩
  , ⟨keyServiceHost .openai, false⟩
  , ⟨keyServiceHost .elevenlabs, false⟩
  , ⟨keyServiceHost .deepseek, false⟩
  , ⟨keyServiceHost .fireflies, false⟩
  , ⟨relayHost, false⟩
  , ⟨serverSuffix .sslip, true⟩
  , ⟨serverSuffix .nip, true⟩ ]

/-- `r.matches h`: exact rules match `h = r.host`; wildcard rules match a host that is
`r.host` preceded by a dot and a non-empty label (`x.sslip.io`, not `sslip.io`). -/
def HostRule.matches (r : HostRule) (h : Bytes) : Bool :=
  if r.wildcard then
    match Bytes.stripSuffix (Lst.append b!"." r.host) h with
    | some (_ :: _) => true
    | _ => false
  else
    Bytes.beq h r.host
