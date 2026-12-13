-- SPDX-License-Identifier: AGPL-3.0-only
import Gate.Machine
import GateTests.Fixtures

open Fixtures

/-! # The state machine, driven through event lists -/

/-- Runs the events from `s`, collecting every request and note. -/
def runFrom (s : State) : List Event → State × List Request × List Note
  | [] => (s, [], [])
  | e :: es =>
    let (s1, r1, n1) := step s e
    let (s2, r2, n2) := runFrom s1 es
    (s2, r1 ++ r2, n1 ++ n2)

def run (es : List Event) : State × List Request × List Note := runFrom State.init es

def reqs (es : List Event) : List Request := (run es).2.1
def notes (es : List Event) : List Note := (run es).2.2
def final (es : List Event) : State := (run es).1

def urls (es : List Event) : List Bytes := (reqs es).map (·.url)
def lastUrl (es : List Event) : Option Bytes := (urls es).getLast?
/-- The status requests' URLs only (a cloud tick also asks the provider, until a status answers). -/
def statusUrls (es : List Event) : List Bytes := (urls es).filter (b!"/setup/status".isSuffixOf ·)

def body (r : Request) : Option Bytes := Part.renderList secrets r.body
def headers (r : Request) : Option (List (Bytes × Bytes)) := renderHeaders secrets r.headers

def Note.isInvalid : Note → Bool | .invalid _ => true | _ => false
def Note.isIgnored : Note → Bool | .ignored _ => true | _ => false
def Note.isServerKnown : Note → Bool | .serverKnown _ => true | _ => false
def Note.isDeleted : Note → Bool | .deleted => true | _ => false
def Note.isStopped : Note → Bool | .serverStopped => true | _ => false
def Note.isProviderError : Note → Bool | .providerError _ _ _ => true | _ => false
def Note.isAccepted : Note → Bool | .answersAccepted => true | _ => false
def Note.knownIp : Note → Option (Option IPv4) | .serverKnown s => some s.ip | _ => none

def posts (es : List Event) : List Request := (reqs es).filter (·.method == .post)

/-- Everything a create needs, for `provider` and `ai`. -/
def ready (p : Provider) (ai : Bytes := b!"anthropic-key") : List Event :=
  [ .chooseCloud p, .secretSet .cloudToken, .secretSet .setupCode, .secretSet .anthropicKey
  , .setAnswer .ownerName zoe, .setAnswer .ownerTz b!"Europe/Berlin"
  , .setAnswer .aiProvider ai, .setAnswer .setupPageOrigin b!"https://example.github.io"
  , .setAnswer .namePrefix b!"k7m2qx", .setRelease release false ]

def create : Event := .create b!"fsn1" b!"cx22" b!"suslik-ab12"
def doCreate : Event := .create b!"fra1" b!"s-2vcpu-4gb" b!"suslik-ab12"

/-- A Hetzner server created (request 1) and answered with its address. -/
def hetznerUp : List Event := ready .hetzner ++ [create, .response 1 201 hetznerCreated]

/-! ## Create -/

-- hetzner create sends one POST to api.hetzner.cloud with user_data
#guard (posts (ready .hetzner ++ [create])).length = 1
#guard (posts (ready .hetzner ++ [create])).map (·.url) = [b!"https://api.hetzner.cloud/v1/servers"]
#guard ((posts (ready .hetzner ++ [create])).head?.bind body).map (fun b =>
  (b!"{\"name\":\"suslik-ab12\",\"server_type\":\"cx22\",\"location\":\"fsn1\",\"image\":\"ubuntu-24.04\",\"user_data\":\"#cloud-config\\u000awrite_files:").isPrefixOf b
  && (b!"\",\"labels\":{\"suslik\":\"setup\"},\"start_after_create\":true}").isSuffixOf b) = some true
#guard ((posts (ready .hetzner ++ [create])).head?.bind headers)
  = some [(b!"Authorization", b!"Bearer tok"), (b!"Content-Type", b!"application/json")]
#guard (final (ready .hetzner ++ [create])).createIssued
-- the AI key and the setup code are in the user data, as secrets
#guard (posts (ready .hetzner ++ [create])).map (·.secrets)
  = [[.cloudToken, .anthropicKey, .setupCode]]
-- digitalocean
#guard (posts (ready .digitalocean ++ [doCreate])).map (·.url) = [b!"https://api.digitalocean.com/v2/droplets"]
#guard ((posts (ready .digitalocean ++ [doCreate])).head?.bind body).map (fun b =>
  (b!"{\"name\":\"suslik-ab12\",\"region\":\"fra1\",\"size\":\"s-2vcpu-4gb\",\"image\":\"ubuntu-24-04-x64\",\"user_data\":\"#cloud-config\\u000a").isPrefixOf b
  && (b!"\",\"tags\":[\"suslik\"]}").isSuffixOf b) = some true

-- create twice issues one create
#guard (posts (ready .hetzner ++ [create, create])).length = 1
#guard (notes (ready .hetzner ++ [create, create])).any Note.isIgnored

-- newline in OWNER_NAME refuses create
#guard (notes (ready .hetzner ++ [.setAnswer .ownerName b!"Zoe\nSTART=no", create])).any Note.isInvalid
#guard (posts (ready .hetzner ++ [.setAnswer .ownerName b!"Zoe\nSTART=no", create])).length = 0
#guard (notes [.setAnswer .ownerName b!"Zoe\nB"]).any Note.isInvalid

-- every answer is checked against contract §1 before a create
def refuses (e : Event) : Bool :=
  (posts (ready .hetzner ++ [e, create])).isEmpty
  && (notes (ready .hetzner ++ [e, create])).any Note.isInvalid
#guard refuses (.setAnswer .ownerName b!"Zoe, Jr")
#guard refuses (.setAnswer .ownerName b!"a=b")
#guard refuses (.setAnswer .ownerName [])
#guard refuses (.setAnswer .ownerTz b!"Europe Berlin")
#guard refuses (.setAnswer .ownerTz [])
#guard refuses (.setAnswer .ownerTz (List.replicate 65 97))
#guard refuses (.setAnswer .aiProvider b!"anthropic")
#guard refuses (.setAnswer .monthlyLimit b!"0")
#guard refuses (.setAnswer .monthlyLimit b!"12345678")
#guard refuses (.setAnswer .monthlyLimit b!"5$")
#guard refuses (.setAnswer .setupPageOrigin b!"http://example.github.io")
#guard refuses (.setAnswer .setupPageOrigin b!"https://Example.github.io")
#guard refuses (.setAnswer .setupPageOrigin b!"https://example.github.io/")
#guard refuses (.setAnswer .setupPageOrigin b!"https://example.github.io:")
#guard refuses (.setRelease { release with setupSha256 := b!"00" } false)
#guard !refuses (.setAnswer .ownerTz b!"America/Argentina/Buenos_Aires")
#guard !refuses (.setAnswer .ownerTz b!"Etc/GMT+3")
#guard !refuses (.setAnswer .monthlyLimit b!"1234567")
#guard !refuses (.setAnswer .monthlyLimit [])
#guard !refuses (.setAnswer .setupPageOrigin b!"https://localhost:8443")
-- MEMORY_IMPORT_CAP: dollars a day or a month, or a share of the week
#guard !refuses (.setAnswer .importCap b!"5/day")
#guard !refuses (.setAnswer .importCap b!"123456/month")
#guard importCapOk b!"20%" && importCapOk b!"9%"
#guard !refuses (.setAnswer .importCap [])
#guard refuses (.setAnswer .importCap b!"0/day")
#guard refuses (.setAnswer .importCap b!"1234567/day")
#guard refuses (.setAnswer .importCap b!"5/week")
#guard refuses (.setAnswer .importCap b!"5/day/")
#guard refuses (.setAnswer .importCap b!"/day")
#guard !importCapOk b!"100%"
#guard !importCapOk b!"0%"
#guard !importCapOk b!"20%%"
#guard refuses (.setAnswer .importCap b!"5")
#guard refuses (.setAnswer .namePrefix b!"k7m")
#guard refuses (.setAnswer .namePrefix b!"K7M2QX")
#guard refuses (.setAnswer .namePrefix b!"k7m2-qx")
#guard refuses (.setAnswer .namePrefix (List.replicate 17 97))
#guard !refuses (.setAnswer .namePrefix b!"k7m2")
#guard !refuses (.setAnswer .namePrefix (List.replicate 16 97))
-- OWNER_NAME, OWNER_TZ, AI_PROVIDER and SUSLIK_NAME_PREFIX are required; SETUP_PAGE_ORIGIN and
-- the limit are not
def without (k : AnswerKey) : List Event :=
  (ready .hetzner).filter (fun | .setAnswer k' _ => k' != k | _ => true)
