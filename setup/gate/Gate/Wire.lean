-- SPDX-License-Identifier: AGPL-3.0-only
import Gate.Machine

/-!
# The gate's byte interface

The page talks to the gate in bytes: one event in, the requests and notes it causes out.
`stepBytes` is the only entry point the WebAssembly module exports besides `initGate`. It
decodes the event, keeps the secret values (`Secrets`, outside `State`), calls the real `step`,
fills each request's secrets in with `render`, and encodes the result.

All integers are little-endian; `bytes` is a `u32` length, then the bytes.

Event: `u8 tag`, then its fields.

| tag | event | fields |
|---|---|---|
| 1 | chooseCloud | `u8` provider: 1 hetzner, 2 digitalocean |
| 2 | chooseLinux | |
| 3 | setSecret | `u8` kind: 1 cloudToken, 2 anthropicKey, 3 openaiKey, 4 setupCode, 5 fetchToken, 6 signinCode, 7 boxPassword, 16–32 the "More features" keys (`FeatureKey.code`); `bytes` value |
| 4 | setAnswer | `u8` key: 1 ownerName, 2 ownerTz, 3 aiProvider, 4 monthlyLimit, 5 setupPageOrigin, 6 importCap, 7 setupKeys, 8 namePrefix, 9 the server's ssh key for its Storage Box (`setBoxSshKey`, not an answer); `bytes` value |
| 5 | setRelease | `bytes` version, `bytes` sha256, `bytes` url, `u8` prerelease (0 or 1) |
| 6 | checkToken | |
| 7 | loadCatalog | |
| 8 | create | `bytes` region, `bytes` size, `bytes` name |
| 9 | tick | |
| 10 | delete | |
| 11 | setLinuxServer | `bytes` text |
| 12 | resume | `bytes` server id, `bytes` name |
| 13 | sendLinuxAnswers | |
| 14 | renderCloudInit | |
| 15 | serverShown | `u8` a, `u8` b, `u8` c, `u8` d (the address `a.b.c.d`) |
| 16 | sendSigninCode | |
| 17 | retry | |
| 18 | sendKeys | |
| 19 | createStorageBox | `bytes` name, `bytes` location |
| 20 | getStorageBox | `bytes` id |
| 21 | deleteStorageBox | `bytes` id |
| 22 | createSpacesKey | `bytes` name |
| 23 | deleteSpacesKey | |
| 24 | checkKey | `u8` secret kind (as for setSecret): 2 anthropicKey, 3 openaiKey, 16 ELEVENLABS, 17 DEEPSEEK, 23 FIREFLIES (`SecretKind.checkedAt`; others are refused) |
| 25 | pollRelay | `bytes` topic (32 `[0-9a-f]`) |
| 26 | sendKeysLate | |
| 200 | response | `u32` request id, `u16` HTTP status, `bytes` body |
| 201 | netError | `u32` request id |

An event that does not decode exactly (unknown tag or code, short, or with bytes left over)
changes nothing and gives one `invalid` note. `setSecret` stores the value only if `secretOk`
accepts it, and `step` sees only `secretSet k`.

Output: `u32` count, then the items, each `u8 kind` and its fields.

| kind | item | fields |
|---|---|---|
| 1 | request | `u32` id, `u8` method (1 GET, 2 POST, 3 DELETE), `bytes` url, `u32` header count, (`bytes` name, `bytes` value) per header, `bytes` body |
| 2 | tokenOk | |
| 3 | tokenRejected | `u16` status |
| 4 | catalog | `u8` part (1 locations/regions, 2 server types/sizes), `bytes` body |
| 5 | serverKnown | `bytes` id, `bytes` name, `bytes` address `a.b.c.d` or empty |
| 6 | providerError | `u8` op, `u16` status, `bytes` body |
| 7 | status | `u16` status, `bytes` body |
| 8 | deleted | |
| 9 | invalid | `bytes` what |
| 10 | ignored | `bytes` why |
| 11 | answersAccepted | |
| 12 | cloudInit | `bytes` text (UTF-8) |
| 13 | posted | `u8` op, `u16` status |
| 14 | serverStopped | |
| 15 | storageBox | `u8` op, `u16` status, `bytes` body |
| 16 | spacesKey | `u8` op, `u16` status, `bytes` body |
| 17 | keyChecked | `u8` secret kind, `u16` status (the status only, never the body) |
| 18 | relay | `u16` status, `bytes` body (at most `relayCap`, 16 KiB) |

Op codes follow `Op`: 1 checkToken, 2 catalogA, 3 catalogB, 4 create, 5 getServer,
6 findServer, 7 delete, 8 status, 9 linuxAnswers, 10 signinCode, 11 retry, 12 keys,
13 createBox, 14 getBox, 15 findBox, 16 deleteBox, 17 createSpacesKey, 18 deleteSpacesKey,
19–23 keyCheck (anthropic, openai, elevenlabs, deepseek, fireflies), 24 relay, 25 keysLate.
Requests come first, in `step`'s order, then notes;
a request whose secrets are not all set becomes `invalid "secret"`.

`cloudInit` is the one item other than a request that carries secret values: the cloud-init for
a server made at another provider holds the AI keys, the setup code and, for a pre-release, the
fetch token, the same bytes a create would send as user data. `step` returns it as parts
(`Note.cloudInit`), and it is rendered here with `σ` like a request (all set, else
`invalid "secret"`). It goes back only to the page that typed those secrets; no request is
made (`cloud_init_note_local`).

Theorems: `stepBytes_requests` (every request in `stepBytes`'s output is `render σ r` for a
request `r` that `step` returned for the decoded event, so properties 1–3 carry to the bytes),
`cloud_init_note_local` (a `renderCloudInit` sends nothing and changes nothing) and
`output_roundtrip` (`decodeOutput` reads back exactly the items `encodeOutput` wrote).
-/

/-! ## Integers and byte strings -/

def u16le (n : UInt16) : Bytes := [n.toUInt8, (n >>> 8).toUInt8]

def u32le (n : UInt32) : Bytes :=
  [n.toUInt8, (n >>> 8).toUInt8, (n >>> 16).toUInt8, (n >>> 24).toUInt8]

def le16 (a b : UInt8) : UInt16 := a.toUInt16 + b.toUInt16 * 256

def le32 (a b c d : UInt8) : UInt32 :=
  a.toUInt32 + b.toUInt32 * 256 + c.toUInt32 * 65536 + d.toUInt32 * 16777216

def len32Aux {α : Type} : List α → UInt32 → UInt32
  | [], n => n
  | _ :: xs, n => len32Aux xs (n + 1)

/-- The length as a `u32` (modulo 2³²). -/
def len32 {α : Type} (xs : List α) : UInt32 := len32Aux xs 0

/-- `bytes`: the length, then the bytes. -/
def putBytes (b : Bytes) : Bytes := Lst.append (u32le (len32 b)) b

def getU8 : Bytes → Option (UInt8 × Bytes)
  | c :: rest => some (c, rest)
  | [] => none

