-- SPDX-License-Identifier: AGPL-3.0-only
import Gate.Json

/-!
# Provider and server calls

The requests the gate makes: to a cloud provider's API (Hetzner `/v1`, DigitalOcean `/v2`),
each with `Authorization: Bearer <cloud token>`, and to the user's new server (contract §3),
each with `X-Setup-Code`. A call's arguments land in the request's path only after `Call.ok`
has checked them (server ids are decimal digits, names `suslik-[a-z0-9]{4}`), so every path
the gate writes is a `PathOk` one.

`Provider.parseServer` reads the server a create or get response describes;
`Provider.parseFor` is what the state machine stores for a response to each kind of call.
-/

/-- The kinds of request, as the state machine tracks them while they are pending. -/
inductive Op
  | checkToken
  | catalogA
  | catalogB
  | create
  | getServer
  | findServer
  | delete
  | status
  | linuxAnswers
  | signinCode
  | retry
  | keys
  /-- Backups (`Gate.Backup`): a Hetzner Storage Box, made, read, looked up by name, deleted. -/
  | createBox
  | getBox
  | findBox
  | deleteBox
  /-- Backups: a DigitalOcean Spaces access key, made and deleted. -/
  | createSpacesKey
  | deleteSpacesKey
  /-- A check of the key for a key service (`Gate.Check`), one pending per service. -/
  | keyCheck (v : KeyService)
  /-- A poll of the relay a Linux server reports its address to (`Gate.Check`). -/
  | relay
  /-- The second, late round of the "More features" keys (`sendKeysLate`). -/
  | keysLate
  deriving DecidableEq