#guard (posts (without .ownerName ++ [create])).isEmpty
#guard (posts (without .ownerTz ++ [create])).isEmpty
#guard (posts (without .aiProvider ++ [create])).isEmpty
#guard (posts (without .setupPageOrigin ++ [create])).length = 1
#guard (posts (without .namePrefix ++ [create])).isEmpty
#guard ((notes (without .namePrefix ++ [create])).filterMap fun | .invalid w => some w | _ => none)
  = [b!"name prefix"]
-- slugs and the server name
#guard (posts (ready .hetzner ++ [.create b!"fsn1" b!"cx22" b!"suslik-AB12"])).isEmpty
#guard (posts (ready .hetzner ++ [.create b!"fsn1" b!"cx22" b!"suslik-ab123"])).isEmpty
#guard (posts (ready .hetzner ++ [.create b!"fsn1\"" b!"cx22" b!"suslik-ab12"])).isEmpty
#guard (posts (ready .hetzner ++ [.create [] b!"cx22" b!"suslik-ab12"])).isEmpty
#guard (posts (ready .hetzner ++ [.create b!"fsn1" (List.replicate 41 97) b!"suslik-ab12"])).isEmpty
-- no release, no create
#guard (posts ((ready .hetzner).filter (fun | .setRelease _ _ => false | _ => true) ++ [create])).isEmpty
-- R4: the AI secret AI_PROVIDER needs
def readyWithout (k : SecretKind) (ai : Bytes) : List Event :=
  (ready .hetzner ai).filter (fun | .secretSet k' => k' != k | _ => true)
#guard (posts (readyWithout .anthropicKey b!"anthropic-key" ++ [create])).isEmpty
#guard (posts (readyWithout .anthropicKey b!"openai-key" ++ [create])).isEmpty
#guard (posts (readyWithout .anthropicKey b!"openai-key" ++ [.secretSet .openaiKey, create])).length = 1
#guard (posts (readyWithout .anthropicKey b!"claude-subscription" ++ [create])).length = 1
#guard (posts (readyWithout .anthropicKey b!"chatgpt-subscription" ++ [create])).length = 1
-- AI_MONTHLY_LIMIT_USD: key providers only (contract §1); empty means none
#guard (posts (ready .hetzner b!"anthropic-key" ++ [.setAnswer .monthlyLimit b!"20", create])).length = 1
#guard (posts (ready .hetzner b!"openai-key" ++ [.secretSet .openaiKey, .setAnswer .monthlyLimit b!"20", create])).length = 1
#guard (posts (readyWithout .anthropicKey b!"claude-subscription" ++ [.setAnswer .monthlyLimit b!"20", create])).isEmpty
#guard (posts (readyWithout .anthropicKey b!"chatgpt-subscription" ++ [.setAnswer .monthlyLimit b!"20", create])).isEmpty
#guard (posts (readyWithout .anthropicKey b!"claude-subscription" ++ [.setAnswer .monthlyLimit [], create])).length = 1
-- MEMORY_IMPORT_CAP fits AI_PROVIDER: dollars with a key, a share with Claude's subscription
#guard (posts (ready .hetzner b!"anthropic-key" ++ [.setAnswer .importCap b!"5/day", create])).length = 1
#guard (posts (ready .hetzner b!"anthropic-key" ++ [.setAnswer .importCap b!"20%", create])).isEmpty
#guard (posts (readyWithout .anthropicKey b!"claude-subscription" ++ [.setAnswer .importCap b!"20%", create])).length = 1
#guard (posts (readyWithout .anthropicKey b!"claude-subscription" ++ [.setAnswer .importCap b!"5/day", create])).isEmpty
#guard (posts (readyWithout .anthropicKey b!"chatgpt-subscription" ++ [.setAnswer .importCap b!"20%", create])).isEmpty
#guard (posts (readyWithout .anthropicKey b!"claude-subscription" ++ [.setAnswer .importCap [], create])).length = 1
-- the order the answers come in does not matter
#guard (posts ([.setAnswer .monthlyLimit b!"20"] ++ readyWithout .anthropicKey b!"claude-subscription" ++ [create])).isEmpty
#guard (posts (readyWithout .cloudToken b!"anthropic-key" ++ [create])).isEmpty
#guard (posts (readyWithout .setupCode b!"anthropic-key" ++ [create])).isEmpty
-- the optional OpenAI key rides along when given
#guard (posts (ready .hetzner ++ [.secretSet .openaiKey, create])).map (·.secrets)
  = [[.cloudToken, .anthropicKey, .openaiKey, .setupCode]]
-- pre-release: the fetch token is required, and goes both to curl and into the answers file
#guard (posts (ready .hetzner ++ [.setRelease release true, create])).isEmpty
#guard (posts (ready .hetzner ++ [.setRelease release true, .secretSet .fetchToken, create])).map (·.secrets)
  = [[.cloudToken, .anthropicKey, .fetchToken, .fetchToken, .setupCode]]
-- create needs cloud mode
#guard (posts ((ready .hetzner).drop 1 ++ [create])).isEmpty

-- a refused create (4xx) may be retried; a server error (5xx) may not
#guard (posts (ready .hetzner ++ [create, .response 1 422 b!"{}", create])).length = 2
#guard (posts (ready .hetzner ++ [create, .response 1 503 b!"{}", create])).length = 1
#guard (notes (ready .hetzner ++ [create, .response 1 422 b!"{}"])).any Note.isProviderError

/-! ## The server's address -/

def ipH : IPv4 := ⟨203, 0, 113, 7⟩
def ip8 : IPv4 := ⟨203, 0, 113, 8⟩
def ipD : IPv4 := ⟨198, 51, 100, 9⟩

-- hetzner create response sets the server ip
#guard (final hetznerUp).server.bind (·.ip) = some ⟨203, 0, 113, 7⟩
#guard (final hetznerUp).server.map (·.id) = some b!"4711"
#guard (final hetznerUp).server.map (·.name) = some b!"suslik-ab12"
#guard (notes hetznerUp).filterMap Note.knownIp = [some ⟨203, 0, 113, 7⟩]
-- a tick with the address shown asks the server for its status, and the provider for the server
#guard (urls (hetznerUp ++ [.serverShown ipH, .tick])).drop 1
  = [b!"https://k7m2qx-203-0-113-7.sslip.io/setup/status", b!"https://api.hetzner.cloud/v1/servers/4711"]
#guard ((reqs (hetznerUp ++ [.serverShown ipH, .tick]))[1]?.bind headers)
  = some [(b!"X-Setup-Code", b!"CODE")]
#guard ((reqs (hetznerUp ++ [.serverShown ipH, .tick]))[2]?.bind headers)
  = some [(b!"Authorization", b!"Bearer tok")]

-- do droplet without ip polls getServer on tick
def doCreatedEvs : List Event := ready .digitalocean ++ [doCreate, .response 1 202 doCreated]
#guard (final doCreatedEvs).server.map (·.ip) = some none
#guard lastUrl (doCreatedEvs ++ [.tick]) = some b!"https://api.digitalocean.com/v2/droplets/3164494"
#guard ((reqs (doCreatedEvs ++ [.tick])).getLast?.map (·.method)) = some .get
-- a getServer already on its way is not asked again
#guard (reqs (doCreatedEvs ++ [.tick, .tick])).length = 2
-- the shown flag is refused while there is no address
#guard !(final (doCreatedEvs ++ [.serverShown ipD])).serverShown
def doUp : List Event := doCreatedEvs ++ [.tick, .response 2 200 doActive]
#guard (final doUp).server.bind (·.ip) = some ⟨198, 51, 100, 9⟩
#guard (notes doUp).filterMap Note.knownIp = [none, some ⟨198, 51, 100, 9⟩]
#guard (urls (doUp ++ [.serverShown ipD, .tick])).drop 2
  = [b!"https://k7m2qx-198-51-100-9.sslip.io/setup/status", b!"https://api.digitalocean.com/v2/droplets/3164494"]
