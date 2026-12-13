-- SPDX-License-Identifier: AGPL-3.0-only
import Gate.Wire
import GateTests.Machine

/-!
`lake exe gate-vectors [path]`: writes the gate's wire test vectors, by default to
`../test/wire-vectors.json` (run from `setup/gate`).

Each vector is a list of events, as the page sends them, and the gate's output for each, both
in hex, computed here natively by `stepBytes` from `initGate`. `setup/test/wasm.test.mjs`
replays the events through the WebAssembly module and requires the same bytes. The scenarios
are the state machine's (`GateTests/Machine.lean`) with secret values filled in, a few made for
the wire (bad secrets, malformed events), and pseudo-random sequences from a fixed seed.
Everything is synthetic: made-up names and tokens, RFC 5737 addresses.
-/

open Fixtures

/-! ## Inputs -/

/-- Synthetic secret values that `secretOk` accepts. -/
def secretValue : SecretKind → Bytes
  | .cloudToken => b!"hcloud-tok_A1.b2:c3"
  | .anthropicKey => b!"sk-ant-api03-synthetic"
  | .openaiKey => b!"sk-proj-synthetic"
  | .setupCode => b!"ABCDEFGHIJKLMNOPQRSTUVWXYZ234567ABCDEFGHIJKLMNOPQRST"
  | .fetchToken => b!"github_pat_synthetic"
  | .signinCode => b!"pasted#code-1"
  | .feature f => Lst.append b!"synthetic_" f.envName
  | .boxPassword => b!"Synthetic-box-pw.01"

/-- An event as the page sends it: a secret comes with its value. -/
def wire : Event → Bytes
  | .secretSet k => encodeInput (.setSecret k (secretValue k))
  | e => encodeEvent e

def secret (k : SecretKind) (v : Bytes) : Bytes := encodeInput (.setSecret k v)

def evs (es : List Event) : List Bytes := es.map wire

/-! ## Scenarios -/