def getU16 : Bytes → Option (UInt16 × Bytes)
  | a :: b :: rest => some (le16 a b, rest)
  | _ => none

def getU32 : Bytes → Option (UInt32 × Bytes)
  | a :: b :: c :: d :: rest => some (le32 a b c d, rest)
  | _ => none

/-- The first `n` bytes and the rest; `acc` holds the bytes taken so far, reversed. -/
def takeAux : UInt32 → Bytes → Bytes → Option (Bytes × Bytes)
  | n, [], acc => if n = 0 then some (Lst.rev acc, []) else none
  | n, c :: rest, acc => if n = 0 then some (Lst.rev acc, c :: rest) else takeAux (n - 1) rest (c :: acc)

def getBytes (b : Bytes) : Option (Bytes × Bytes) :=
  match getU32 b with
  | some (n, rest) => takeAux n rest []
  | none => none

/-! ## Codes -/

def Provider.code : Provider → UInt8
  | .hetzner => 1
  | .digitalocean => 2

def providerOf (c : UInt8) : Option Provider :=
  if c = 1 then some .hetzner else if c = 2 then some .digitalocean else none

/-- The "More features" keys are secrets 16–25, where backups go 26–32, the services to connect in
the app 33. -/
def FeatureKey.code : FeatureKey → UInt8
  | .elevenlabs => 16
  | .deepseek => 17
  | .googleClientId => 18
  | .googleClientSecret => 19
  | .whatsappKey => 20
  | .telegramApiId => 21
  | .telegramApiHash => 22
  | .fireflies => 23
  | .serpapi => 24
  | .travelpayouts => 25
  | .backupEndpoint => 26
  | .backupBucket => 27
  | .backupAccessKey => 28
  | .backupSecretKey => 29
  | .backupKind => 30
  | .backupSftpHost => 31
  | .backupSftpUser => 32
  | .connectInApp => 33

def featureKeyOf (c : UInt8) : Option FeatureKey :=
  if c = 16 then some .elevenlabs else if c = 17 then some .deepseek
  else if c = 18 then some .googleClientId else if c = 19 then some .googleClientSecret
  else if c = 20 then some .whatsappKey else if c = 21 then some .telegramApiId
  else if c = 22 then some .telegramApiHash else if c = 23 then some .fireflies
  else if c = 24 then some .serpapi else if c = 25 then some .travelpayouts
  else if c = 26 then some .backupEndpoint else if c = 27 then some .backupBucket
  else if c = 28 then some .backupAccessKey else if c = 29 then some .backupSecretKey
  else if c = 30 then some .backupKind else if c = 31 then some .backupSftpHost
  else if c = 32 then some .backupSftpUser else if c = 33 then some .connectInApp else none

def SecretKind.code : SecretKind → UInt8
  | .cloudToken => 1
  | .anthropicKey => 2
  | .openaiKey => 3
  | .setupCode => 4
  | .fetchToken => 5
  | .signinCode => 6
  | .boxPassword => 7
  | .feature f => f.code

def secretKindOf (c : UInt8) : Option SecretKind :=
  if c = 1 then some .cloudToken else if c = 2 then some .anthropicKey
  else if c = 3 then some .openaiKey else if c = 4 then some .setupCode
  else if c = 5 then some .fetchToken else if c = 6 then some .signinCode
  else if c = 7 then some .boxPassword
  else
    match featureKeyOf c with
    | some f => some (.feature f)
    | none => none

def AnswerKey.code : AnswerKey → UInt8
  | .ownerName => 1
  | .ownerTz => 2
  | .aiProvider => 3
  | .monthlyLimit => 4
  | .setupPageOrigin => 5
  | .importCap => 6
  | .setupKeys => 7   -- 6 is MEMORY_IMPORT_CAP's (the memory import)
  | .namePrefix => 8

def answerKeyOf (c : UInt8) : Option AnswerKey :=
  if c = 1 then some .ownerName else if c = 2 then some .ownerTz
  else if c = 3 then some .aiProvider else if c = 4 then some .monthlyLimit
  else if c = 5 then some .setupPageOrigin else if c = 6 then some .importCap
  else if c = 7 then some .setupKeys else if c = 8 then some .namePrefix else none

def Method.code : Method → UInt8
  | .get => 1
  | .post => 2
  | .delete => 3

def methodOf (c : UInt8) : Option Method :=
  if c = 1 then some .get else if c = 2 then some .post else if c = 3 then some .delete else none

def Op.code : Op → UInt8
  | .checkToken => 1
  | .catalogA => 2
  | .catalogB => 3
  | .create => 4
  | .getServer => 5
  | .findServer => 6
  | .delete => 7
  | .status => 8
  | .linuxAnswers => 9
  | .signinCode => 10
  | .retry => 11
  | .keys => 12
  | .createBox => 13
  | .getBox => 14
  | .findBox => 15
  | .deleteBox => 16
  | .createSpacesKey => 17
  | .deleteSpacesKey => 18
  | .keyCheck .anthropic => 19
  | .keyCheck .openai => 20
  | .keyCheck .elevenlabs => 21
  | .keyCheck .deepseek => 22
  | .keyCheck .fireflies => 23
  | .relay => 24
  | .keysLate => 25

/-- Answer code 9 is the server's ssh key for its Storage Box: sent like an answer, but stored
apart (`State.boxSshKey`) and never in an answers file. -/
def boxSshKeyCode : UInt8 := 9

/-! ## Events -/

/-- What the page sends: a secret's value (which `step` never sees), or an event. -/
inductive Input
  | setSecret (k : SecretKind) (v : Bytes)
  | event (e : Event)

/-- The event `step` gets for an input. -/
def Input.toEvent : Input → Event
  | .setSecret k _ => .secretSet k
  | .event e => e

/-- The wire form of an event. `secretSet` has none of its own (the page sends
`Input.setSecret`); it is written as an empty `setSecret`, which decodes to that input. -/
def encodeEvent : Event → Bytes
  | .chooseCloud p => [1, p.code]
  | .chooseLinux => [2]
  | .secretSet k => 3 :: k.code :: putBytes []
  | .setAnswer k v => 4 :: k.code :: putBytes v
  | .setRelease r pre =>
    5 :: Lst.append (putBytes r.version) (Lst.append (putBytes r.setupSha256)
      (Lst.append (putBytes r.setupUrl) [if pre then 1 else 0]))
  | .checkToken => [6]
  | .loadCatalog => [7]
  | .create region size name =>
    8 :: Lst.append (putBytes region) (Lst.append (putBytes size) (putBytes name))
  | .tick => [9]
  | .delete => [10]
  | .setLinuxServer text => 11 :: putBytes text
  | .resume id name => 12 :: Lst.append (putBytes id) (putBytes name)
  | .sendLinuxAnswers => [13]
  | .renderCloudInit => [14]
  | .serverShown ip => [15, ip.a, ip.b, ip.c, ip.d]
  | .sendSigninCode => [16]
  | .retry => [17]
  | .sendKeys => [18]
  | .setBoxSshKey v => 4 :: boxSshKeyCode :: putBytes v
  | .createStorageBox name location => 19 :: Lst.append (putBytes name) (putBytes location)
  | .getStorageBox id => 20 :: putBytes id
  | .deleteStorageBox id => 21 :: putBytes id
  | .createSpacesKey name => 22 :: putBytes name
  | .deleteSpacesKey => [23]
  | .checkKey k => [24, k.code]
  | .pollRelay topic => 25 :: putBytes topic
  | .sendKeysLate => [26]
  | .response id st body => 200 :: Lst.append (u32le id) (Lst.append (u16le st) (putBytes body))
  | .netError id => 201 :: u32le id