-- getServer stops once the address is known
#guard lastUrl (doUp ++ [.tick]) = some b!"https://api.digitalocean.com/v2/droplets/3164494"
#guard (reqs (doUp ++ [.tick])).length = 2

-- unanswered tick alternates sslip and nip
def shown : List Event := hetznerUp ++ [.serverShown ipH]
#guard statusUrls (shown ++ [.tick, .tick, .tick])
  = [ b!"https://k7m2qx-203-0-113-7.sslip.io/setup/status", b!"https://k7m2qx-203-0-113-7.nip.io/setup/status"
    , b!"https://k7m2qx-203-0-113-7.sslip.io/setup/status" ]
-- request 4 went to nip.io (3 asked the provider); once it answers 200, nip.io is kept
#guard (statusUrls (shown ++ [.tick, .tick, .response 4 200 statusRunning, .tick, .tick])).drop 2
  = [b!"https://k7m2qx-203-0-113-7.nip.io/setup/status", b!"https://k7m2qx-203-0-113-7.nip.io/setup/status"]
-- 403 also settles the domain; a 502 or a network error does not
#guard (statusUrls (shown ++ [.tick, .response 2 403 [], .tick, .tick])).drop 1
  = [b!"https://k7m2qx-203-0-113-7.sslip.io/setup/status", b!"https://k7m2qx-203-0-113-7.sslip.io/setup/status"]
#guard (statusUrls (shown ++ [.tick, .response 2 502 [], .netError 1, .tick])).drop 1
  = [b!"https://k7m2qx-203-0-113-7.nip.io/setup/status"]
#guard (notes (shown ++ [.tick, .response 2 200 statusRunning])).getLast? matches some (.status 200 _)
#guard (notes (shown ++ [.tick, .netError 2])).getLast? matches some (.status 0 _)

-- no status request before serverShown
#guard (reqs (hetznerUp ++ [.tick, .tick])).length = 1
#guard (reqs (hetznerUp ++ [.tick, .tick, .serverShown ipH, .tick])).length = 3
-- serverShown counts only for the current server's address
#guard (reqs (hetznerUp ++ [.serverShown ip8, .tick])).length = 1
#guard (notes (hetznerUp ++ [.serverShown ip8])).getLast?.any Note.isIgnored

-- Until a status answers, each tick also asks the provider for the server, one request at a time:
-- a server whose setup stopped before it could report switches itself off (the cloud-init).
#guard (urls (shown ++ [.tick, .tick])).drop 1
  = [ b!"https://k7m2qx-203-0-113-7.sslip.io/setup/status", b!"https://api.hetzner.cloud/v1/servers/4711"
    , b!"https://k7m2qx-203-0-113-7.nip.io/setup/status" ]
#guard (urls (shown ++ [.tick, .response 3 200 hetznerRunning, .tick])).drop 3
  = [b!"https://k7m2qx-203-0-113-7.nip.io/setup/status", b!"https://api.hetzner.cloud/v1/servers/4711"]
-- once a status has answered, the provider is not asked any more
#guard (urls (shown ++ [.tick, .response 2 200 statusRunning, .response 3 200 hetznerRunning, .tick, .tick])).drop 3
  = [b!"https://k7m2qx-203-0-113-7.sslip.io/setup/status", b!"https://k7m2qx-203-0-113-7.sslip.io/setup/status"]
#guard (urls (shown ++ [.tick, .response 2 403 [], .response 3 200 hetznerRunning, .tick])).getLast?
  = some b!"https://k7m2qx-203-0-113-7.sslip.io/setup/status"
-- a 404 or 502 from the status name does not settle it: the provider is still asked
#guard (urls (shown ++ [.tick, .response 2 502 [], .response 3 200 hetznerRunning, .tick])).getLast?
  = some b!"https://api.hetzner.cloud/v1/servers/4711"
-- switched off: the page is told, the server stays the same
#guard (notes (shown ++ [.tick, .response 3 200 hetznerOff])).getLast?.any Note.isStopped
#guard ((notes (shown ++ [.tick, .response 3 200 hetznerOff])).filter Note.isStopped).length = 1
#guard (final (shown ++ [.tick, .response 3 200 hetznerOff])).server.map (·.id) = some b!"4711"
#guard (final (shown ++ [.tick, .response 3 200 hetznerOff])).serverShown
#guard !(notes (shown ++ [.tick, .response 3 200 hetznerRunning])).any Note.isStopped
#guard !(notes hetznerUp).any Note.isStopped
-- an answer that is not a server, or an error, says nothing about it
#guard !(notes (shown ++ [.tick, .response 3 200 b!"{\"status\": \"off\"}"])).any Note.isStopped
#guard !(notes (shown ++ [.tick, .response 3 500 hetznerOff])).any Note.isStopped
-- a status answer that says off is not the provider's
#guard !(notes (shown ++ [.tick, .response 2 200 hetznerOff])).any Note.isStopped
-- DigitalOcean: the droplet's status
#guard (notes (doUp ++ [.serverShown ipD, .tick, .response 4 200 doOff])).getLast?.any Note.isStopped
#guard !(notes (doUp ++ [.serverShown ipD, .tick, .response 4 200 doActive])).any Note.isStopped
-- before the address is shown, the getServer poll that finds the address can say so too
#guard (notes (doCreatedEvs ++ [.tick, .response 2 200 doOff])).any Note.isStopped

-- create netError looks the server up by name
def lost : List Event := ready .hetzner ++ [create, .netError 1]
#guard urls lost = [b!"https://api.hetzner.cloud/v1/servers", b!"https://api.hetzner.cloud/v1/servers?name=suslik-ab12"]
#guard (posts (lost ++ [create, .tick])).length = 1
#guard (final (lost ++ [.response 2 200 hetznerFound])).server.map (·.id) = some b!"4711"
#guard (final (lost ++ [.response 2 200 hetznerFound])).server.bind (·.ip) = some ⟨203, 0, 113, 7⟩
-- not listed yet: the next tick asks again
#guard lastUrl (lost ++ [.response 2 200 b!"{\"servers\": []}", .tick])
  = some b!"https://api.hetzner.cloud/v1/servers?name=suslik-ab12"
#guard (final (lost ++ [.response 2 200 b!"{\"servers\": []}"])).server.isNone
-- digitalocean lists by tag and picks the name
#guard (urls (ready .digitalocean ++ [doCreate, .netError 1])).getLast?
  = some b!"https://api.digitalocean.com/v2/droplets?tag_name=suslik&per_page=200"
#guard (final (ready .digitalocean ++ [doCreate, .netError 1, .response 2 200
    b!"{\"droplets\": [{\"id\": 1, \"name\": \"other\"}, {\"id\": 3164494, \"name\": \"suslik-ab12\", \"networks\": {\"v4\": []}}]}"])).server.map (·.id)
  = some b!"3164494"

-- forged response with an unknown id is ignored
#guard (final (ready .hetzner ++ [.response 99 200 hetznerCreated])).server.isNone
#guard (notes (ready .hetzner ++ [.response 99 200 hetznerCreated])).all Note.isIgnored
-- and an id is answered once
#guard (final (ready .digitalocean ++ [doCreate, .response 1 202 doCreated, .response 1 200 doActive])).server.bind (·.ip) = none
#guard (final (ready .hetzner ++ [create, .netError 1, .netError 1])).pending.length = 1

/-! ## Linux -/

def addr7 : Bytes := b!"https://k7m2qx-203-0-113-7.sslip.io"
def addr8 : Bytes := b!"https://k7m2qx-203-0-113-8.sslip.io"

def linux : List Event :=
  [ .chooseLinux, .secretSet .setupCode, .secretSet .anthropicKey
  , .setAnswer .ownerName zoe, .setAnswer .ownerTz b!"Europe/Berlin"
  , .setAnswer .aiProvider b!"anthropic-key", .setAnswer .setupPageOrigin b!"https://example.github.io" ]