def scenarios : List (List Bytes) :=
  [ -- a Hetzner create, answered with the address
    evs hetznerUp
    -- a second create is ignored
  , evs (hetznerUp ++ [create])
    -- a refused answer blocks the create
  , evs (ready .hetzner ++ [.setAnswer .ownerName b!"Zoe\nSTART=no", create])
    -- a 4xx to a create allows another
  , evs (ready .hetzner ++ [create, .response 1 422 b!"{\"error\":{\"code\":\"invalid_input\"}}", create])
    -- DigitalOcean: no address at first, then one on a tick
  , evs (doUp ++ [.tick])
    -- status polls alternate sslip.io and nip.io until one answers
  , evs (shown ++ [.tick, .tick, .response 3 200 statusRunning, .tick, .netError 4, .tick])
    -- until a status answers, ticks also ask the provider; a switched-off server is reported
  , evs (shown ++ [.tick, .response 3 200 hetznerOff, .tick])
  , evs (doUp ++ [.serverShown ipD, .tick, .response 4 200 doOff, .tick])
    -- no status request before the address is shown; not for another address
  , evs (hetznerUp ++ [.tick, .serverShown ip8, .tick])
    -- a lost create is looked up by name
  , evs (lost ++ [.response 2 200 hetznerFound, .serverShown ipH, .tick])
    -- a forged and a repeated answer
  , evs (hetznerUp ++ [.response 9 200 hetznerCreated, .response 1 201 hetznerCreated])
    -- Linux: typed address, shown, answers sent once and accepted
  , evs (linuxShown ++ [.sendLinuxAnswers, .sendLinuxAnswers, .response 1 200 [], .tick])
    -- Linux: a private address is refused, a new one hides the old
  , evs (linux ++ [.setLinuxServer b!"192.168.1.2", .setLinuxServer b!"https://203-0-113-7.nip.io/",
      .serverShown ipH, .setLinuxServer b!"203.0.113.8", .setLinuxServer b!"https://k7m2qx-203-0-113-8.sslip.io",
      .serverShown ipH, .tick, .setLinuxServer b!"https://abcd23-203-0-113-8.nip.io", .tick])
    -- Other provider: the cloud-init, refused until release and setup code are there, then
    -- given to the page with its secrets filled in; then the typed address as in Linux mode
  , evs ([.chooseLinux, .renderCloudInit, .secretSet .anthropicKey, .setAnswer .ownerName zoe,
      .setAnswer .ownerTz b!"Europe/Berlin", .setAnswer .aiProvider b!"anthropic-key",
      .setAnswer .setupPageOrigin b!"https://example.github.io", .setRelease release false,
      .renderCloudInit, .setAnswer .namePrefix b!"k7m2qx", .renderCloudInit, .secretSet .setupCode, .renderCloudInit, .renderCloudInit,
      .setLinuxServer b!"203.0.113.7", .serverShown ipH, .tick])
    -- pre-release: the cloud-init needs the fetch token; in cloud mode it is ignored
  , evs (linux ++ [.setRelease release true, .renderCloudInit, .secretSet .fetchToken,
      .renderCloudInit])
  , evs (ready .hetzner ++ [.renderCloudInit])
    -- the sign-in code and retry go to the shown server only
  , evs (shown ++ [.secretSet .signinCode, .sendSigninCode, .response 2 200 [], .retry,
      .netError 3])
    -- delete clears the server
  , evs (deleted ++ [.tick, create])
    -- a reloaded page resumes by name and never creates
  , evs (resumedByName ++ [.response 1 200 hetznerFound, create, .serverShown ipH, .tick])
    -- resume by id
  , evs (ready .hetzner ++ [.resume b!"4711" b!"suslik-ab12", .response 1 200 hetznerCreated])
    -- token check and catalog
  , evs (ready .hetzner ++ [.checkToken, .response 1 401 b!"{\"error\":{}}", .checkToken,
      .response 2 200 b!"{}", .loadCatalog, .response 3 200 b!"{\"locations\":[]}",
      .response 4 500 b!"oops"])
    -- pre-release: the fetch token is needed, then sent
  , evs ((ready .hetzner).map (fun | .setRelease r _ => .setRelease r true | e => e)
      ++ [create, .secretSet .fetchToken, create])
    -- the OpenAI key, as AI_PROVIDER and as the optional extra
  , evs (ready .digitalocean b!"openai-key" ++ [doCreate, .secretSet .openaiKey, doCreate])
    -- a subscription takes no monthly limit: refused, then sent once the limit is emptied
  , evs (ready .hetzner b!"claude-subscription" ++ [.setAnswer .monthlyLimit b!"20", create,
      .setAnswer .monthlyLimit [], create])
    -- the import cap: a share with an API key is refused, then dollars are sent
  , evs (ready .hetzner b!"anthropic-key" ++ [.setAnswer .importCap b!"20%", create,
      .setAnswer .importCap b!"5/day", create])
    -- secrets the wire refuses (R13): not stored, so the create still lacks them
  , evs [.chooseCloud .hetzner] ++
      [ secret .cloudToken [], secret .cloudToken b!"tok en", secret .cloudToken b!"tok\"",
        secret .setupCode b!"ABCDEFGH", secret .setupCode ((secretValue .setupCode).map (fun c => if c = 65 then 49 else c)),
        secret .signinCode (List.replicate 513 97), secret .anthropicKey b!"sk-ant\n",
        secret .fetchToken "töken".toUTF8.toList ]
      ++ evs [.checkToken]
    -- "More features": a key to the shown server only, SETUP_KEYS in the cloud-init, refused bytes
  , evs (ready .hetzner ++ [.secretSet (.feature .fireflies), create, .setAnswer .setupKeys b!"yes",
      create, .response 1 201 hetznerCreated, .sendKeys, .serverShown ipH, .sendKeys,
      .response 2 500 [], .sendKeys, .response 3 204 [], .sendKeys])
      ++ [secret (.feature .serpapi) b!"a b", secret (.feature .serpapi) []]
    -- a Storage Box: refused without the key, made once, read, looked up after a lost answer, deleted
  , evs (boxReady.take 3 ++ [boxCreate, .setBoxSshKey (sshKey ++ b!"\n"), boxCreate, .setBoxSshKey sshKey,
      .createStorageBox b!"suslik-ab12-backups" b!"nbg1", boxCreate, boxCreate, .netError 1,
      .response 2 200 boxFound, .getStorageBox b!"1", .getStorageBox b!"4242", .response 3 200 boxActive,
      .deleteStorageBox b!"4242", .response 4 201 b!"{}"])
    -- a Storage Box: a 4xx allows another create; the answer's id
  , evs (boxReady ++ [boxCreate, .response 1 422 b!"{}", boxCreate, .response 2 201 boxCreated,
      .getStorageBox b!"4242"])
    ++ [secret .boxPassword b!"short-1A", secret .boxPassword b!"Abcdefghij1\"x"]
    -- a Spaces key: made once, its answer to the page, deleted; refused at Hetzner
  , evs (spacesReady ++ [spacesCreate, spacesCreate, .response 1 201 spacesCreated, .deleteSpacesKey,
      .response 2 204 [], .deleteSpacesKey, .setBoxSshKey sshKey, boxCreate])
  , evs ([.chooseCloud .hetzner, .secretSet .cloudToken, spacesCreate, .deleteSpacesKey])
    -- key checks: each key to its own service, any mode, one pending per service, the status only
  , evs ([.checkKey .anthropicKey, .secretSet .anthropicKey, .checkKey .anthropicKey, .checkKey .anthropicKey,
      .secretSet .openaiKey, .checkKey .openaiKey, .response 1 200 b!"{\"data\":[]}", .netError 2,
      .checkKey .anthropicKey, .secretSet (.feature .elevenlabs), .checkKey (.feature .elevenlabs),
      .secretSet (.feature .deepseek), .checkKey (.feature .deepseek), .secretSet (.feature .fireflies),
      .checkKey (.feature .fireflies), .response 5 500 b!"{\"errors\":[]}", .checkKey .cloudToken,
      .checkKey (.feature .serpapi)])
  , evs (shown ++ [.checkKey .anthropicKey, .response 3 401 b!"{}"])
    -- the relay: Linux only, no server set, a 32-byte hex topic, one poll pending, no secret
  , evs ([.pollRelay b!"0123456789abcdef0123456789abcdef", .chooseLinux, .pollRelay b!"0123456789ABCDEF",
      .pollRelay b!"0123456789abcdef0123456789abcdef", .pollRelay b!"0123456789abcdef0123456789abcdef",
      .response 1 200 b!"{\"id\":\"x\",\"event\":\"message\",\"message\":\"203.0.113.7 tag\"}\n",
      .pollRelay b!"0123456789abcdef0123456789abcdef", .netError 2,
      .setLinuxServer b!"https://k7m2qx-203-0-113-7.sslip.io", .pollRelay b!"0123456789abcdef0123456789abcdef"])
  , evs (ready .hetzner ++ [.pollRelay b!"0123456789abcdef0123456789abcdef"])
    -- the keys: SETUP_KEYS with none yet, an empty first round, a late round with what came since
  , evs (ready .hetzner ++ [.setAnswer .setupKeys b!"yes", create, .response 1 201 hetznerCreated,
      .serverShown ipH, .sendKeys, .response 2 204 [], .secretSet (.feature .connectInApp),
      .secretSet (.feature .deepseek), .sendKeysLate, .sendKeysLate, .response 3 500 [], .sendKeysLate,
      .response 4 204 [], .sendKeysLate])
    ++ [secret (.feature .connectInApp) b!"telegram.whatsapp.google", secret (.feature .connectInApp) b!"a b"]
    -- malformed events: unknown tags and codes, short, trailing bytes
  , [ [], [14, 0], [19], [99], [1], [1, 3], [1, 1, 0], [3, 7, 0, 0, 0, 0], [3, 1, 5, 0, 0, 0, 97],
      [5, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 2], [15, 203, 0, 113], [200, 1, 0, 0, 0, 200],
      [201, 1, 0, 0], [9, 9], [24], [24, 99], [24, 2, 0], [25, 1, 0, 0], [26, 0], [27] ]
  ]