def encodeInput : Input → Bytes
  | .setSecret k v => 3 :: k.code :: putBytes v
  | .event e => encodeEvent e

/-- An event with no fields. -/
def bare (e : Event) (rest : Bytes) : Option (Input × Bytes) := some (.event e, rest)

/-- A `u8` code and a `bytes` value. -/
def getCodeBytes (b : Bytes) : Option (UInt8 × Bytes × Bytes) :=
  match getU8 b with
  | some (c, r1) =>
    match getBytes r1 with
    | some (v, r2) => some (c, v, r2)
    | none => none
  | none => none

def getTwoBytes (b : Bytes) : Option (Bytes × Bytes × Bytes) :=
  match getBytes b with
  | some (x, r1) =>
    match getBytes r1 with
    | some (y, r2) => some (x, y, r2)
    | none => none
  | none => none

def getThreeBytes (b : Bytes) : Option (Bytes × Bytes × Bytes × Bytes) :=
  match getBytes b with
  | some (x, r1) =>
    match getTwoBytes r1 with
    | some (y, z, r2) => some (x, y, z, r2)
    | none => none
  | none => none

def boolOf (c : UInt8) : Option Bool := if c = 0 then some false else if c = 1 then some true else none

/-- The fields after tag `tag`, and what follows them. -/
def decodeFields (tag : UInt8) (b : Bytes) : Option (Input × Bytes) :=
  if tag = 1 then
    match getU8 b with
    | some (c, rest) =>
      match providerOf c with
      | some p => some (.event (.chooseCloud p), rest)
      | none => none
    | none => none
  else if tag = 2 then bare .chooseLinux b
  else if tag = 3 then
    match getCodeBytes b with
    | some (c, v, rest) =>
      match secretKindOf c with
      | some k => some (.setSecret k v, rest)
      | none => none
    | none => none
  else if tag = 4 then
    match getCodeBytes b with
    | some (c, v, rest) =>
      if c = boxSshKeyCode then some (.event (.setBoxSshKey v), rest)
      else
        match answerKeyOf c with
        | some k => some (.event (.setAnswer k v), rest)
        | none => none
    | none => none
  else if tag = 5 then
    match getThreeBytes b with
    | some (ver, sha, url, r1) =>
      match getU8 r1 with
      | some (c, rest) =>
        match boolOf c with
        | some pre => some (.event (.setRelease ⟨ver, sha, url⟩ pre), rest)
        | none => none
      | none => none
    | none => none
  else if tag = 6 then bare .checkToken b
  else if tag = 7 then bare .loadCatalog b
  else if tag = 8 then
    match getThreeBytes b with
    | some (region, size, name, rest) => some (.event (.create region size name), rest)
    | none => none
  else if tag = 9 then bare .tick b
  else if tag = 10 then bare .delete b
  else if tag = 11 then
    match getBytes b with
    | some (text, rest) => some (.event (.setLinuxServer text), rest)
    | none => none
  else if tag = 12 then
    match getTwoBytes b with
    | some (id, name, rest) => some (.event (.resume id name), rest)
    | none => none
  else if tag = 13 then bare .sendLinuxAnswers b
  else if tag = 14 then bare .renderCloudInit b
  else if tag = 15 then
    match b with
    | x :: y :: z :: w :: rest => some (.event (.serverShown ⟨x, y, z, w⟩), rest)
    | _ => none
  else if tag = 16 then bare .sendSigninCode b
  else if tag = 17 then bare .retry b
  else if tag = 18 then bare .sendKeys b
  else if tag = 19 then
    match getTwoBytes b with
    | some (name, location, rest) => some (.event (.createStorageBox name location), rest)
    | none => none
  else if tag = 20 then
    match getBytes b with
    | some (id, rest) => some (.event (.getStorageBox id), rest)
    | none => none
  else if tag = 21 then
    match getBytes b with
    | some (id, rest) => some (.event (.deleteStorageBox id), rest)
    | none => none
  else if tag = 22 then
    match getBytes b with
    | some (name, rest) => some (.event (.createSpacesKey name), rest)
    | none => none
  else if tag = 23 then bare .deleteSpacesKey b
  else if tag = 24 then
    match getU8 b with
    | some (c, rest) =>
      match secretKindOf c with
      | some k => some (.event (.checkKey k), rest)
      | none => none
    | none => none
  else if tag = 25 then
    match getBytes b with
    | some (topic, rest) => some (.event (.pollRelay topic), rest)
    | none => none
  else if tag = 26 then bare .sendKeysLate b
  else if tag = 200 then
    match getU32 b with
    | some (id, r1) =>
      match getU16 r1 with
      | some (st, r2) =>
        match getBytes r2 with
        | some (body, rest) => some (.event (.response id st body), rest)
        | none => none
      | none => none
    | none => none
  else if tag = 201 then
    match getU32 b with
    | some (id, rest) => some (.event (.netError id), rest)
    | none => none
  else none

/-- One whole event: a tag, its fields, nothing after. Never `.event (.secretSet _)`. -/
def decodeInput : Bytes → Option Input
  | [] => none
  | tag :: b =>
    match decodeFields tag b with
    | some (i, []) => some i
    | _ => none

/-! ## Output -/

/-- An output item, as on the wire. -/
inductive Item
  | request (r : Rendered)
  | tokenOk
  | tokenRejected (status : UInt16)
  | catalog (part : UInt8) (body : Bytes)
  | serverKnown (id name address : Bytes)
  | providerError (op : UInt8) (status : UInt16) (body : Bytes)
  | status (http : UInt16) (body : Bytes)
  | deleted
  | invalid (what : Bytes)
  | ignored (why : Bytes)
  | answersAccepted
  | posted (op : UInt8) (http : UInt16)
  | cloudInit (text : Bytes)
  | serverStopped
  | storageBox (op : UInt8) (http : UInt16) (body : Bytes)
  | spacesKey (op : UInt8) (http : UInt16) (body : Bytes)
  | keyChecked (kind : UInt8) (http : UInt16)
  | relay (http : UInt16) (body : Bytes)

def encodeHeaders : List (Bytes × Bytes) → Bytes
  | [] => []
  | (n, v) :: hs => Lst.append (putBytes n) (Lst.append (putBytes v) (encodeHeaders hs))