-- setLinuxServer is ignored in cloud mode
#guard (final (ready .hetzner ++ [.setLinuxServer b!"203.0.113.7"])).server.isNone
#guard (notes (ready .hetzner ++ [.setLinuxServer b!"203.0.113.7"])).any Note.isIgnored
-- setLinuxServer refuses 192.168.1.2
#guard (final (linux ++ [.setLinuxServer b!"192.168.1.2"])).server.isNone
#guard (notes (linux ++ [.setLinuxServer b!"192.168.1.2"])).any Note.isInvalid
#guard (final (linux ++ [.setLinuxServer b!"https://192-168-1-2.sslip.io"])).server.isNone
-- the accepted forms: the prefix setup.sh prints, or none
#guard ([addr7, b!" https://k7m2qx-203-0-113-7.sslip.io\n", b!"https://k7m2qx-203-0-113-7.sslip.io/",
         b!"https://k7m2qx-203-0-113-7.nip.io", b!"https://203-0-113-7.sslip.io",
         b!"https://203-0-113-7.nip.io/"].map fun t =>
          (final (linux ++ [.setLinuxServer t])).server.bind (·.ip))
  = List.replicate 6 (some ⟨203, 0, 113, 7⟩)
#guard ([addr7, b!"https://k7m2qx-203-0-113-7.nip.io", b!"https://203-0-113-7.sslip.io"].map fun t =>
          (final (linux ++ [.setLinuxServer t])).serverPrefix)
  = [b!"k7m2qx", b!"k7m2qx", []]
#guard ([b!"203.0.113", b!"http://203-0-113-7.sslip.io", b!"https://203.0.113.7.sslip.io",
         b!"https://203-0-113-7.sslip.io.evil.example", b!"https://203-0-113-7.sslip.io/x",
         b!"https://x203-0-113-7.sslip.io", b!"https://k7m-203-0-113-7.sslip.io",
         b!"https://K7M2QX-203-0-113-7.sslip.io", b!"https://k7m2qx-x-203-0-113-7.sslip.io",
         b!"https://k7m2qx--203-0-113-7.sslip.io", b!"https://k7m2qx-203-0-113-7-1.sslip.io",
         b!"https://k7m2qx.203-0-113-7.sslip.io", b!"https://k7m2qx-192-168-1-2.sslip.io"].all fun t =>
          (final (linux ++ [.setLinuxServer t])).server.isNone)
-- a bare IP address names no prefix: refused, unless the cloud-init for another provider sent one
#guard (final (linux ++ [.setLinuxServer b!"203.0.113.7"])).server.isNone
#guard (notes (linux ++ [.setLinuxServer b!"203.0.113.7"])).any Note.isInvalid
#guard ([b!"203.0.113.7", b!" 203.0.113.7\n"].map fun t =>
          let f := final (linux ++ [.setAnswer .namePrefix b!"k7m2qx", .setLinuxServer t])
          (f.server.bind (·.ip), f.serverPrefix))
  = List.replicate 2 (some ⟨203, 0, 113, 7⟩, b!"k7m2qx")
#guard lastUrl (linux ++ [.setAnswer .namePrefix b!"k7m2qx", .setLinuxServer b!"203.0.113.7",
    .serverShown ipH, .tick]) = some b!"https://k7m2qx-203-0-113-7.sslip.io/setup/status"
-- an invalid prefix answer does not count
#guard (final (linux ++ [.setAnswer .namePrefix b!"K7", .setLinuxServer b!"203.0.113.7"])).server.isNone
-- a new address hides the old one again
#guard !(final (linux ++ [.setLinuxServer addr7, .serverShown ipH, .setLinuxServer addr8])).serverShown
#guard (final (linux ++ [.setLinuxServer addr7, .serverShown ipH, .setLinuxServer addr7])).serverShown
-- a serverShown for the old address after the server changed does not enable polling
#guard (reqs (linux ++ [.setLinuxServer addr7, .serverShown ipH,
    .setLinuxServer addr8, .serverShown ipH, .tick])).isEmpty
#guard !(final (linux ++ [.setLinuxServer addr7, .serverShown ipH,
    .setLinuxServer addr8, .serverShown ipH])).serverShown
-- the typed twin is polled first
#guard lastUrl (linux ++ [.setLinuxServer b!"https://k7m2qx-203-0-113-7.nip.io/", .serverShown ipH, .tick])
  = some b!"https://k7m2qx-203-0-113-7.nip.io/setup/status"
#guard lastUrl (linux ++ [.setLinuxServer b!"https://203-0-113-7.nip.io/", .serverShown ipH, .tick])
  = some b!"https://203-0-113-7.nip.io/setup/status"
-- the same address under another prefix: still shown (the IP address on screen is the same),
-- and the polls go to the new name, starting over at the typed service
#guard (final (linux ++ [.setLinuxServer addr7, .serverShown ipH,
    .setLinuxServer b!"https://abcd23-203-0-113-7.sslip.io"])).serverShown
#guard (urls (linux ++ [.setLinuxServer addr7, .serverShown ipH, .tick, .response 1 200 statusRunning,
    .setLinuxServer b!"https://abcd23-203-0-113-7.nip.io", .tick, .tick])).drop 1
  = [b!"https://abcd23-203-0-113-7.nip.io/setup/status", b!"https://abcd23-203-0-113-7.sslip.io/setup/status"]
#guard ((notes (linux ++ [.setLinuxServer addr7, .setLinuxServer b!"https://abcd23-203-0-113-7.sslip.io"])).filter
  Note.isServerKnown).length = 1
-- linux answers: once, to the shown server, without SETUP_PAGE_ORIGIN
def linuxShown : List Event := linux ++ [.setLinuxServer addr7, .serverShown ipH]
-- a Linux server is never looked up at a provider: its ticks ask only for the status
#guard (urls (linuxShown ++ [.tick, .tick, .tick])) = [ b!"https://k7m2qx-203-0-113-7.sslip.io/setup/status"
    , b!"https://k7m2qx-203-0-113-7.nip.io/setup/status", b!"https://k7m2qx-203-0-113-7.sslip.io/setup/status" ]
#guard (reqs (linuxShown ++ [.sendLinuxAnswers, .sendLinuxAnswers])).length = 1
#guard (reqs (linux ++ [.setLinuxServer addr7, .sendLinuxAnswers])).isEmpty
#guard ((reqs (linuxShown ++ [.sendLinuxAnswers])).map fun r => (r.method, r.url))
  = [(.post, b!"https://k7m2qx-203-0-113-7.sslip.io/setup/answers")]
#guard ((reqs (linuxShown ++ [.sendLinuxAnswers])).head?.bind body)
  = some (b!"OWNER_NAME=\"" ++ zoe ++ b!"\"\nOWNER_TZ=\"Europe/Berlin\"\nAI_PROVIDER=\"anthropic-key\"\nANTHROPIC_API_KEY=\"sk-ant\"\n")
#guard ((reqs (linuxShown ++ [.sendLinuxAnswers])).head?.bind headers)
  = some [(b!"X-Setup-Code", b!"CODE"), (b!"Content-Type", b!"text/plain")]
#guard (notes (linuxShown ++ [.sendLinuxAnswers, .response 1 204 []])).any Note.isAccepted
-- a refused answer may be sent again
#guard (reqs (linuxShown ++ [.sendLinuxAnswers, .response 1 400 b!"{}", .sendLinuxAnswers])).length = 2
-- the Linux answers never carry the prefix (the server has its name by then)
#guard ((reqs (linux ++ [.setAnswer .namePrefix b!"k7m2qx", .setLinuxServer addr7, .serverShown ipH,
    .sendLinuxAnswers])).head?.bind body)
  = some (b!"OWNER_NAME=\"" ++ zoe ++ b!"\"\nOWNER_TZ=\"Europe/Berlin\"\nAI_PROVIDER=\"anthropic-key\"\nANTHROPIC_API_KEY=\"sk-ant\"\n")
-- a cloud server that refused its cloud-init's answers (a refused key) asks for them again: they go to
-- the shown server, without SETUP_PAGE_ORIGIN or the prefix (the server kept those), once
#guard ((reqs (shown ++ [.sendLinuxAnswers])).drop 1 |>.map fun r => (r.method, r.url))
  = [(.post, b!"https://k7m2qx-203-0-113-7.sslip.io/setup/answers")]
#guard ((reqs (shown ++ [.sendLinuxAnswers])).getLast?.bind body)
  = some (b!"OWNER_NAME=\"" ++ zoe ++ b!"\"\nOWNER_TZ=\"Europe/Berlin\"\nAI_PROVIDER=\"anthropic-key\"\nANTHROPIC_API_KEY=\"sk-ant\"\n")