/-! ## Pseudo-random sequences -/

/-- A 32-bit linear congruential generator (Numerical Recipes' constants). -/
def lcg (x : UInt32) : UInt32 := x * 1664525 + 1013904223

def pick {α : Type} (xs : List α) (r : UInt32) (d : α) : α :=
  xs.getD ((r >>> 8).toNat % xs.length) d

def bodies : List Bytes :=
  [[], b!"{}", hetznerCreated, hetznerFound, doCreated, doActive, statusRunning, b!"not json",
    hetznerOff, doOff, boxCreated, boxFound, spacesCreated]

def statuses : List UInt16 := [200, 201, 202, 401, 403, 404, 410, 422, 500, 502]

/-- One event from the seed: anything the page might send, in any order. -/
def randomEvent (r1 r2 r3 : UInt32) : Bytes :=
  let pool : List Bytes :=
    evs [ .chooseCloud .hetzner, .chooseCloud .digitalocean, .chooseLinux, .checkToken,
      .loadCatalog, create, doCreate, .tick, .tick, .tick, .delete, .sendLinuxAnswers, .renderCloudInit,
      .sendSigninCode, .retry, .sendKeys, .secretSet (.feature .elevenlabs),
      .secretSet .boxPassword, .setBoxSshKey sshKey, boxCreate, .getStorageBox b!"4242",
      .getStorageBox [], .deleteStorageBox b!"4242", spacesCreate, .deleteSpacesKey,
      .setAnswer .setupKeys b!"yes", .serverShown ipH, .serverShown ipD,
      .setLinuxServer b!"203.0.113.7", .setLinuxServer b!"https://k7m2qx-203-0-113-7.sslip.io",
      .setAnswer .namePrefix b!"k7m2qx", .resume [] b!"suslik-ab12", .resume b!"4711" [],
      .secretSet .cloudToken, .secretSet .setupCode, .secretSet .anthropicKey,
      .secretSet .signinCode, .setAnswer .ownerName zoe, .setAnswer .ownerTz b!"Europe/Berlin",
      .setAnswer .aiProvider b!"anthropic-key", .setRelease release false,
      .response ((r2 >>> 4) % 8 + 1) (pick statuses r2 200) (pick bodies r3 []),
      .response ((r2 >>> 4) % 8 + 1) (pick statuses r3 200) (pick bodies r2 []),
      .netError ((r3 >>> 4) % 8 + 1) ]
    ++ [secret .cloudToken b!"bad token", [r2.toUInt8], [14, r3.toUInt8]]
  pick pool r1 []

/-- `n` events from seed `x`, after `start`. -/
def randomRun (start : List Bytes) : Nat → UInt32 → List Bytes
  | 0, _ => start
  | n + 1, x =>
    let a := lcg x
    let b := lcg a
    let c := lcg b
    randomRun (start ++ [randomEvent a b c]) n c

def randomScenarios : List (List Bytes) :=
  (List.range 10).map fun i =>
    let seed := UInt32.ofNat (0x5eed0000 + i)
    let start := if i % 2 = 0 then evs (ready (if i % 4 = 0 then .hetzner else .digitalocean)) else []
    randomRun start (20 + 3 * i) seed

/-! ## Output -/

def hexDigitChar (v : Nat) : Char := "0123456789abcdef".toList.getD v '0'

def hex (b : Bytes) : String :=
  String.ofList (b.flatMap fun c => [hexDigitChar (c.toNat / 16), hexDigitChar (c.toNat % 16)])

/-- The outputs of `stepBytes` for each event, from `initGate`. -/
def outputs (es : List Bytes) : List Bytes :=
  let rec go (g : Gate) : List Bytes → List Bytes
    | [] => []
    | e :: rest =>
      let (g', out) := stepBytes g ⟨e.toArray⟩
      out.data.toList :: go g' rest
  go initGate es

def strList (xs : List String) : String :=
  "[" ++ ", ".intercalate (xs.map fun x => "\"" ++ x ++ "\"") ++ "]"

def vectorJson (es : List Bytes) : String :=
  "  {\"events\": " ++ strList (es.map hex) ++ ",\n   \"outputs\": " ++ strList ((outputs es).map hex) ++ "}"

def main (args : List String) : IO UInt32 := do
  let path := args.headD "../test/wire-vectors.json"
  let all := scenarios ++ randomScenarios
  IO.FS.writeFile path ("[\n" ++ ",\n".intercalate (all.map vectorJson) ++ "\n]\n")
  IO.println s!"gate-vectors: {all.length} vectors, {(all.map List.length).foldl (· + ·) 0} events → {path}"
  return 0