def encodeRendered (r : Rendered) : Bytes :=
  Lst.append (u32le r.id) (r.method.code :: Lst.append (putBytes r.url)
    (Lst.append (u32le (len32 r.headers)) (Lst.append (encodeHeaders r.headers) (putBytes r.body))))

def encodeItem : Item → Bytes
  | .request r => 1 :: encodeRendered r
  | .tokenOk => [2]
  | .tokenRejected st => 3 :: u16le st
  | .catalog part body => 4 :: part :: putBytes body
  | .serverKnown id name addr => 5 :: Lst.append (putBytes id) (Lst.append (putBytes name) (putBytes addr))
  | .providerError op st body => 6 :: op :: Lst.append (u16le st) (putBytes body)
  | .status st body => 7 :: Lst.append (u16le st) (putBytes body)
  | .deleted => [8]
  | .invalid what => 9 :: putBytes what
  | .ignored why => 10 :: putBytes why
  | .answersAccepted => [11]
  | .cloudInit text => 12 :: putBytes text
  | .posted op st => 13 :: op :: u16le st
  | .serverStopped => [14]
  | .storageBox op st body => 15 :: op :: Lst.append (u16le st) (putBytes body)
  | .spacesKey op st body => 16 :: op :: Lst.append (u16le st) (putBytes body)
  | .keyChecked k st => 17 :: k :: u16le st
  | .relay st body => 18 :: Lst.append (u16le st) (putBytes body)

def encodeItems : List Item → Bytes
  | [] => []
  | x :: xs => Lst.append (encodeItem x) (encodeItems xs)

def encodeOutput (xs : List Item) : Bytes := Lst.append (u32le (len32 xs)) (encodeItems xs)

/-! The output decoder chains its reads with `bindOpt` rather than `match`, so that its proofs
rewrite one read at a time: a `match` on a read of concrete bytes makes Lean's kernel evaluate
the read, and through the length arithmetic that takes minutes. -/

/-- The value of `f` on what `o` holds; `none` if it holds nothing. -/
def bindOpt {α β : Type} (o : Option α) (f : α → Option β) : Option β :=
  match o with
  | some a => f a
  | none => none

/-- `some x` when nothing is left, else `none`. -/
def atEnd {α : Type} (x : α) : Bytes → Option α
  | [] => some x
  | _ :: _ => none

def decodeHeaders : Nat → Bytes → Option (List (Bytes × Bytes) × Bytes)
  | 0, b => some ([], b)
  | n + 1, b =>
    bindOpt (getBytes b) fun name => bindOpt (getBytes name.2) fun v =>
    bindOpt (decodeHeaders n v.2) fun hs => some ((name.1, v.1) :: hs.1, hs.2)

def decodeRendered (b : Bytes) : Option (Rendered × Bytes) :=
  bindOpt (getU32 b) fun id => bindOpt (getU8 id.2) fun m =>
  bindOpt (methodOf m.1) fun method => bindOpt (getBytes m.2) fun url =>
  bindOpt (getU32 url.2) fun n => bindOpt (decodeHeaders n.1.toNat n.2) fun hs =>
  bindOpt (getBytes hs.2) fun body => some (⟨id.1, method, url.1, hs.1, body.1⟩, body.2)

/-! The fields of each item kind, one function each, so that a proof about one kind never
has to look at the others. -/

def withRest (x : Item) (b : Bytes) : Option (Item × Bytes) := some (x, b)

def requestFields (b : Bytes) : Option (Item × Bytes) :=
  bindOpt (decodeRendered b) fun r => some (.request r.1, r.2)

def tokenRejectedFields (b : Bytes) : Option (Item × Bytes) :=
  bindOpt (getU16 b) fun st => some (.tokenRejected st.1, st.2)

def catalogFields (b : Bytes) : Option (Item × Bytes) :=
  bindOpt (getU8 b) fun part => bindOpt (getBytes part.2) fun body =>
  some (.catalog part.1 body.1, body.2)

def serverKnownFields (b : Bytes) : Option (Item × Bytes) :=
  bindOpt (getBytes b) fun id => bindOpt (getBytes id.2) fun name =>
  bindOpt (getBytes name.2) fun addr => some (.serverKnown id.1 name.1 addr.1, addr.2)

def providerErrorFields (b : Bytes) : Option (Item × Bytes) :=
  bindOpt (getU8 b) fun op => bindOpt (getU16 op.2) fun st =>
  bindOpt (getBytes st.2) fun body => some (.providerError op.1 st.1 body.1, body.2)

def statusFields (b : Bytes) : Option (Item × Bytes) :=
  bindOpt (getU16 b) fun st => bindOpt (getBytes st.2) fun body =>
  some (.status st.1 body.1, body.2)

def invalidFields (b : Bytes) : Option (Item × Bytes) :=
  bindOpt (getBytes b) fun what => some (.invalid what.1, what.2)

def ignoredFields (b : Bytes) : Option (Item × Bytes) :=
  bindOpt (getBytes b) fun why => some (.ignored why.1, why.2)

def cloudInitFields (b : Bytes) : Option (Item × Bytes) :=
  bindOpt (getBytes b) fun text => some (.cloudInit text.1, text.2)

def postedFields (b : Bytes) : Option (Item × Bytes) :=
  bindOpt (getU8 b) fun op => bindOpt (getU16 op.2) fun st => some (.posted op.1 st.1, st.2)

def storageBoxFields (b : Bytes) : Option (Item × Bytes) :=
  bindOpt (getU8 b) fun op => bindOpt (getU16 op.2) fun st =>
  bindOpt (getBytes st.2) fun body => some (.storageBox op.1 st.1 body.1, body.2)

def spacesKeyFields (b : Bytes) : Option (Item × Bytes) :=
  bindOpt (getU8 b) fun op => bindOpt (getU16 op.2) fun st =>
  bindOpt (getBytes st.2) fun body => some (.spacesKey op.1 st.1 body.1, body.2)

def keyCheckedFields (b : Bytes) : Option (Item × Bytes) :=
  bindOpt (getU8 b) fun k => bindOpt (getU16 k.2) fun st => some (.keyChecked k.1 st.1, st.2)

def relayFields (b : Bytes) : Option (Item × Bytes) :=
  bindOpt (getU16 b) fun st => bindOpt (getBytes st.2) fun body =>
  some (.relay st.1 body.1, body.2)

/-- The fields after kind `kind`. -/
def itemFields (kind : UInt8) (b : Bytes) : Option (Item × Bytes) :=
  if kind = 1 then requestFields b
  else if kind = 2 then withRest .tokenOk b
  else if kind = 3 then tokenRejectedFields b
  else if kind = 4 then catalogFields b
  else if kind = 5 then serverKnownFields b
  else if kind = 6 then providerErrorFields b
  else if kind = 7 then statusFields b
  else if kind = 8 then withRest .deleted b
  else if kind = 9 then invalidFields b
  else if kind = 10 then ignoredFields b
  else if kind = 11 then withRest .answersAccepted b
  else if kind = 12 then cloudInitFields b
  else if kind = 13 then postedFields b
  else if kind = 14 then withRest .serverStopped b
  else if kind = 15 then storageBoxFields b
  else if kind = 16 then spacesKeyFields b
  else if kind = 17 then keyCheckedFields b
  else if kind = 18 then relayFields b
  else none