#guard (reqs (shown ++ [.sendLinuxAnswers, .sendLinuxAnswers])).length = 2
-- not before the address is on screen, nor before a server is known
#guard (reqs (hetznerUp ++ [.sendLinuxAnswers])).length = 1
#guard (reqs (ready .hetzner ++ [.sendLinuxAnswers])).isEmpty
-- a changed answer (the new key's choice, typed again) may be sent once more; in Linux mode too
#guard (reqs (shown ++ [.sendLinuxAnswers, .setAnswer .aiProvider b!"anthropic-key", .sendLinuxAnswers])).length = 3
#guard (reqs (linuxShown ++ [.sendLinuxAnswers, .setAnswer .ownerName zoe, .sendLinuxAnswers])).length = 2
-- no mode, nothing
#guard (reqs [.sendLinuxAnswers]).isEmpty

/-! ## Other provider: the cloud-init, for the page only -/

def Note.cloudInitParts : Note → Option (List Part) | .cloudInit ps => some ps | _ => none
def Note.invalidWhat : Note → Option Bytes | .invalid w => some w | _ => none
def cloudInits (es : List Event) : List (List Part) := (notes es).filterMap Note.cloudInitParts
def cloudInitText (es : List Event) : Option Bytes :=
  (cloudInits es).head?.bind (Part.renderList secrets)
def invalids (es : List Event) : List Bytes := (notes es).filterMap Note.invalidWhat

def other : List Event := linux ++ [.setAnswer .namePrefix b!"k7m2qx", .setRelease release false]

-- one cloud-init note, no request, and nothing changes
#guard (cloudInits (other ++ [.renderCloudInit])).length = 1
#guard (reqs (other ++ [.renderCloudInit])).isEmpty
#guard (final (other ++ [.renderCloudInit])).nextId = (final other).nextId
-- it holds the AI key and the setup code (no cloud token, no sign-in code)
#guard (cloudInits (other ++ [.renderCloudInit])).map Part.secretsList = [[.anthropicKey, .setupCode]]
-- the same cloud-init a Hetzner create sends with the same answers and release
#guard (cloudInitText (other ++ [.renderCloudInit])).map (fun t =>
    some (b!"{\"name\":\"suslik-ab12\",\"server_type\":\"cx22\",\"location\":\"fsn1\",\"image\":\"ubuntu-24.04\",\"user_data\":\""
      ++ jsonEscape t ++ b!"\",\"labels\":{\"suslik\":\"setup\"},\"start_after_create\":true}"))
  = some ((posts (ready .hetzner ++ [create])).head?.bind body)
#guard (cloudInitText (other ++ [.renderCloudInit])).map (b!"#cloud-config\nwrite_files:".isPrefixOf ·)
  = some true
-- the prefix is in the cloud-init's answers file (base64 there): with another prefix, it differs
#guard cloudInitText (other ++ [.renderCloudInit])
  ≠ cloudInitText (other ++ [.setAnswer .namePrefix b!"abcd23", .renderCloudInit])
#guard (posts (ready .hetzner ++ [create])).map (·.url)
  = (posts (ready .hetzner ++ [.setAnswer .namePrefix b!"abcd23", create])).map (·.url)
#guard ((posts (ready .hetzner ++ [create])).head?.bind body)
  ≠ ((posts (ready .hetzner ++ [.setAnswer .namePrefix b!"abcd23", create])).head?.bind body)
-- refused like a create: no release, no setup code, bad answers, a pre-release without its token
#guard invalids (linux ++ [.setAnswer .namePrefix b!"k7m2qx", .renderCloudInit]) = [b!"release"]
#guard invalids (linux ++ [.setRelease release false, .renderCloudInit]) = [b!"name prefix"]
#guard invalids ((other.filter (fun | .secretSet .setupCode => false | _ => true)) ++ [.renderCloudInit])
  = [b!"setup code"]
#guard invalids ((other.filter (fun | .secretSet .anthropicKey => false | _ => true)) ++ [.renderCloudInit])
  = [b!"answers"]
#guard (invalids (other ++ [.setAnswer .ownerName b!"Zoe\nSTART=no", .renderCloudInit])).getLast?
  = some b!"answers"
#guard invalids (other ++ [.setRelease ⟨b!"1.2.0", b!"00", release.setupUrl⟩ false, .renderCloudInit])
  = [b!"release", b!"release"]
#guard invalids (other ++ [.setRelease release true, .renderCloudInit]) = [b!"fetch token"]
#guard (cloudInits (other ++ [.setRelease release true, .secretSet .fetchToken, .renderCloudInit])).map
  (fun ps => let ks := Part.secretsList ps; ks.contains .fetchToken && ks.contains .setupCode
    && !ks.contains .cloudToken && !ks.contains .signinCode) = [true]
-- only in Linux mode: in cloud mode the cloud-init goes to the provider in the create
#guard (notes (ready .hetzner ++ [.renderCloudInit])).getLast? matches some (.ignored _)
#guard (notes [.renderCloudInit]).getLast? matches some (.ignored _)

-- chooseLinux only once, and not after chooseCloud
#guard (final ([.chooseCloud .hetzner, .chooseLinux])).mode = .cloud .hetzner
#guard (notes ([.chooseLinux, .chooseCloud .hetzner])).any Note.isIgnored
#guard (final ([.chooseLinux, .chooseCloud .hetzner])).mode = .linux

/-! ## Sign-in code and retry -/

-- signin code goes only to the server
#guard ((reqs (shown ++ [.secretSet .signinCode, .sendSigninCode])).drop 1).map (fun r => (r.method, r.url))
  = [(.post, b!"https://k7m2qx-203-0-113-7.sslip.io/setup/signin")]
#guard ((reqs (shown ++ [.secretSet .signinCode, .sendSigninCode])).getLast?.bind body)
  = some b!"{\"code\": \"pasted#code\"}"
#guard ((reqs (shown ++ [.secretSet .signinCode, .sendSigninCode])).getLast?.bind headers)
  = some [(b!"X-Setup-Code", b!"CODE"), (b!"Content-Type", b!"application/json")]
#guard (reqs (shown ++ [.sendSigninCode])).length = 1
#guard (reqs (hetznerUp ++ [.secretSet .signinCode, .sendSigninCode])).length = 1
#guard (notes (shown ++ [.secretSet .signinCode, .sendSigninCode, .response 2 409 []])).getLast?
  matches some (.posted .signinCode 409)
-- retry
#guard ((reqs (shown ++ [.retry])).drop 1).map (fun r => (r.method, r.url, r.body.length))
  = [(.post, b!"https://k7m2qx-203-0-113-7.sslip.io/setup/retry", 0)]
#guard (reqs (hetznerUp ++ [.retry])).length = 1

/-! ## Delete and resume -/

-- delete after create sends DELETE and clears the server on 404
def deleted : List Event := hetznerUp ++ [.serverShown ipH, .delete, .response 2 404 []]
#guard ((reqs deleted).getLast?.map fun r => (r.method, r.url))
  = some (.delete, b!"https://api.hetzner.cloud/v1/servers/4711")
#guard (final deleted).server.isNone
#guard !(final deleted).serverShown
#guard (notes deleted).any Note.isDeleted
-- nothing is polled afterwards, and no new create
#guard (reqs (deleted ++ [.tick, create])).length = 2
#guard (final (hetznerUp ++ [.delete, .response 2 500 []])).server.isSome
#guard (reqs (ready .hetzner ++ [.delete])).isEmpty
#guard (urls (ready .digitalocean ++ [doCreate, .response 1 202 doCreated, .delete])).getLast?
  = some b!"https://api.digitalocean.com/v2/droplets/3164494"

-- resume: look up the server a reloaded page created
#guard urls (ready .hetzner ++ [.resume b!"4711" []]) = [b!"https://api.hetzner.cloud/v1/servers/4711"]
#guard (final (ready .hetzner ++ [.resume b!"4711" [], .response 1 200 hetznerCreated])).server.bind (·.ip)
  = some ⟨203, 0, 113, 7⟩
#guard (posts (ready .hetzner ++ [.resume b!"4711" [], create])).isEmpty
#guard (reqs (ready .hetzner ++ [.resume b!"47/11" []])).isEmpty
#guard (reqs (ready .hetzner ++ [create, .resume b!"4711" []])).length = 1
#guard (reqs ([.chooseCloud .hetzner, .resume b!"4711" []])).isEmpty

