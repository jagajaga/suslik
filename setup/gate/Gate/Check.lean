-- SPDX-License-Identifier: AGPL-3.0-only
import Gate.Backup

/-!
# Key checks and the relay poll

Two kinds of request that need no server and no cloud token:

* **A key check** (`checkKey`): before a create, the page asks a key service whether the key the
  user typed works. Each request goes to that service's API (`Dest.keyCheck`) and carries that
  service's key only: the Anthropic key to `api.anthropic.com`, the OpenAI key to
  `api.openai.com`, the ElevenLabs, DeepSeek and Fireflies "More features" keys each to their own
  API. Each reads the key's account and changes nothing. Only the HTTP status goes back to the
  page (`Note.keyChecked`), never the body.
* **The relay poll** (`pollRelay`): the Linux command reports the machine's address to an ntfy.sh
  topic the page made up; the page polls it (`GET /<topic>/json?poll=1`, `Dest.relay`) with no
  secret in the request (`relay_no_secret`). The answer goes back to the page as it came
  (`Note.relay`, capped at `relayCap` bytes); the page checks the message's HMAC and then sets the
  address as if typed (`setLinuxServer`). Nothing in the gate trusts the relay.
-/

/-- The service a secret can be checked at, if any. -/
def FeatureKey.checkedAt : FeatureKey → Option KeyService
  | .elevenlabs => some .elevenlabs
  | .deepseek => some .deepseek
  | .fireflies => some .fireflies
  | _ => none

def SecretKind.checkedAt : SecretKind → Option KeyService
  | .anthropicKey => some .anthropic
  | .openaiKey => some .openai
  | .feature f => f.checkedAt
  | _ => none

/-- The secret a key service's check carries. -/
def KeyService.secret : KeyService → SecretKind
  | .anthropic => .anthropicKey
  | .openai => .openaiKey
  | .elevenlabs => .feature .elevenlabs
  | .deepseek => .feature .deepseek
  | .fireflies => .feature .fireflies

/-- The request that checks the key of service `v`: a read of the key's own account. -/
def KeyService.request (id : UInt32) : KeyService → Request
  | .anthropic =>
    ⟨id, .get, .keyCheck .anthropic, b!"/v1/models?limit=1",
      [ (b!"x-api-key", [.secret .anthropicKey]), (b!"anthropic-version", [.lit b!"2023-06-01"])
      , (b!"anthropic-dangerous-direct-browser-access", [.lit b!"true"]) ], []⟩
  | .openai =>
    ⟨id, .get, .keyCheck .openai, b!"/v1/models",
      [(b!"Authorization", [.lit b!"Bearer ", .secret .openaiKey])], []⟩
  | .elevenlabs =>
    ⟨id, .get, .keyCheck .elevenlabs, b!"/v1/user", [(b!"xi-api-key", [.secret (.feature .elevenlabs)])], []⟩
  | .deepseek =>
    ⟨id, .get, .keyCheck .deepseek, b!"/user/balance",
      [(b!"Authorization", [.lit b!"Bearer ", .secret (.feature .deepseek)])], []⟩
  | .fireflies =>
    -- GraphQL takes a query only in a POST body; this one reads the key's own user id
    ⟨id, .post, .keyCheck .fireflies, b!"/graphql",
      [ (b!"Authorization", [.lit b!"Bearer ", .secret (.feature .fireflies)])
      , (b!"Content-Type", [.lit b!"application/json"]) ],
      [.lit b!"{\"query\":\"{ user { user_id } }\"}"]⟩

/-- A relay topic the page made up: exactly 32 bytes of `[0-9a-f]`. -/
def relayTopicOk (t : Bytes) : Bool := lenEq 32 t && allBytes (fun c => isDigit c || (97 ≤ c && c ≤ 102)) t

/-- The relay poll: every message the topic holds, as JSON lines. No header, no body. -/
def relayRequest (id : UInt32) (topic : Bytes) : Request :=
  ⟨id, .get, .relay, Lst.append b!"/" (Lst.append topic b!"/json?poll=1"), [], []⟩

/-- The most of a relay answer that goes back to the page (16 KiB). -/
def relayCap : Nat := 16384

/-- The first `n` bytes. -/
def takeBytes : Nat → Bytes → Bytes
  | 0, _ => []
  | _ + 1, [] => []
  | n + 1, c :: rest => c :: takeBytes n rest