def decodeItem : Bytes → Option (Item × Bytes)
  | [] => none
  | kind :: b => itemFields kind b

def decodeItems : Nat → Bytes → Option (List Item × Bytes)
  | 0, b => some ([], b)
  | n + 1, b =>
    bindOpt (decodeItem b) fun x => bindOpt (decodeItems n x.2) fun xs => some (x.1 :: xs.1, xs.2)

/-- The items of an output, all of it. Used by tests and the vector generator; the page has its
own decoder (`setup/src/wire.js`), checked against this one's output. -/
def decodeOutput (b : Bytes) : Option (List Item) :=
  bindOpt (getU32 b) fun n => bindOpt (decodeItems n.1.toNat n.2) fun xs => atEnd xs.1 xs.2

/-! ## Secrets as they arrive -/

def tokenByte (c : UInt8) : Bool :=
  isUpper c || isLower c || isDigit c || c = 95 || c = 46 || c = 58 || c = 45

def base32Byte (c : UInt8) : Bool := isUpper c || (50 ≤ c && c ≤ 55)

/-- A "More features" key's bytes: `tokenByte`, and `/`, `+`, `=` (base64-style keys). -/
def featureByte (c : UInt8) : Bool := tokenByte c || c = 47 || c = 43 || c = 61

/-- The special characters of Hetzner's Storage Box password policy, less `$` (`valueOk` refuses
it): `^ ! % / ( ) = ? + # - . , ; : ~ * @ { } _ &`. None needs escaping in JSON. -/
def boxSpecial (c : UInt8) : Bool :=
  c = 94 || c = 33 || c = 37 || c = 47 || c = 40 || c = 41 || c = 61 || c = 63 || c = 43
    || c = 35 || c = 45 || c = 46 || c = 44 || c = 59 || c = 58 || c = 126 || c = 42 || c = 64
    || c = 123 || c = 125 || c = 95 || c = 38