-- resume by name after reload finds the server and never creates
def resumedByName : List Event := ready .hetzner ++ [.resume [] b!"suslik-ab12"]
#guard (reqs resumedByName).map (fun r => (r.method, r.url))
  = [(.get, b!"https://api.hetzner.cloud/v1/servers?name=suslik-ab12")]
#guard (posts (resumedByName ++ [create])).isEmpty
#guard (final (resumedByName ++ [.response 1 200 hetznerFound])).server.map (·.id) = some b!"4711"
#guard (final (resumedByName ++ [.response 1 200 hetznerFound])).server.bind (·.ip) = some ⟨203, 0, 113, 7⟩
-- not listed yet: the next tick asks again, by name
#guard lastUrl (resumedByName ++ [.response 1 200 b!"{\"servers\": []}", .tick])
  = some b!"https://api.hetzner.cloud/v1/servers?name=suslik-ab12"
#guard (final (resumedByName ++ [.response 1 200 b!"{\"servers\": []}"])).server.isNone
#guard (urls (ready .digitalocean ++ [.resume [] b!"suslik-ab12"]))
  = [b!"https://api.digitalocean.com/v2/droplets?tag_name=suslik&per_page=200"]
-- with both, the id is used and the name kept
#guard urls (ready .hetzner ++ [.resume b!"4711" b!"suslik-ab12"]) = [b!"https://api.hetzner.cloud/v1/servers/4711"]
#guard (final (ready .hetzner ++ [.resume b!"4711" b!"suslik-ab12"])).createdName = b!"suslik-ab12"
-- resume with neither id nor name is invalid
#guard (reqs (ready .hetzner ++ [.resume [] []])).isEmpty
#guard (notes (ready .hetzner ++ [.resume [] []])).any Note.isInvalid
#guard !(final (ready .hetzner ++ [.resume [] []])).createIssued
-- a malformed name is refused too
#guard (reqs (ready .hetzner ++ [.resume [] b!"suslik-AB12"])).isEmpty
#guard (reqs (ready .hetzner ++ [.resume b!"4711" b!"x&y=1"])).isEmpty

/-! ## Token and catalog -/

#guard urls (ready .hetzner ++ [.checkToken]) = [b!"https://api.hetzner.cloud/v1/locations"]
#guard urls (ready .digitalocean ++ [.checkToken]) = [b!"https://api.digitalocean.com/v2/account"]
#guard (notes (ready .hetzner ++ [.checkToken, .response 1 200 b!"{}"])).getLast? matches some .tokenOk
#guard (notes (ready .hetzner ++ [.checkToken, .response 1 401 b!"{}"])).getLast? matches some (.tokenRejected 401)
#guard (reqs [.chooseCloud .hetzner, .checkToken]).isEmpty
#guard urls (ready .hetzner ++ [.loadCatalog])
  = [b!"https://api.hetzner.cloud/v1/locations", b!"https://api.hetzner.cloud/v1/server_types?per_page=50"]
#guard urls (ready .digitalocean ++ [.loadCatalog])
  = [b!"https://api.digitalocean.com/v2/regions?per_page=200", b!"https://api.digitalocean.com/v2/sizes?per_page=200"]
#guard (notes (ready .hetzner ++ [.loadCatalog, .response 2 200 b!"[2]", .response 1 200 b!"[1]"])).getLast?
  matches some (.catalog .catalogA _)
#guard ((reqs (ready .hetzner ++ [.loadCatalog])).map (·.secrets)) = [[.cloudToken], [.cloudToken]]

/-! ## JSON -/

#guard (Json.parse b!" {\"a\": [1, -2.5e+3, true, null, \"x\"]} ").isSome
#guard (Json.parse b!"{\"a\": {\"b\": \"c\"}}").bind (·.path [b!"a", b!"b"]) matches some (.str [99])
#guard (Json.parse b!"\"\\u00e9\\n\\ud83d\\ude00\\/\"") matches some (.str [0xc3, 0xa9, 10, 0xf0, 0x9f, 0x98, 0x80, 47])
#guard (Json.parse b!"\"\\ud83d\"").isNone
#guard (Json.parse b!"\"\\ude00\"").isNone
#guard (Json.parse b!"\"a\nb\"").isNone
#guard (Json.parse b!"{\"a\": 1} x").isNone
#guard (Json.parse b!"{\"a\": 1,}").isNone
#guard (Json.parse b!"[01]").isNone
#guard (Json.parse b!"[1.]").isNone
#guard (Json.parse b!"[]") matches some (.arr [])
#guard (Json.parse b!"{}") matches some (.obj [])
#guard (Json.parse (List.replicate 64 91 ++ List.replicate 64 93)).isSome
#guard (Json.parse (List.replicate 65 91 ++ List.replicate 65 93)).isNone
#guard (Json.parse (List.replicate 3000 91)).isNone

/-! ## "More features" keys: to the server only, never to a provider -/

def ffKey : SecretKind := .feature .fireflies
def elKey : SecretKind := .feature .elevenlabs
/-- A Hetzner create with two feature keys and `SETUP_KEYS=yes`. -/
def readyKeys : List Event := ready .hetzner ++ [.secretSet ffKey, .secretSet elKey, .setAnswer .setupKeys b!"yes"]
def keysShown : List Event := readyKeys ++ [create, .response 1 201 hetznerCreated, .serverShown ipH]

-- the create carries SETUP_KEYS but no feature key, not even as a secret
#guard (posts (readyKeys ++ [create])).map (·.secrets) = [[.cloudToken, .anthropicKey, .setupCode]]
def infixOf (a b : Bytes) : Bool := (List.range (b.length + 1)).any fun i => a.isPrefixOf (b.drop i)
#guard (Part.renderList secrets (answersFile (final readyKeys).answers false false)).map
  (infixOf b!"SETUP_KEYS=\"yes\"\n") = some true
-- SETUP_KEYS may come without a key (keys may be typed during the install); a key without it
-- refuses the create
#guard (posts (ready .hetzner ++ [.setAnswer .setupKeys b!"yes", create])).length = 1
#guard (posts (ready .hetzner ++ [.secretSet ffKey, create])).isEmpty
#guard (notes [.setAnswer .setupKeys b!"no"]).any Note.isInvalid
-- sendKeys: once, a POST of the keys file to the shown server only
#guard ((reqs (keysShown ++ [.sendKeys, .sendKeys])).drop 1).map (fun r => (r.method, r.url))
  = [(.post, b!"https://k7m2qx-203-0-113-7.sslip.io/setup/keys")]
#guard ((reqs (keysShown ++ [.sendKeys])).getLast?.bind body)
  = some b!"ELEVENLABS_API_KEY=\"key-ELEVENLABS_API_KEY\"\nFIREFLIES_API_KEY=\"key-FIREFLIES_API_KEY\"\n"
#guard ((reqs (keysShown ++ [.sendKeys])).getLast?.map (·.secrets)) = some [.setupCode, elKey, ffKey]
-- not before the address is shown; with no key given, an empty keys file
#guard (reqs (readyKeys ++ [create, .response 1 201 hetznerCreated, .sendKeys])).length = 1
#guard (reqs (shown ++ [.sendKeys])).length = 2
#guard ((reqs (shown ++ [.sendKeys])).getLast?.bind body) = some []
#guard ((reqs (shown ++ [.sendKeys])).getLast?.map (·.secrets)) = some [.setupCode]
-- the late round: once more, every key given by then, the same request; once (again after a failure)
#guard ((reqs (keysShown ++ [.sendKeys, .response 2 204 [], .secretSet (.feature .deepseek), .sendKeysLate,
    .sendKeysLate])).drop 1).map (fun r => (r.url, r.secrets))
  = [(b!"https://k7m2qx-203-0-113-7.sslip.io/setup/keys", [.setupCode, elKey, ffKey]),
     (b!"https://k7m2qx-203-0-113-7.sslip.io/setup/keys", [.setupCode, elKey, .feature .deepseek, ffKey])]
#guard (notes (keysShown ++ [.sendKeysLate, .response 2 204 []])).getLast? matches some (.posted .keysLate 204)
#guard (reqs (keysShown ++ [.sendKeysLate, .response 2 500 [], .sendKeysLate])).length = 3
#guard (reqs (keysShown ++ [.sendKeysLate, .netError 2, .sendKeysLate])).length = 3
#guard (reqs (keysShown ++ [.sendKeysLate, .response 2 204 [], .sendKeysLate])).length = 2
#guard (reqs (readyKeys ++ [create, .response 1 201 hetznerCreated, .sendKeysLate])).length = 1
-- CONNECT_IN_APP is a feature key like the others: in the keys file, never in the create
#guard ((reqs (shown ++ [.secretSet (.feature .connectInApp), .sendKeys])).getLast?.bind body)
  = some b!"CONNECT_IN_APP=\"key-CONNECT_IN_APP\"\n"