/-- A server as the gate knows it. `id`: decimal digits only (the provider's id), empty for a
server the user typed in; `ip`: the public IPv4 address, once known. -/
structure ServerRef where
  id : Bytes
  name : Bytes
  ip : Option IPv4

def optIpBeq : Option IPv4 → Option IPv4 → Bool
  | none, none => true
  | some a, some b => a.a = b.a && a.b = b.b && a.c = b.c && a.d = b.d
  | _, _ => false

def ServerRef.beq (x y : ServerRef) : Bool :=
  Bytes.beq x.id y.id && Bytes.beq x.name y.name && optIpBeq x.ip y.ip

def optServerBeq : Option ServerRef → Option ServerRef → Bool
  | none, none => true
  | some x, some y => x.beq y
  | _, _ => false

/-! ## Argument checks -/

/-- A provider's server id: 1–20 decimal digits. -/
def serverIdOk (id : Bytes) : Bool :=
  match id with
  | [] => false
  | _ :: _ => lenLe 20 id && allBytes isDigit id

/-- A region or size slug: `[a-z0-9-]{1,40}`. -/
def slugOk (s : Bytes) : Bool :=
  match s with
  | [] => false
  | _ :: _ => lenLe 40 s && allBytes (fun c => isLower c || isDigit c || c = 45) s

/-- A server name the page creates (contract §7): `suslik-[a-z0-9]{4}`. -/
def serverNameOk (n : Bytes) : Bool :=
  match Bytes.stripPrefix b!"suslik-" n with
  | some rest => lenEq 4 rest && allBytes (fun c => isLower c || isDigit c) rest
  | none => false

/-! ## Provider calls -/

structure CreateArgs where
  name : Bytes
  region : Bytes
  size : Bytes
  userData : List Part

/-- A call to a provider's API, with its arguments. -/
inductive Call
  | checkToken
  | catalogA
  | catalogB
  | create (a : CreateArgs)
  | getServer (id : Bytes)
  | findServer (name : Bytes)
  | delete (id : Bytes)

def Call.op : Call → Op
  | .checkToken => .checkToken
  | .catalogA => .catalogA
  | .catalogB => .catalogB
  | .create _ => .create
  | .getServer _ => .getServer
  | .findServer _ => .findServer
  | .delete _ => .delete

/-- Whether the call's arguments may be used. -/
def Call.ok : Call → Bool
  | .create a => serverNameOk a.name && slugOk a.region && slugOk a.size
  | .getServer id => serverIdOk id
  | .findServer n => serverNameOk n
  | .delete id => serverIdOk id
  | _ => true

def Call.method : Call → Method
  | .create _ => .post
  | .delete _ => .delete
  | _ => .get

def Call.path : Provider → Call → Bytes
  | .hetzner, .checkToken => b!"/v1/locations"
  | .hetzner, .catalogA => b!"/v1/locations"
  | .hetzner, .catalogB => b!"/v1/server_types?per_page=50"
  | .hetzner, .create _ => b!"/v1/servers"
  | .hetzner, .getServer id => Lst.append b!"/v1/servers/" id
  | .hetzner, .findServer n => Lst.append b!"/v1/servers?name=" n
  | .hetzner, .delete id => Lst.append b!"/v1/servers/" id
  | .digitalocean, .checkToken => b!"/v2/account"
  | .digitalocean, .catalogA => b!"/v2/regions?per_page=200"
  | .digitalocean, .catalogB => b!"/v2/sizes?per_page=200"
  | .digitalocean, .create _ => b!"/v2/droplets"
  | .digitalocean, .getServer id => Lst.append b!"/v2/droplets/" id
  | .digitalocean, .findServer _ => b!"/v2/droplets?tag_name=suslik&per_page=200"
  | .digitalocean, .delete id => Lst.append b!"/v2/droplets/" id

/-- The JSON body of a create (contract §7). The name and slugs have passed `Call.ok`, so they
need no escaping; the user data (the cloud-config) is a JSON string. -/
def createBody : Provider → CreateArgs → List Part
  | .hetzner, a =>
    [ .lit (cat [ b!"{\"name\":\"", a.name, b!"\",\"server_type\":\"", a.size
                , b!"\",\"location\":\"", a.region
                , b!"\",\"image\":\"ubuntu-24.04\",\"user_data\":\"" ])
    , .jsonStr a.userData
    , .lit b!"\",\"labels\":{\"suslik\":\"setup\"},\"start_after_create\":true}" ]
  | .digitalocean, a =>
    [ .lit (cat [ b!"{\"name\":\"", a.name, b!"\",\"region\":\"", a.region
                , b!"\",\"size\":\"", a.size
                , b!"\",\"image\":\"ubuntu-24-04-x64\",\"user_data\":\"" ])
    , .jsonStr a.userData
    , .lit b!"\",\"tags\":[\"suslik\"]}" ]

def authHeader : Bytes × List Part := (b!"Authorization", [.lit b!"Bearer ", .secret .cloudToken])

/-- The request for a provider call. -/
def Provider.request (p : Provider) (id : UInt32) (c : Call) : Request :=
  match c with
  | .create a =>
    ⟨id, .post, .provider p, c.path p,
      [authHeader, (b!"Content-Type", [.lit b!"application/json"])], createBody p a⟩
  | _ => ⟨id, c.method, .provider p, c.path p, [authHeader], []⟩

/-! ## Server calls (contract §3) -/

inductive ServerCall
  | status
  | answers (file : List Part)
  | signin
  | retry
  /-- `POST /setup/keys`: the "More features" keys (`keysFile`), to the server only; `late`: the
  second round, which the server asks for after the install. -/
  | keys (late : Bool) (file : List Part)

def ServerCall.op : ServerCall → Op
  | .status => .status
  | .answers _ => .linuxAnswers
  | .signin => .signinCode
  | .retry => .retry
  | .keys late _ => if late then .keysLate else .keys

def setupCodeHeader : Bytes × List Part := (b!"X-Setup-Code", [.secret .setupCode])

/-- A call to the server at `pre`-`ip` under the wildcard service `d` (`Dest.server`). -/
def serverRequest (pre : Bytes) (ip : IPv4) (d : ServerDomain) (id : UInt32) : ServerCall → Request
  | .status => ⟨id, .get, .server pre ip d, b!"/setup/status", [setupCodeHeader], []⟩
  | .answers file =>
    ⟨id, .post, .server pre ip d, b!"/setup/answers",
      [setupCodeHeader, (b!"Content-Type", [.lit b!"text/plain"])], file⟩
  | .signin =>
    ⟨id, .post, .server pre ip d, b!"/setup/signin",
      [setupCodeHeader, (b!"Content-Type", [.lit b!"application/json"])],
      [.lit b!"{\"code\": \"", .jsonStr [.secret .signinCode], .lit b!"\"}"]⟩
  | .retry => ⟨id, .post, .server pre ip d, b!"/setup/retry", [setupCodeHeader], []⟩
  | .keys _ file =>
    ⟨id, .post, .server pre ip d, b!"/setup/keys",
      [setupCodeHeader, (b!"Content-Type", [.lit b!"text/plain"])], file⟩

/-! ## Reading servers from responses -/

/-- A public IPv4 address in dotted form. -/
def publicIp (s : Bytes) : Option IPv4 :=
  match IPv4.parse s with
  | some ip => if ip.isPublic then some ip else none
  | none => none

/-- DigitalOcean: the first `networks.v4[]` entry with `type` `public`. -/
def firstPublicV4 : List JValue → Option IPv4
  | [] => none
  | n :: rest =>
    match n.field b!"type" with
    | some (.str t) =>
      if Bytes.beq t b!"public" then
        match n.field b!"ip_address" with
        | some (.str a) => publicIp a
        | _ => none
      else firstPublicV4 rest
    | _ => firstPublicV4 rest

/-- The server's public address: Hetzner `public_net.ipv4.ip`, DigitalOcean the first public
`networks.v4[]` entry's `ip_address`. `none` while there is none (or it is not public). -/
def serverIp : Provider → JValue → Option IPv4
  | .hetzner, v =>
    match v.path [b!"public_net", b!"ipv4", b!"ip"] with
    | some (.str s) => publicIp s
    | _ => none
  | .digitalocean, v =>
    match v.path [b!"networks", b!"v4"] with
    | some (.arr ns) => firstPublicV4 ns
    | _ => none

/-- A server object: numeric `id` (digits only), string `name`, and the address. -/
def serverOf (p : Provider) (v : JValue) : Option ServerRef :=
  match v.field b!"id", v.field b!"name" with
  | some (.num raw), some (.str n) => if serverIdOk raw then some ⟨raw, n, serverIp p v⟩ else none
  | _, _ => none

/-- The member holding one server (`server`, `droplet`) or a list of them. -/
def Provider.one : Provider → Bytes
  | .hetzner => b!"server"
  | .digitalocean => b!"droplet"

def Provider.many : Provider → Bytes
  | .hetzner => b!"servers"
  | .digitalocean => b!"droplets"

/-- The server a create or get response describes. -/
def Provider.parseServer (p : Provider) (body : Bytes) : Option ServerRef :=
  match Json.parse body with
  | some j =>
    match j.field p.one with
    | some v => serverOf p v
    | none => none
  | none => none

/-- Whether the server a create or get response describes is switched off: Hetzner
`server.status` and DigitalOcean `droplet.status` are both `"off"` then. A new server is never
off on its own (Hetzner: initializing, starting, running; DigitalOcean: new, active): its
cloud-init switches it off when setup stops before the server can report (`cloudConfig`). -/
def Provider.serverOff (p : Provider) (body : Bytes) : Bool :=
  match Json.parse body with
  | some j =>
    match j.path [p.one, b!"status"] with
    | some (.str s) => Bytes.beq s b!"off"
    | _ => false
  | none => false

/-- The first listed server named `name`. -/
def findNamed (p : Provider) (name : Bytes) : List JValue → Option ServerRef
  | [] => none
  | v :: rest =>
    match v.field b!"name" with
    | some (.str n) => if Bytes.beq n name then serverOf p v else findNamed p name rest
    | _ => findNamed p name rest

/-- The server named `name` in a list response. -/
def Provider.findServer (p : Provider) (name : Bytes) (body : Bytes) : Option ServerRef :=
  match Json.parse body with
  | some j =>
    match j.field p.many with
    | some (.arr xs) => findNamed p name xs
    | _ => none
  | none => none

/-- The server a successful response to `op` describes: for `findServer`, the one named `name`
(the name sent with the create); for `create` and `getServer`, the one in the body. -/
def Provider.parseFor (p : Provider) (op : Op) (name : Bytes) (body : Bytes) : Option ServerRef :=
  match op with
  | .findServer => p.findServer name body
  | _ => p.parseServer body