/-- A Storage Box password (Hetzner's policy, ASCII only): 12–128 bytes of letters, digits and
`boxSpecial`, with at least one upper case letter, lower case letter, digit and special. -/
def boxPasswordOk (v : Bytes) : Bool :=
  !lenLe 11 v && lenLe 128 v && allBytes (fun c => isUpper c || isLower c || isDigit c || boxSpecial c) v
    && Lst.any isUpper v && Lst.any isLower v && Lst.any isDigit v && Lst.any boxSpecial v

def signinByte (c : UInt8) : Bool :=
  isUpper c || isLower c || isDigit c || c = 95 || c = 35 || c = 46 || c = 45

/-- Whether a secret value may be stored (R13): `valueOk`, and per kind the cloud, fetch and AI
tokens `[A-Za-z0-9_.:-]+`, the setup code 52 × `[A-Z2-7]` (contract §2), the sign-in code
`[A-Za-z0-9_#.-]{1,512}`, the Storage Box password `boxPasswordOk`. -/
def secretOk (k : SecretKind) (v : Bytes) : Bool :=
  valueOk v &&
    match k with
    | .setupCode => lenEq 52 v && allBytes base32Byte v
    | .signinCode => !(Bytes.beq v []) && lenLe 512 v && allBytes signinByte v
    | .feature _ => !(Bytes.beq v []) && lenLe 512 v && allBytes featureByte v
    | .boxPassword => boxPasswordOk v
    | _ => !(Bytes.beq v []) && allBytes tokenByte v

def SecretKind.what : SecretKind → Bytes
  | .cloudToken => b!"cloud token"
  | .anthropicKey => b!"anthropic key"
  | .openaiKey => b!"openai key"
  | .setupCode => b!"setup code"
  | .fetchToken => b!"fetch token"
  | .signinCode => b!"sign-in code"
  | .feature f => f.envName
  | .boxPassword => b!"box password"

def Secrets.set (σ : Secrets) (k : SecretKind) (v : Bytes) : Secrets :=
  ⟨fun k' => if k' = k then some v else σ.get k'⟩

/-! ## The step -/

/-- The gate: its state, and the secret values the page has given. -/
structure Gate where
  s : State
  σ : Secrets

@[export suslik_gate_init]
def initGate : Gate := ⟨State.init, ⟨fun _ => none⟩⟩

/-- `a.b.c.d`. -/
def IPv4.dotted (ip : IPv4) : Bytes :=
  Lst.append (decimal ip.a) (46 :: Lst.append (decimal ip.b)
    (46 :: Lst.append (decimal ip.c) (46 :: decimal ip.d)))

/-- A note as an item; the cloud-init's secrets are filled in from `σ`. -/
def noteItem (σ : Secrets) : Note → Item
  | .tokenOk => .tokenOk
  | .tokenRejected st => .tokenRejected st
  | .catalog op body => .catalog (match op with | .catalogB => 2 | _ => 1) body
  | .serverKnown srv =>
    .serverKnown srv.id srv.name (match srv.ip with | some ip => ip.dotted | none => [])
  | .providerError op st body => .providerError op.code st body
  | .status st body => .status st body
  | .deleted => .deleted
  | .invalid what => .invalid what
  | .ignored why => .ignored why
  | .answersAccepted => .answersAccepted
  | .posted op st => .posted op.code st
  | .storageBox op st body => .storageBox op.code st body
  | .spacesKey op st body => .spacesKey op.code st body
  | .cloudInit ps =>
    match Part.renderList σ ps with
    | some text => .cloudInit text
    | none => .invalid b!"secret"
  | .serverStopped => .serverStopped
  | .keyChecked k st => .keyChecked k.code st
  | .relay st body => .relay st body

def requestItem (σ : Secrets) (r : Request) : Item :=
  match render σ r with
  | some x => .request x
  | none => .invalid b!"secret"

/-- `step`'s requests, rendered with `σ`, then its notes. -/
def outItems (σ : Secrets) (rs : List Request) (ns : List Note) : List Item :=
  Lst.append (Lst.map (requestItem σ) rs) (Lst.map (noteItem σ) ns)

def runEvent (s : State) (σ : Secrets) (e : Event) : Gate × List Item :=
  match step s e with
  | (s', rs, ns) => (⟨s', σ⟩, outItems σ rs ns)

def stepInput (g : Gate) : Option Input → Gate × List Item
  | none => (g, [.invalid b!"event"])
  | some (.setSecret k v) =>
    if secretOk k v then runEvent g.s (g.σ.set k v) (.secretSet k) else (g, [.invalid k.what])
  | some (.event e) => runEvent g.s g.σ e

def stepList (g : Gate) (input : Bytes) : Gate × List Item := stepInput g (decodeInput input)

/-- One event in, its output out. -/
@[export suslik_gate_step]
def stepBytes (g : Gate) (input : ByteArray) : Gate × ByteArray :=
  match stepList g input.data.toList with
  | (g', items) => (g', ⟨⟨encodeOutput items⟩⟩)

/-! ## Every request on the wire is one `step` made -/

theorem noteItem_ne_request (σ : Secrets) (n : Note) (x : Rendered) : noteItem σ n ≠ .request x := by
  cases n <;> simp only [noteItem] <;> (try split) <;> simp

theorem outItems_request {σ : Secrets} {rs : List Request} {ns : List Note} {x : Rendered}
    (h : Item.request x ∈ outItems σ rs ns) : ∃ r ∈ rs, render σ r = some x := by
  simp only [outItems, Lst.append_eq, Lst.map_eq, List.mem_append, List.mem_map] at h
  rcases h with ⟨r, hr, he⟩ | ⟨n, _, he⟩
  · refine ⟨r, hr, ?_⟩
    unfold requestItem at he
    split at he
    · rename_i y hy; cases he; exact hy
    · cases he
  · exact absurd he (noteItem_ne_request σ n x)

theorem runEvent_request {s : State} {σ : Secrets} {e : Event} {x : Rendered}
    (h : Item.request x ∈ (runEvent s σ e).2) :
    ∃ r ∈ (step s e).2.1, render (runEvent s σ e).1.σ r = some x := by
  unfold runEvent at h ⊢
  exact outItems_request h

/-- Every request in `stepBytes`'s output is a request `r` that `step` returned for the decoded
event, with its secrets filled in (`render`); the output bytes are `encodeOutput` of the items
(read back by `output_roundtrip`). So properties 1–3, proven of `step`, hold of the bytes. -/
theorem stepBytes_requests (g : Gate) (input : ByteArray) :
    (stepBytes g input).2.data.toList = encodeOutput (stepList g input.data.toList).2 ∧
    (stepBytes g input).1 = (stepList g input.data.toList).1 ∧
    ∀ x, Item.request x ∈ (stepList g input.data.toList).2 →
      ∃ i r, decodeInput input.data.toList = some i ∧ r ∈ (step g.s i.toEvent).2.1 ∧
        render (stepBytes g input).1.σ r = some x := by
  refine ⟨rfl, rfl, ?_⟩
  intro x hx
  simp only [stepBytes, stepList] at hx ⊢
  generalize decodeInput input.data.toList = d at hx ⊢
  cases d with
  | none => simp [stepInput] at hx
  | some i =>
    cases i with
    | setSecret k v =>
      simp only [stepInput] at hx ⊢
      split at hx
      · obtain ⟨r, hr, hx'⟩ := runEvent_request hx
        exact ⟨_, r, rfl, hr, by simp only [*, ite_true] at hx' ⊢⟩
      · simp at hx
    | event e =>
      obtain ⟨r, hr, hx'⟩ := runEvent_request hx
      exact ⟨_, r, rfl, hr, hx'⟩

/-! ## The cloud-init stays with the page -/

theorem onRenderCloudInit_local (s : State) :
    (onRenderCloudInit s).1 = s ∧ (onRenderCloudInit s).2.1 = [] := by
  unfold onRenderCloudInit
  (repeat' split) <;> simp [ignore, refuse]

/-- The notes of a `renderCloudInit`, as items, read no secret but those a cloud server's user
data holds: never the cloud token, never the sign-in code (`cloudConfig_secrets`). -/
theorem onRenderCloudInit_notes (s : State) (n : Note) (hn : n ∈ (onRenderCloudInit s).2.2)
    (σ τ : Secrets) (h : ∀ k, k ≠ .cloudToken → k ≠ .signinCode → σ.get k = τ.get k) :
    noteItem σ n = noteItem τ n := by
  unfold onRenderCloudInit at hn
  (repeat' split at hn) <;>
    simp only [ignore, refuse, List.mem_cons, List.not_mem_nil, or_false] at hn <;>
    subst hn
  all_goals first
    | rfl
    | (simp only [noteItem, userData]
       rw [Part.renderList_congr σ τ _ (fun k hk =>
         (h k (cloudConfig_secrets _ _ _ _ _ hk).2 (cloudConfig_secrets _ _ _ _ _ hk).1))])

/-- Other provider: a `renderCloudInit` sends no request and leaves the state as it was (mode,
server, pending requests, everything), and the byte output of such an event holds no request
and leaves the gate as it was. Its note (`cloudInit`, the secrets filled in) goes back to the
page only, and neither the cloud token nor the sign-in code can change it: two secret stores
that differ only in those give the same output. -/
theorem cloud_init_note_local (g : Gate) (input : ByteArray)
    (hi : decodeInput input.data.toList = some (.event .renderCloudInit)) :
    (step g.s .renderCloudInit).1 = g.s ∧ (step g.s .renderCloudInit).2.1 = [] ∧
      (stepBytes g input).1 = g ∧ (∀ x, Item.request x ∉ (stepList g input.data.toList).2) ∧
      ∀ τ : Secrets, (∀ k, k ≠ .cloudToken → k ≠ .signinCode → g.σ.get k = τ.get k) →
        (stepList g input.data.toList).2 = (stepList ⟨g.s, τ⟩ input.data.toList).2 := by
  obtain ⟨h1, h2⟩ := onRenderCloudInit_local g.s
  have hs : step g.s .renderCloudInit = (g.s, [], (step g.s .renderCloudInit).2.2) :=
    Prod.ext h1 (Prod.ext h2 rfl)
  refine ⟨h1, h2, ?_, ?_, ?_⟩
  rotate_left 2
  · intro τ hτ
    simp only [stepList, hi, stepInput, runEvent]
    rw [hs]
    simp only [outItems, Lst.map_eq, Lst.append_eq, List.map_nil, List.nil_append]
    apply List.map_congr_left
    intro n hn
    exact onRenderCloudInit_notes g.s n hn g.σ τ hτ
  · simp only [stepBytes, stepList, hi, stepInput, runEvent]
    generalize (step g.s .renderCloudInit).2.2 = ns at hs
    rw [hs]
  · intro x hx
    simp only [stepList, hi, stepInput] at hx
    obtain ⟨r, hr, -⟩ := runEvent_request hx
    rw [hs] at hr
    cases hr

/-! ## The output reads back -/

/-- A byte string the `u32` length can carry. -/
def Fits (b : Bytes) : Prop := b.length < 4294967296

def Item.Fits : Item → Prop
  | .request r => _root_.Fits r.url ∧ _root_.Fits r.body ∧ r.headers.length < 4294967296
      ∧ ∀ h ∈ r.headers, _root_.Fits h.1 ∧ _root_.Fits h.2
  | .catalog _ body => _root_.Fits body
  | .serverKnown id name addr => _root_.Fits id ∧ _root_.Fits name ∧ _root_.Fits addr
  | .providerError _ _ body => _root_.Fits body
  | .status _ body => _root_.Fits body
  | .invalid what => _root_.Fits what
  | .ignored why => _root_.Fits why
  | .cloudInit text => _root_.Fits text
  | .storageBox _ _ body => _root_.Fits body
  | .spacesKey _ _ body => _root_.Fits body
  | .relay _ body => _root_.Fits body
  | _ => True

theorem le16_u16 (n : UInt16) : le16 n.toUInt8 (n >>> 8).toUInt8 = n := by
  apply UInt16.toNat_inj.mp
  have h := n.toNat_lt
  simp [le16, UInt16.toNat_add, UInt16.toNat_mul, UInt16.toNat_shiftRight, Nat.shiftRight_eq_div_pow]
  omega

theorem le32_u32 (n : UInt32) :
    le32 n.toUInt8 (n >>> 8).toUInt8 (n >>> 16).toUInt8 (n >>> 24).toUInt8 = n := by
  apply UInt32.toNat_inj.mp
  have h := n.toNat_lt
  simp [le32, UInt32.toNat_add, UInt32.toNat_mul, UInt32.toNat_shiftRight, Nat.shiftRight_eq_div_pow]
  omega

@[simp] theorem getU16_u16le (n : UInt16) (rest : Bytes) : getU16 (u16le n ++ rest) = some (n, rest) := by
  simp [getU16, u16le, le16_u16]

@[simp] theorem getU32_u32le (n : UInt32) (rest : Bytes) : getU32 (u32le n ++ rest) = some (n, rest) := by
  simp [getU32, u32le, le32_u32]

theorem len32Aux_eq {α : Type} (xs : List α) (n : UInt32) :
    len32Aux xs n = n + UInt32.ofNat xs.length := by
  induction xs generalizing n with
  | nil => simp [len32Aux]
  | cons x xs ih =>
    simp only [len32Aux, ih, List.length_cons]
    apply UInt32.toNat_inj.mp
    simp [UInt32.toNat_add, UInt32.toNat_ofNat]
    omega

theorem len32_eq {α : Type} (xs : List α) : len32 xs = UInt32.ofNat xs.length := by
  simp [len32, len32Aux_eq]

theorem len32_toNat {α : Type} (xs : List α) (h : xs.length < 4294967296) :
    (len32 xs).toNat = xs.length := by
  simp [len32_eq]
  omega

theorem takeAux_eq (xs rest acc : Bytes) (h : xs.length < 4294967296) :
    takeAux (UInt32.ofNat xs.length) (xs ++ rest) acc = some (acc.reverse ++ xs, rest) := by
  induction xs generalizing acc with
  | nil =>
    cases rest <;> simp [takeAux]
  | cons x xs ih =>
    simp only [List.length_cons] at h
    have hne : UInt32.ofNat (xs.length + 1) ≠ 0 := by
      intro h2
      have := congrArg UInt32.toNat h2
      simp [UInt32.toNat_ofNat] at this
      omega
    have hsub : UInt32.ofNat (xs.length + 1) - 1 = UInt32.ofNat xs.length := by
      apply UInt32.toNat_inj.mp
      simp
    simp only [List.length_cons, List.cons_append, takeAux, hne, ite_false, hsub]
    rw [ih (x :: acc) (by omega)]
    simp

@[simp] theorem getBytes_put (b rest : Bytes) (h : Fits b) :
    getBytes (putBytes b ++ rest) = some (b, rest) := by
  simp only [getBytes, putBytes, Lst.append_eq, List.append_assoc, getU32_u32le, len32_eq]
  rw [takeAux_eq b rest [] h]
  simp

theorem getBytes_put' (b : Bytes) (h : Fits b) : getBytes (putBytes b) = some (b, []) := by
  simpa using getBytes_put b [] h

/-! Not `rfl` lemmas on purpose: `simp` then rewrites with them instead of asking the kernel
to reduce (see `bindOpt`). -/

@[simp] theorem bindOpt_some {α β : Type} (a : α) (f : α → Option β) :
    bindOpt (some a) f = f a := by
  unfold bindOpt; exact Eq.refl _

@[simp] theorem atEnd_nil {α : Type} (x : α) : atEnd x [] = some x := by
  unfold atEnd; exact Eq.refl _

@[simp] theorem getU8_cons (c : UInt8) (rest : Bytes) : getU8 (c :: rest) = some (c, rest) := by
  unfold getU8; exact Eq.refl _

theorem decodeHeaders_eq (hs : List (Bytes × Bytes)) (rest : Bytes)
    (h : ∀ x ∈ hs, Fits x.1 ∧ Fits x.2) :
    decodeHeaders hs.length (encodeHeaders hs ++ rest) = some (hs, rest) := by
  induction hs with
  | nil => simp only [List.length_nil, encodeHeaders, List.nil_append, decodeHeaders]
  | cons nv hs ih =>
    obtain ⟨n, v⟩ := nv
    have hn := h (n, v) (by simp)
    have ht : ∀ x ∈ hs, Fits x.1 ∧ Fits x.2 := fun x hx => h x (by simp [hx])
    simp only [List.length_cons, encodeHeaders, Lst.append_eq, List.append_assoc, decodeHeaders,
      getBytes_put _ _ hn.1, getBytes_put _ _ hn.2, bindOpt_some, ih ht]

@[simp] theorem methodOf_code (m : Method) : methodOf m.code = some m := by
  cases m <;> simp only [Method.code, methodOf] <;> decide

theorem decodeRendered_eq (r : Rendered) (rest : Bytes) (hu : Fits r.url) (hb : Fits r.body)
    (hn : r.headers.length < 4294967296) (hh : ∀ h ∈ r.headers, Fits h.1 ∧ Fits h.2) :
    decodeRendered (encodeRendered r ++ rest) = some (r, rest) := by
  simp only [encodeRendered, Lst.append_eq, List.append_assoc, List.cons_append, decodeRendered,
    getU32_u32le, bindOpt_some, getU8_cons, methodOf_code, getBytes_put _ _ hu,
    len32_toNat _ hn, decodeHeaders_eq _ _ hh, getBytes_put _ _ hb]

/-! Which fields decoder each kind selects. By `simp`: `rfl` here makes Lean decide the
`UInt8` comparisons by unfolding, which takes minutes. -/

@[simp] theorem decodeItem_1 (b : Bytes) : decodeItem (1 :: b) = requestFields b := by
  simp [decodeItem, itemFields]

@[simp] theorem decodeItem_2 (b : Bytes) : decodeItem (2 :: b) = withRest .tokenOk b := by
  simp [decodeItem, itemFields]

@[simp] theorem decodeItem_3 (b : Bytes) : decodeItem (3 :: b) = tokenRejectedFields b := by
  simp [decodeItem, itemFields]

@[simp] theorem decodeItem_4 (b : Bytes) : decodeItem (4 :: b) = catalogFields b := by
  simp [decodeItem, itemFields]

@[simp] theorem decodeItem_5 (b : Bytes) : decodeItem (5 :: b) = serverKnownFields b := by
  simp [decodeItem, itemFields]

@[simp] theorem decodeItem_6 (b : Bytes) : decodeItem (6 :: b) = providerErrorFields b := by
  simp [decodeItem, itemFields]

@[simp] theorem decodeItem_7 (b : Bytes) : decodeItem (7 :: b) = statusFields b := by
  simp [decodeItem, itemFields]

@[simp] theorem decodeItem_8 (b : Bytes) : decodeItem (8 :: b) = withRest .deleted b := by
  simp [decodeItem, itemFields]

@[simp] theorem decodeItem_9 (b : Bytes) : decodeItem (9 :: b) = invalidFields b := by
  simp [decodeItem, itemFields]

@[simp] theorem decodeItem_10 (b : Bytes) : decodeItem (10 :: b) = ignoredFields b := by
  simp [decodeItem, itemFields]

@[simp] theorem decodeItem_11 (b : Bytes) : decodeItem (11 :: b) = withRest .answersAccepted b := by
  simp [decodeItem, itemFields]

@[simp] theorem decodeItem_12 (b : Bytes) : decodeItem (12 :: b) = cloudInitFields b := by
  simp [decodeItem, itemFields]

@[simp] theorem decodeItem_13 (b : Bytes) : decodeItem (13 :: b) = postedFields b := by
  simp [decodeItem, itemFields]

@[simp] theorem decodeItem_14 (b : Bytes) : decodeItem (14 :: b) = withRest .serverStopped b := by
  simp [decodeItem, itemFields]

@[simp] theorem decodeItem_15 (b : Bytes) : decodeItem (15 :: b) = storageBoxFields b := by
  simp [decodeItem, itemFields]

@[simp] theorem decodeItem_16 (b : Bytes) : decodeItem (16 :: b) = spacesKeyFields b := by
  simp [decodeItem, itemFields]

@[simp] theorem decodeItem_17 (b : Bytes) : decodeItem (17 :: b) = keyCheckedFields b := by
  simp [decodeItem, itemFields]

@[simp] theorem decodeItem_18 (b : Bytes) : decodeItem (18 :: b) = relayFields b := by
  simp [decodeItem, itemFields]

theorem decodeItem_eq (x : Item) (rest : Bytes) (h : x.Fits) :
    decodeItem (encodeItem x ++ rest) = some (x, rest) := by
  cases x with
  | request r =>
    obtain ⟨hu, hb, hn, hh⟩ := h
    simp only [encodeItem, List.cons_append, decodeItem_1, requestFields,
      decodeRendered_eq r rest hu hb hn hh, bindOpt_some]
  | tokenOk => simp only [encodeItem, List.cons_append, List.nil_append, decodeItem_2, withRest]
  | tokenRejected st =>
    simp only [encodeItem, List.cons_append, decodeItem_3, tokenRejectedFields, getU16_u16le,
      bindOpt_some]
  | catalog part body =>
    simp only [encodeItem, List.cons_append, decodeItem_4, catalogFields, getU8_cons,
      getBytes_put _ _ h, bindOpt_some]
  | serverKnown id name addr =>
    obtain ⟨h1, h2, h3⟩ := h
    simp only [encodeItem, Lst.append_eq, List.cons_append, List.append_assoc, decodeItem_5,
      serverKnownFields, getBytes_put _ _ h1, getBytes_put _ _ h2, getBytes_put _ _ h3,
      bindOpt_some]
  | providerError op st body =>
    simp only [encodeItem, Lst.append_eq, List.cons_append, List.append_assoc, decodeItem_6,
      providerErrorFields, getU8_cons, getU16_u16le, getBytes_put _ _ h, bindOpt_some]
  | status st body =>
    simp only [encodeItem, Lst.append_eq, List.cons_append, List.append_assoc, decodeItem_7,
      statusFields, getU16_u16le, getBytes_put _ _ h, bindOpt_some]
  | deleted => simp only [encodeItem, List.cons_append, List.nil_append, decodeItem_8, withRest]
  | invalid what =>
    simp only [encodeItem, List.cons_append, decodeItem_9, invalidFields, getBytes_put _ _ h,
      bindOpt_some]
  | ignored why =>
    simp only [encodeItem, List.cons_append, decodeItem_10, ignoredFields, getBytes_put _ _ h,
      bindOpt_some]
  | answersAccepted =>
    simp only [encodeItem, List.cons_append, List.nil_append, decodeItem_11, withRest]
  | cloudInit text =>
    simp only [encodeItem, List.cons_append, decodeItem_12, cloudInitFields, getBytes_put _ _ h,
      bindOpt_some]
  | posted op st =>
    simp only [encodeItem, List.cons_append, decodeItem_13, postedFields, getU8_cons,
      getU16_u16le, bindOpt_some]
  | serverStopped =>
    simp only [encodeItem, List.cons_append, List.nil_append, decodeItem_14, withRest]
  | storageBox op st body =>
    simp only [encodeItem, Lst.append_eq, List.cons_append, List.append_assoc, decodeItem_15,
      storageBoxFields, getU8_cons, getU16_u16le, getBytes_put _ _ h, bindOpt_some]
  | spacesKey op st body =>
    simp only [encodeItem, Lst.append_eq, List.cons_append, List.append_assoc, decodeItem_16,
      spacesKeyFields, getU8_cons, getU16_u16le, getBytes_put _ _ h, bindOpt_some]
  | keyChecked k st =>
    simp only [encodeItem, List.cons_append, decodeItem_17, keyCheckedFields, getU8_cons,
      getU16_u16le, bindOpt_some]
  | relay st body =>
    simp only [encodeItem, Lst.append_eq, List.cons_append, List.append_assoc, decodeItem_18,
      relayFields, getU16_u16le, getBytes_put _ _ h, bindOpt_some]

theorem decodeItems_eq (xs : List Item) (rest : Bytes) (h : ∀ x ∈ xs, x.Fits) :
    decodeItems xs.length (encodeItems xs ++ rest) = some (xs, rest) := by
  induction xs with
  | nil => simp only [List.length_nil, encodeItems, List.nil_append, decodeItems]
  | cons x xs ih =>
    simp only [List.length_cons, encodeItems, Lst.append_eq, List.append_assoc, decodeItems,
      decodeItem_eq x _ (h x (by simp)), bindOpt_some, ih (fun y hy => h y (by simp [hy]))]

/-- `decodeOutput` reads back exactly the items `encodeOutput` wrote, when every length fits
its `u32`. -/
theorem output_roundtrip (xs : List Item) (hn : xs.length < 4294967296) (h : ∀ x ∈ xs, x.Fits) :
    decodeOutput (encodeOutput xs) = some xs := by
  have := decodeItems_eq xs [] h
  rw [List.append_nil] at this
  simp only [decodeOutput, encodeOutput, Lst.append_eq, getU32_u32le, bindOpt_some,
    len32_toNat _ hn, this, atEnd_nil]