#guard (posts (ready .hetzner ++ [.secretSet (.feature .connectInApp), .setAnswer .setupKeys b!"yes", create])).map
  (·.secrets) = [[.cloudToken, .anthropicKey, .setupCode]]
-- a failed or lost upload may be sent again; an accepted one not
#guard (reqs (keysShown ++ [.sendKeys, .response 2 500 [], .sendKeys])).length = 3
#guard (reqs (keysShown ++ [.sendKeys, .netError 2, .sendKeys])).length = 3
#guard (reqs (keysShown ++ [.sendKeys, .response 2 204 [], .sendKeys])).length = 2
#guard (notes (keysShown ++ [.sendKeys, .response 2 204 []])).getLast? matches some (.posted .keys 204)
-- Linux: SETUP_KEYS in the answers, the keys themselves only in their own request
#guard ((reqs (linuxShown ++ [.secretSet ffKey, .setAnswer .setupKeys b!"yes", .sendLinuxAnswers,
    .sendKeys])).map (·.secrets)) = [[.setupCode, .anthropicKey], [.setupCode, ffKey]]
-- Other provider: the cloud-init holds no feature key
#guard (cloudInits (other ++ [.secretSet ffKey, .setAnswer .setupKeys b!"yes", .renderCloudInit])).map
  Part.secretsList = [[.anthropicKey, .setupCode]]

/-! ## Backups: a Storage Box at Hetzner, a Spaces key at DigitalOcean -/

def boxReady : List Event :=
  [.chooseCloud .hetzner, .secretSet .cloudToken, .secretSet .boxPassword, .setBoxSshKey sshKey]
def boxCreate : Event := .createStorageBox b!"suslik-ab12-backups" b!"fsn1"
def boxUrl : Bytes := b!"https://api.hetzner.com/v1/storage_boxes"
def boxUp : List Event := boxReady ++ [boxCreate, .response 1 201 boxCreated]
def Note.isStorageBox : Note → Bool | .storageBox _ _ _ => true | _ => false
def Note.isSpacesKey : Note → Bool | .spacesKey _ _ _ => true | _ => false

-- one POST to Hetzner's other API: the cloud token in the header, the password in the body
#guard (reqs (boxReady ++ [boxCreate])).map (fun r => (r.method, r.url)) = [(.post, boxUrl)]
#guard (reqs (boxReady ++ [boxCreate])).map (·.secrets) = [[.cloudToken, .boxPassword]]
#guard ((reqs (boxReady ++ [boxCreate])).head?.bind body).map (fun b =>
  (b!"{\"name\":\"suslik-ab12-backups\",\"location\":\"fsn1\",\"storage_box_type\":\"bx11\",\"password\":\"Box-pw.1234567\",\"ssh_keys\":[\"ssh-ed25519 ").isPrefixOf b) = some true
#guard (final (boxReady ++ [boxCreate])).boxIssued
-- once
#guard (reqs (boxReady ++ [boxCreate, boxCreate])).length = 1
#guard (notes (boxReady ++ [boxCreate, boxCreate])).any Note.isIgnored
-- refused: no password, no key, a bad name or location, another provider, Linux
#guard (reqs [.chooseCloud .hetzner, .secretSet .cloudToken, .setBoxSshKey sshKey, boxCreate]).isEmpty
#guard (reqs [.chooseCloud .hetzner, .secretSet .cloudToken, .secretSet .boxPassword, boxCreate]).isEmpty
#guard (reqs [.chooseCloud .hetzner, .secretSet .boxPassword, .setBoxSshKey sshKey, boxCreate]).isEmpty
#guard (reqs (boxReady ++ [.createStorageBox b!"suslik-ab12-backups" b!"nbg1"])).isEmpty
#guard (reqs (boxReady ++ [.createStorageBox b!"suslik-ab12\",\"x\":\"" b!"fsn1"])).isEmpty
#guard (reqs (boxReady ++ [.createStorageBox b!"suslik-" b!"fsn1"])).isEmpty
#guard (reqs (boxReady ++ [.createStorageBox b!"suslik-ab12-backups-and-more-xy" b!"fsn1"])).isEmpty
#guard (reqs ([.chooseCloud .digitalocean] ++ boxReady.drop 1 ++ [boxCreate])).isEmpty
#guard (reqs ([.chooseLinux] ++ boxReady.drop 1 ++ [boxCreate])).isEmpty
-- the ssh key: an ed25519 line, nothing else
#guard sshKeyOk sshKey
#guard sshKeyOk (sshKey.take 80)            -- no comment
#guard !sshKeyOk (sshKey.take 79)           -- a short blob
#guard !sshKeyOk (sshKey ++ b!"\n")
#guard !sshKeyOk (sshKey ++ b!"\nssh-ed25519 AAAA")
#guard !sshKeyOk (sshKey ++ b!"\"")
#guard !sshKeyOk (sshKey ++ List.replicate 64 97)   -- comment over 64
#guard !sshKeyOk ((sshKey.take 80) ++ b!"=")
#guard !sshKeyOk b!"ssh-rsa AAAAB3NzaC1yc2EAAAADAQABAAABAQ"
#guard (notes [.setBoxSshKey (sshKey ++ b!"\n")]).any Note.isInvalid
#guard (final [.setBoxSshKey sshKey, .setBoxSshKey (sshKey ++ b!"\n")]).boxSshKey.isNone
-- the key is in no answers file and no cloud-init: it is not an answer
#guard (final (boxReady ++ [.setAnswer .ownerName zoe])).answers.length = 1

-- the answer goes to the page; the box id is the gate's from then on
#guard (final boxUp).boxId = some b!"4242"
#guard (notes boxUp).getLast? matches some (.storageBox .createBox 201 _)
#guard (urls (boxUp ++ [.getStorageBox b!"4242", .getStorageBox b!"4243", .deleteStorageBox b!"1",
    .deleteStorageBox b!"4242"])).drop 1
  = [Lst.append boxUrl b!"/4242", Lst.append boxUrl b!"/4242"]
#guard ((reqs (boxUp ++ [.deleteStorageBox b!"4242"])).getLast?.map (·.method)) = some .delete
#guard (notes (boxUp ++ [.getStorageBox b!"4242", .response 2 200 boxActive])).getLast?
  matches some (.storageBox .getBox 200 _)
#guard (final (boxUp ++ [.deleteStorageBox b!"4242", .response 2 201 b!"{}"])).boxId.isNone
-- no read or delete before the gate has an id
#guard (reqs (boxReady ++ [.getStorageBox b!"4242", .deleteStorageBox b!"4242"])).isEmpty
-- a 4xx: no box, another create may go
#guard (posts (boxReady ++ [boxCreate, .response 1 422 b!"{}", boxCreate])).length = 2
-- a lost answer: looked up by name, never created again
#guard urls (boxReady ++ [boxCreate, .netError 1, boxCreate])
  = [boxUrl, Lst.append boxUrl b!"?name=suslik-ab12-backups"]
#guard (final (boxReady ++ [boxCreate, .netError 1, .response 2 200 boxFound])).boxId = some b!"4242"
-- a 5xx: the page may look it up (`getStorageBox` with no id), once at a time
#guard (urls (boxReady ++ [boxCreate, .response 1 503 [], .getStorageBox [], .getStorageBox []])).drop 1
  = [Lst.append boxUrl b!"?name=suslik-ab12-backups"]
-- the box calls carry the cloud token only, never to the server
#guard ((reqs (boxUp ++ [.getStorageBox b!"4242"])).getLast?.map (·.secrets)) = some [.cloudToken]

def spacesReady : List Event := [.chooseCloud .digitalocean, .secretSet .cloudToken]
def spacesCreate : Event := .createSpacesKey b!"suslik-ab12-backups"
def spacesUrl : Bytes := b!"https://api.digitalocean.com/v2/spaces/keys"

#guard (reqs (spacesReady ++ [spacesCreate])).map (fun r => (r.method, r.url)) = [(.post, spacesUrl)]
#guard ((reqs (spacesReady ++ [spacesCreate])).head?.bind body)
  = some b!"{\"name\":\"suslik-ab12-backups\",\"grants\":[{\"bucket\":\"\",\"permission\":\"fullaccess\"}]}"
#guard (reqs (spacesReady ++ [spacesCreate])).map (·.secrets) = [[.cloudToken]]
#guard (reqs (spacesReady ++ [spacesCreate, spacesCreate])).length = 1
#guard (reqs (spacesReady ++ [.deleteSpacesKey])).isEmpty
#guard (reqs ([.chooseCloud .hetzner, .secretSet .cloudToken, spacesCreate])).isEmpty
#guard (notes (spacesReady ++ [spacesCreate, .response 1 201 spacesCreated])).getLast?
  matches some (.spacesKey .createSpacesKey 201 _)
#guard (urls (spacesReady ++ [spacesCreate, .response 1 201 spacesCreated, .deleteSpacesKey])).drop 1
  = [Lst.append spacesUrl b!"/DO00SYNTHETICKEY01"]
#guard (posts (spacesReady ++ [spacesCreate, .response 1 400 b!"{}", spacesCreate])).length = 2
#guard (posts (spacesReady ++ [spacesCreate, .netError 1, spacesCreate])).length = 1

-- a feature key given after the create (the box's host and user) is in the keys file
#guard ((reqs (readyKeys ++ [create, .response 1 201 hetznerCreated,
    .secretSet (.feature .backupSftpHost), .serverShown ipH, .sendKeys])).getLast?.map (·.secrets))
  = some [.setupCode, elKey, ffKey, .feature .backupSftpHost]

/-! ## Key checks: each key to its own service, any mode, the status only -/

def Note.isKeyChecked : Note → Bool | .keyChecked _ _ => true | _ => false

-- the Anthropic key, before any mode or server: one GET to its own API, with only that key
#guard (reqs [.secretSet .anthropicKey, .checkKey .anthropicKey]).map (fun r => (r.method, r.url, r.secrets))
  = [(.get, b!"https://api.anthropic.com/v1/models?limit=1", [.anthropicKey])]
#guard ((reqs [.secretSet .anthropicKey, .checkKey .anthropicKey]).head?.bind headers)
  = some [(b!"x-api-key", b!"sk-ant"), (b!"anthropic-version", b!"2023-06-01"),
          (b!"anthropic-dangerous-direct-browser-access", b!"true")]
#guard (reqs [.secretSet .openaiKey, .checkKey .openaiKey]).map (fun r => (r.url, r.secrets))
  = [(b!"https://api.openai.com/v1/models", [.openaiKey])]
#guard ((reqs [.secretSet .openaiKey, .checkKey .openaiKey]).head?.bind headers)
  = some [(b!"Authorization", b!"Bearer sk-oa")]
#guard (reqs [.secretSet elKey, .checkKey elKey]).map (fun r => (r.url, r.secrets))
  = [(b!"https://api.elevenlabs.io/v1/user", [elKey])]
#guard (reqs [.secretSet (.feature .deepseek), .checkKey (.feature .deepseek)]).map (fun r => (r.url, r.secrets))
  = [(b!"https://api.deepseek.com/user/balance", [.feature .deepseek])]
#guard (reqs [.secretSet ffKey, .checkKey ffKey]).map (fun r => (r.method, r.url, r.secrets))
  = [(.post, b!"https://api.fireflies.ai/graphql", [ffKey])]
-- in any mode, with a server or without
#guard (reqs (shown ++ [.checkKey .anthropicKey])).length = 2
#guard (reqs (linux ++ [.checkKey .anthropicKey])).length = 1
-- refused: no secret; a key with no service to check it at
#guard (reqs [.checkKey .anthropicKey]).isEmpty
#guard (notes [.checkKey .anthropicKey]).any Note.isInvalid
#guard (reqs [.secretSet .cloudToken, .checkKey .cloudToken]).isEmpty
#guard (reqs [.secretSet .setupCode, .checkKey .setupCode]).isEmpty
#guard (reqs [.secretSet (.feature .serpapi), .checkKey (.feature .serpapi)]).isEmpty
#guard (reqs [.secretSet (.feature .connectInApp), .checkKey (.feature .connectInApp)]).isEmpty
-- one pending per service; another service's check goes; after the answer, again
#guard (reqs [.secretSet .anthropicKey, .checkKey .anthropicKey, .checkKey .anthropicKey]).length = 1
#guard (notes [.secretSet .anthropicKey, .checkKey .anthropicKey, .checkKey .anthropicKey]).any Note.isIgnored
#guard (reqs [.secretSet .anthropicKey, .secretSet .openaiKey, .checkKey .anthropicKey, .checkKey .openaiKey]).length = 2
#guard (reqs [.secretSet .anthropicKey, .checkKey .anthropicKey, .response 1 200 b!"{}", .checkKey .anthropicKey]).length = 2
#guard (reqs [.secretSet .anthropicKey, .checkKey .anthropicKey, .netError 1, .checkKey .anthropicKey]).length = 2
-- the answer: the status only, never the body; 0 for no answer; nothing else changes
#guard notes [.secretSet .anthropicKey, .checkKey .anthropicKey, .response 1 401 b!"{\"error\":\"secret\"}"]
  matches [.keyChecked .anthropicKey 401]
#guard notes [.secretSet ffKey, .checkKey ffKey, .netError 1] matches [.keyChecked (.feature .fireflies) 0]
#guard (final (shown ++ [.checkKey .anthropicKey, .response 3 200 b!"{}"])).server.isSome

/-! ## The relay: Linux, no server yet, no secret in the request -/

def topic : Bytes := b!"0123456789abcdef0123456789abcdef"
def Note.isRelay : Note → Bool | .relay _ _ => true | _ => false

#guard (reqs (linux ++ [.pollRelay topic])).map (fun r => (r.method, r.url, r.secrets, r.headers.length, r.body.length))
  = [(.get, b!"https://ntfy.sh/0123456789abcdef0123456789abcdef/json?poll=1", [], 0, 0)]
-- refused: another mode, a server set, a bad topic; a second poll while one is pending
#guard (reqs [.pollRelay topic]).isEmpty
#guard (reqs (ready .hetzner ++ [.pollRelay topic])).isEmpty
#guard (notes (ready .hetzner ++ [.pollRelay topic])).getLast?.map Note.isIgnored = some true
#guard (reqs (linuxShown ++ [.pollRelay topic])).isEmpty
#guard (notes (linuxShown ++ [.pollRelay topic])).getLast?.map Note.isIgnored = some true
#guard (reqs (linux ++ [.setLinuxServer addr7, .pollRelay topic])).isEmpty
#guard (reqs (linux ++ [.pollRelay b!"0123456789ABCDEF0123456789abcdef"])).isEmpty
#guard (reqs (linux ++ [.pollRelay (topic ++ b!"0")])).isEmpty
#guard (reqs (linux ++ [.pollRelay (topic.drop 1)])).isEmpty
#guard (reqs (linux ++ [.pollRelay b!"0123456789abcdef0123456789abcde/"])).isEmpty
#guard (notes (linux ++ [.pollRelay b!"x"])).any Note.isInvalid
#guard (reqs (linux ++ [.pollRelay topic, .pollRelay topic])).length = 1
#guard (notes (linux ++ [.pollRelay topic, .pollRelay topic])).getLast?.map Note.isIgnored = some true
-- after the answer, another poll; the answer goes to the page as it came, capped at 16 KiB
#guard (reqs (linux ++ [.pollRelay topic, .response 1 200 b!"{}", .pollRelay topic])).length = 2
#guard (notes (linux ++ [.pollRelay topic, .response 1 200 b!"{\"message\":\"m\"}"])).getLast?
  matches some (.relay 200 _)
#guard (notes (linux ++ [.pollRelay topic, .response 1 200 (List.replicate 20000 97)])).getLast?.map
  (fun | .relay _ b => b.length | _ => 0) = some 16384
#guard (notes (linux ++ [.pollRelay topic, .netError 1])).getLast? matches some (.relay 0 [])
-- the relay sets nothing: no server until the page types the address in
#guard (final (linux ++ [.pollRelay topic, .response 1 200 b!"{\"message\":\"203.0.113.7\"}"])).server.isNone
