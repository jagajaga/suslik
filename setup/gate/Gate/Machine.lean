-- SPDX-License-Identifier: AGPL-3.0-only
import Gate.Check

/-!
# The gate's state machine

`step s e` is everything the page can make the gate do: it takes the state and one event (a
click, a typed value, a timer tick, the answer to an earlier request) and returns the new state,
the requests to send and notes for the page. The state never holds a secret value: it records
which secrets the user has given (`haveSecret`), and requests name them as `Part.secret`, filled
in from `Secrets` only when a request leaves the gate (`render`).

Each event has its own small function (`onCreate`, `onTick`, …) and `step` only dispatches,
so that proofs about `step` go by cases on the event.

Rules, each with tests in `GateTests/Machine.lean`:
* the mode (cloud at one provider, or Linux) is chosen once;
* a create is sent at most once (`createIssued`), and only with every answer passing contract
  §1, a valid release, the secrets it needs (cloud token, setup code, the AI key `AI_PROVIDER`
  names, the fetch token for a pre-release) and valid slugs and name; a provider's 4xx means no
  server was made, and allows another;
* the server's address comes only from the provider's response to a pending create, get or
  find (`Provider.parseFor`), or from the user's typed address in Linux mode; every change of
  it hides it again (`serverShown := false`) and is announced (`serverKnown`);
* nothing is sent to the server until the page reports it has shown the address
  (`serverShown ip`, accepted only for the current server's address); status polls alternate between the sslip.io and nip.io names until one
  answers 200, 403 or 410, then keep that one;
* the server's name carries the install's name prefix (`<prefix>-<dashed-ip>.sslip.io`): in the
  cloud the `SUSLIK_NAME_PREFIX` answer the create (or the cloud-init) sent, which a create
  requires; in Linux mode the one in the typed address, or for a bare IP address that answer
  (the cloud-init made for another provider). It is fixed when the server is set;
* a lost create response (`netError`) is followed by a lookup by name, never a second create;
* in the cloud, until a status request has been answered, each tick also asks the provider for
  the server (`getServer`, one at a time): a server whose setup stopped before it could report
  switches itself off, and the answer that says so becomes `serverStopped`;
* in Linux mode (Other provider), `renderCloudInit` returns the cloud-init a create would send,
  under the same conditions less the cloud token, as a note to the page; it sends nothing;
* backups (`Gate.Backup`): at Hetzner one Storage Box is made at most (`boxIssued`, as for the
  server), with the page's password and the server's ssh key; at DigitalOcean one Spaces key
  (`spacesKeyIssued`). A box is read or deleted, and a Spaces key deleted, only by the id the
  gate read from the provider's answer to its own create (`boxId`, `spacesKeyId`). Every answer
  goes back to the page as a note (`storageBox`, `spacesKey`).
* key checks (`Gate.Check`): in any mode, a key the user gave may be checked at its own service,
  one check pending per service; only the HTTP status comes back (`keyChecked`);
* the relay (`Gate.Check`): in Linux mode while no server is set, the page may poll the ntfy.sh
  topic it made up (32 `[0-9a-f]`), one poll pending at a time, with no secret in the request;
  the answer comes back as it came, capped (`relay`). The gate takes nothing from it: the page
  checks the message and types the address in (`setLinuxServer`) like the user would.
-/

/-! ## State, events and notes -/

inductive Mode
  | none
  | cloud (p : Provider)
  | linux
  deriving DecidableEq

structure State where
  mode : Mode
  /-- The id of the next request. -/
  nextId : UInt32
  /-- Requests sent and not yet answered. -/
  pending : List (UInt32 × Op)
  /-- The public answers as given; checked whenever they are used (`answersReady`). -/
  answers : List (AnswerKey × Bytes)
  /-- The secrets the user has given. Their values are not here. -/
  haveSecret : List SecretKind
  release : Option Release
  createIssued : Bool
  server : Option ServerRef
  /-- The page has drawn `server`'s address (`data-testid="server-address"`). -/
  serverShown : Bool
  /-- The name the next status request goes to. -/
  serverDomain : ServerDomain
  /-- The install's name prefix in the server's name, set with the server (empty: none). -/
  serverPrefix : Bytes
  linuxAnswersSent : Bool
  /-- A pre-release build: the fetch token is needed (contract §6). -/
  prerelease : Bool
  /-- A status request was answered (200, 403 or 410), so `serverDomain` stays. -/
  domainKnown : Bool
  /-- Where each pending status request went. -/
  statusDomains : List (UInt32 × ServerDomain)
  /-- The name sent with the create, for finding the server after a lost response. -/
  createdName : Bytes
  /-- The server id a reloaded page asked to resume (`getServer`), until the provider describes it. -/
  resumeId : Option Bytes
  /-- The "More features" keys went to the server (`sendKeys`) and no failure came back. -/
  keysSent : Bool
  /-- The late round of the keys (`sendKeysLate`) went to the server and no failure came back. -/
  lateKeysSent : Bool
  /-- The new server's ssh public key for its Storage Box (`sshKeyOk`), as the page gave it. -/
  boxSshKey : Option Bytes
  /-- A Storage Box create was sent (a 4xx to it means no box, and allows another). -/
  boxIssued : Bool
  /-- The name sent with the box create, for finding the box after a lost response. -/
  boxName : Bytes
  /-- The box the gate made, by the provider's id: the only one it reads or deletes. -/
  boxId : Option Bytes
  /-- A Spaces key create was sent (a 4xx to it means no key, and allows another). -/
  spacesKeyIssued : Bool
  /-- The Spaces key the gate made, by its access key id: the only one it deletes. -/
  spacesKeyId : Option Bytes

def State.init : State where
  mode := .none
  nextId := 1
  pending := []
  answers := []
  haveSecret := []
  release := none
  createIssued := false
  server := none
  serverShown := false
  serverDomain := .sslip
  serverPrefix := []
  linuxAnswersSent := false
  prerelease := false
  domainKnown := false
  statusDomains := []
  createdName := []
  resumeId := none
  keysSent := false
  lateKeysSent := false
  boxSshKey := none
  boxIssued := false
  boxName := []
  boxId := none
  spacesKeyIssued := false
  spacesKeyId := none

inductive Event
  | chooseCloud (p : Provider)
  | chooseLinux
  /-- The user gave the secret `k`; the value goes to `Secrets`, not to `step`. -/
  | secretSet (k : SecretKind)
  | setAnswer (k : AnswerKey) (v : Bytes)
  | setRelease (r : Release) (prerelease : Bool)
  | checkToken
  | loadCatalog
  | create (region size name : Bytes)
  | tick
  | delete
  | setLinuxServer (text : Bytes)
  /-- A reloaded page resumes its server: the provider's id, or empty and the create's name. -/
  | resume (serverId name : Bytes)
  | sendLinuxAnswers
  /-- Other provider (Linux mode): the cloud-init to paste into the provider's create-server
  form, as `Note.cloudInit`. -/
  | renderCloudInit
  /-- The page has drawn the server's address `ip` (`data-testid="server-address"`); on the
  wire, the four octets in order. Ignored unless `ip` is the current server's address, so a
  late report for an earlier server cannot mark a new one as shown. -/
  | serverShown (ip : IPv4)
  | sendSigninCode
  | retry
  /-- The server asked for the "More features" keys (status `action` `keys`): send them, once. -/
  | sendKeys
  /-- The server asked for the keys a second time, late in the install (the person may have typed
  more meanwhile): send every one given by then, once. -/
  | sendKeysLate
  /-- The new server's ssh public key (from its status), for the Storage Box. Not a secret, and
  not an answer: it goes only into the box create. -/
  | setBoxSshKey (key : Bytes)
  /-- Hetzner: make the Storage Box, once. -/
  | createStorageBox (name location : Bytes)
  /-- Hetzner: read the gate's own box (`id` must be it); with `id` empty and no id known after a
  lost or failed create answer, look it up by the create's name. -/
  | getStorageBox (id : Bytes)
  /-- Hetzner: delete the gate's own box (`id` must be it). -/
  | deleteStorageBox (id : Bytes)
  /-- DigitalOcean: make a full-access Spaces key, once. -/
  | createSpacesKey (name : Bytes)
  /-- DigitalOcean: delete the Spaces key the gate made. -/
  | deleteSpacesKey
  /-- Check the key `k` the user gave at its own service (`SecretKind.checkedAt`). -/
  | checkKey (k : SecretKind)
  /-- Linux, no server yet: poll the relay topic `topic` for the address the machine reported. -/
  | pollRelay (topic : Bytes)
  | response (id : UInt32) (status : UInt16) (body : Bytes)
  | netError (id : UInt32)

inductive Note
  | tokenOk
  | tokenRejected (status : UInt16)
  | catalog (part : Op) (body : Bytes)
  | serverKnown (s : ServerRef)
  /-- A provider (or, for `linuxAnswers`, the server) refused; status 0: no answer. -/
  | providerError (op : Op) (status : UInt16) (body : Bytes)
  /-- The answer to a status request; status 0: no answer. -/
  | status (http : UInt16) (body : Bytes)
  | deleted
  | invalid (what : Bytes)
  | ignored (why : Bytes)
  | answersAccepted
  /-- The answer to a `signinCode` or `retry` request; status 0: no answer. -/
  | posted (op : Op) (http : UInt16)
  /-- The cloud-init for a server made at another provider (`renderCloudInit`), as parts:
  `step` never sees a secret, so the wire fills them in for the page (`Gate.Wire`). It is
  returned to the page only, never sent (`cloud_init_note_local`). -/
  | cloudInit (ps : List Part)
  /-- The provider says the server is switched off: its cloud-init does that when setup stops
  before the server can report (`cloudConfig`), so the page shows the failure at once. -/
  | serverStopped
  /-- The answer to a Storage Box call (`createBox`, `getBox`, `findBox`, `deleteBox`); status 0:
  no answer. The page reads the box's status, user and host from it. -/
  | storageBox (op : Op) (http : UInt16) (body : Bytes)
  /-- The answer to a Spaces key call; status 0: no answer. A create's holds the new key's access
  and secret key, for the page to give to the server. -/
  | spacesKey (op : Op) (http : UInt16) (body : Bytes)
  /-- The answer to a check of the key `k`: the HTTP status only, never the body; 0: no answer. -/
  | keyChecked (k : SecretKind) (http : UInt16)
  /-- The relay's answer, at most `relayCap` bytes of it; status 0: no answer. The page checks
  the message; the gate takes nothing from it. -/
  | relay (http : UInt16) (body : Bytes)

abbrev Out := State × List Request × List Note

def ignore (s : State) (why : Bytes) : Out := (s, [], [.ignored why])
def refuse (s : State) (what : Bytes) : Out := (s, [], [.invalid what])

/-! ## Small helpers -/

def hasKind (k : SecretKind) : List SecretKind → Bool
  | [] => false
  | k' :: rest => if k = k' then true else hasKind k rest

def hasAll (ks owned : List SecretKind) : Bool :=
  match ks with
  | [] => true
  | k :: rest => hasKind k owned && hasAll rest owned

def State.has (s : State) (k : SecretKind) : Bool := hasKind k s.haveSecret

def lookupOp (id : UInt32) : List (UInt32 × Op) → Option Op
  | [] => none
  | (i, op) :: rest => if i = id then some op else lookupOp id rest

def lookupDomain (id : UInt32) : List (UInt32 × ServerDomain) → Option ServerDomain
  | [] => none
  | (i, d) :: rest => if i = id then some d else lookupDomain id rest

def dropId {α : Type} (id : UInt32) : List (UInt32 × α) → List (UInt32 × α)
  | [] => []
  | (i, x) :: rest => if i = id then dropId id rest else (i, x) :: dropId id rest

def opPending (op : Op) : List (UInt32 × Op) → Bool
  | [] => false
  | (_, o) :: rest => if o = op then true else opPending op rest

def dropAnswer (k : AnswerKey) : List (AnswerKey × Bytes) → List (AnswerKey × Bytes)
  | [] => []
  | (k', v) :: rest => if k = k' then dropAnswer k rest else (k', v) :: dropAnswer k rest

def isOk (st : UInt16) : Bool := 200 ≤ st && st < 300

def ServerDomain.twin : ServerDomain → ServerDomain
  | .sslip => .nip
  | .nip => .sslip

/-! ## The answers (contract §1) -/

/-- An IANA time zone name: `[-A-Za-z0-9_+/]{1,64}`. -/
def tzOk (v : Bytes) : Bool :=
  match v with
  | [] => false
  | _ :: _ =>
    lenLe 64 v && allBytes (fun c => isUpper c || isLower c || isDigit c
      || c = 95 || c = 43 || c = 47 || c = 45) v

def aiProviderOk (v : Bytes) : Bool :=
  Bytes.beq v b!"anthropic-key" || Bytes.beq v b!"openai-key"
    || Bytes.beq v b!"claude-subscription" || Bytes.beq v b!"chatgpt-subscription"

/-- Empty, or `[1-9][0-9]{0,6}`. -/
def limitOk : Bytes → Bool
  | [] => true
  | c :: rest => 49 ≤ c && c ≤ 57 && lenLe 6 rest && allBytes isDigit rest

/-- The digits of a whole number `[1-9][0-9]{0,max}`. -/
def wholeOk (max : Nat) : Bytes → Bool
  | [] => false
  | c :: rest => 49 ≤ c && c ≤ 57 && lenLe max rest && allBytes isDigit rest

/-- Splits `v` at its first `b`: the part before and the part after. -/
def splitAt (b : UInt8) : Bytes → Option (Bytes × Bytes)
  | [] => none
  | c :: rest =>
    if c = b then some ([], rest)
    else match splitAt b rest with
      | some (x, y) => some (c :: x, y)
      | none => none

/-- `MEMORY_IMPORT_CAP` (contract §1): empty, dollars `[1-9][0-9]{0,5}/(day|month)`, or a share of the
week `[1-9][0-9]?%`. -/
def importCapDollars (v : Bytes) : Bool :=
  match splitAt 47 v with
  | some (n, per) => wholeOk 5 n && (Bytes.beq per b!"day" || Bytes.beq per b!"month")
  | none => false

def importCapShare (v : Bytes) : Bool :=
  match splitAt 37 v with
  | some (n, rest) => wholeOk 1 n && Bytes.beq rest []
  | none => false

def importCapOk (v : Bytes) : Bool :=
  Bytes.beq v [] || importCapDollars v || importCapShare v

def isOriginHostByte (c : UInt8) : Bool := isLower c || isDigit c || c = 46 || c = 45

/-- The rest of `[a-z0-9.-]+(:[0-9]+)?` after its first byte. -/
def hostPortRest : Bytes → Bool
  | [] => true
  | c :: rest =>
    if c = 58 then
      match rest with
      | [] => false
      | _ :: _ => allBytes isDigit rest
    else isOriginHostByte c && hostPortRest rest

/-- `^https://[a-z0-9.-]+(:[0-9]+)?$`. -/
def originOk (v : Bytes) : Bool :=
  match Bytes.stripPrefix b!"https://" v with
  | some (c :: rest) => isOriginHostByte c && hostPortRest rest
  | _ => false

/-- An install's name prefix: `[a-z0-9]{4,16}`. -/
def namePrefixOk (v : Bytes) : Bool :=
  lenLe 16 v && !lenLe 3 v && allBytes isPrefixByte v

/-- Whether `v` may be sent as the answer `k`: the installer's characters (`answerValueOk`) and
contract §1's pattern for the key. `OWNER_NAME` may not be empty. -/
def answerOk (k : AnswerKey) (v : Bytes) : Bool :=
  answerValueOk k v &&
    match k with
    | .ownerName => !(Bytes.beq v [])
    | .ownerTz => tzOk v
    | .aiProvider => aiProviderOk v
    | .monthlyLimit => limitOk v
    | .setupPageOrigin => originOk v
    | .setupKeys => Bytes.beq v b!"yes"
    | .importCap => importCapOk v
    | .namePrefix => namePrefixOk v

def allAnswersOk : List (AnswerKey × Bytes) → Bool
  | [] => true
  | (k, v) :: rest => answerOk k v && allAnswersOk rest

def present (k : AnswerKey) (pub : List (AnswerKey × Bytes)) : Bool :=
  match lookupAnswer k pub with
  | some _ => true
  | none => false

/-- The AI secrets `AI_PROVIDER` needs (R4): `anthropicKey` for `anthropic-key`, `openaiKey`
for `openai-key`, none for the subscriptions. -/
def aiSecretsOk (s : State) : Bool :=
  match lookupAnswer .aiProvider s.answers with
  | some prov => hasAll (aiKeys (some prov) false) s.haveSecret
  | none => false

/-- `AI_MONTHLY_LIMIT_USD` is the limit set at a key provider (contract §1: key providers
only), so with a subscription it is absent or empty. -/
def limitFitsProvider (pub : List (AnswerKey × Bytes)) : Bool :=
  match lookupAnswer .monthlyLimit pub with
  | some (_ :: _) =>
    match lookupAnswer .aiProvider pub with
    | some prov => Bytes.beq prov b!"anthropic-key" || Bytes.beq prov b!"openai-key"
    | none => false
  | _ => true

/-- `SETUP_KEYS` is given whenever a "More features" key is (the server asks for the keys only
then); it may also be given with none yet, as keys may be typed during the install. -/
def setupKeysFit (s : State) : Bool :=
  if present .setupKeys s.answers then true else !anyFeature s.haveSecret
/-- `MEMORY_IMPORT_CAP` fits `AI_PROVIDER` (contract §1): dollars with a key provider, a share of the
week with Claude's subscription; empty with any. -/
def importCapFitsProvider (pub : List (AnswerKey × Bytes)) : Bool :=
  match lookupAnswer .importCap pub with
  | some v@(_ :: _) =>
    match lookupAnswer .aiProvider pub with
    | some prov =>
      if importCapShare v then Bytes.beq prov b!"claude-subscription"
      else Bytes.beq prov b!"anthropic-key" || Bytes.beq prov b!"openai-key"
    | none => false
  | _ => true

/-- Every answer given passes contract §1, the required ones are there, and so are the AI
secrets they name. -/
def answersReady (s : State) : Bool :=
  allAnswersOk s.answers && present .ownerName s.answers && present .ownerTz s.answers
    && present .aiProvider s.answers && aiSecretsOk s && limitFitsProvider s.answers
    && setupKeysFit s
    && importCapFitsProvider s.answers

/-! ## Sending -/

/-- Sends a provider call: a new id, recorded as pending. -/
def sendProvider (s : State) (p : Provider) (c : Call) : Out :=
  if c.ok then
    let id := s.nextId
    ({ s with nextId := id + 1, pending := (id, c.op) :: s.pending }, [p.request id c], [])
  else refuse s b!"request"

/-- The server's address, when the page has shown it and the setup code is there. -/
def shownIp (s : State) : Option IPv4 :=
  if s.serverShown && s.has .setupCode then
    match s.server with
    | some srv => srv.ip
    | none => none
  else none

/-- Sends a call to the shown server at `serverDomain`. -/
def sendServer (s : State) (ip : IPv4) (c : ServerCall) : State × List Request :=
  let id := s.nextId
  ({ s with nextId := id + 1, pending := (id, c.op) :: s.pending },
    [serverRequest s.serverPrefix ip s.serverDomain id c])

/-- The `SUSLIK_NAME_PREFIX` answer, when it is a valid one. -/
def answerPrefix (s : State) : Option Bytes :=
  match lookupAnswer .namePrefix s.answers with
  | some v => if namePrefixOk v then some v else none
  | none => none

def hasPrefix (s : State) : Bool :=
  match answerPrefix s with
  | some _ => true
  | none => false

/-- Replaces the server and its name prefix. A change of the server hides the address again
and is announced; a new name (another address or prefix) starts the status polls over at
`domain`. The same server under another prefix keeps its address on screen (the page shows the
IP address, which has not changed). -/
def setServer (s : State) (srv : ServerRef) (pre : Bytes) (domain : ServerDomain) : State × List Note :=
  if optServerBeq s.server (some srv) then
    if Bytes.beq s.serverPrefix pre then (s, [])
    else ({ s with serverPrefix := pre, serverDomain := domain, domainKnown := false }, [])
  else
    let sameIp := match s.server with
      | some old => optIpBeq old.ip srv.ip
      | none => false
    let sameName := sameIp && Bytes.beq s.serverPrefix pre
    ({ s with
        server := some srv
        serverPrefix := pre
        serverShown := false
        linuxAnswersSent := if sameIp then s.linuxAnswersSent else false
        serverDomain := if sameName then s.serverDomain else domain
        domainKnown := if sameName then s.domainKnown else false },
      [.serverKnown srv])

/-! ## Events -/

def onChooseCloud (s : State) (p : Provider) : Out :=
  match s.mode with
  | .none => ({ s with mode := .cloud p }, [], [])
  | _ => ignore s b!"mode already chosen"

def onChooseLinux (s : State) : Out :=
  match s.mode with
  | .none => ({ s with mode := .linux }, [], [])
  | _ => ignore s b!"mode already chosen"

def onSecretSet (s : State) (k : SecretKind) : Out :=
  if s.has k then (s, [], []) else ({ s with haveSecret := k :: s.haveSecret }, [], [])

/-- Stores the answer; a value contract §1 refuses is stored too (so that a create cannot use an
older, valid one the user has since replaced) and reported `invalid`; `answersReady` keeps it
from being sent. -/
def onSetAnswer (s : State) (k : AnswerKey) (v : Bytes) : Out :=
  -- changed answers may go to the server once more (`sendLinuxAnswers`)
  let s' := { s with answers := (k, v) :: dropAnswer k s.answers, linuxAnswersSent := false }
  if answerOk k v then (s', [], []) else (s', [], [.invalid k.name])

/-- Stores the release; one `releaseOk` refuses is stored and reported, and blocks a create. -/
def onSetRelease (s : State) (r : Release) (pre : Bool) : Out :=
  let s' := { s with release := some r, prerelease := pre }
  if releaseOk r then (s', [], []) else (s', [], [.invalid b!"release"])

def onCheckToken (s : State) : Out :=
  match s.mode with
  | .cloud p => if s.has .cloudToken then sendProvider s p .checkToken else refuse s b!"cloud token"
  | _ => ignore s b!"not in cloud mode"

def onLoadCatalog (s : State) : Out :=
  match s.mode with
  | .cloud p =>
    if s.has .cloudToken then
      let (s1, r1, n1) := sendProvider s p .catalogA
      let (s2, r2, n2) := sendProvider s1 p .catalogB
      (s2, Lst.append r1 r2, Lst.append n1 n2)
    else refuse s b!"cloud token"
  | _ => ignore s b!"not in cloud mode"

/-- What keeps a create from being sent, if anything. -/
def createProblem (s : State) (region size name : Bytes) : Option Bytes :=
  if !s.has .cloudToken then some b!"cloud token"
  else if !s.has .setupCode then some b!"setup code"
  else if s.prerelease && !s.has .fetchToken then some b!"fetch token"
  else if !answersReady s then some b!"answers"
  else if !(hasPrefix s) then some b!"name prefix"
  else if !slugOk region then some b!"region"
  else if !slugOk size then some b!"size"
  else if !serverNameOk name then some b!"name"
  else
    match s.release with
    | some r => if releaseOk r then none else some b!"release"
    | none => some b!"release"

/-- The cloud-init for a create: the answers file (AI keys as `AI_PROVIDER` says, the OpenAI
key when given, the fetch token in a pre-release) and the release's `setup.sh`. The pre-release
flag decides both the fetch token in the answers and the token on `curl`. -/
def userData (s : State) (r : Release) : List Part :=
  cloudConfig (answersFile s.answers (s.has .openaiKey) s.prerelease) r s.prerelease

def onCreate (s : State) (region size name : Bytes) : Out :=
  match s.mode with
  | .cloud p =>
    if s.createIssued then ignore s b!"create already sent"
    else
      match createProblem s region size name, s.release with
      | none, some r =>
        let c := Call.create ⟨name, region, size, userData s r⟩
        if c.ok then
          sendProvider { s with createIssued := true, createdName := name, resumeId := none } p c
        else refuse s b!"request"
      | some what, _ => refuse s what
      | none, none => refuse s b!"release"
  | _ => ignore s b!"not in cloud mode"

/-- What keeps the cloud-init for a server made elsewhere from being shown, if anything: what a
create needs but the cloud token, region, size and name. -/
def cloudInitProblem (s : State) : Option Bytes :=
  if !s.has .setupCode then some b!"setup code"
  else if s.prerelease && !s.has .fetchToken then some b!"fetch token"
  else if !answersReady s then some b!"answers"
  else if !(hasPrefix s) then some b!"name prefix"
  else
    match s.release with
    | some r => if releaseOk r then none else some b!"release"
    | none => some b!"release"

/-- Other provider: the cloud-init a create would send (`userData`), returned to the page so the
user can paste it into the provider's form. Nothing is sent and the state does not change. -/
def onRenderCloudInit (s : State) : Out :=
  match s.mode with
  | .linux =>
    match cloudInitProblem s, s.release with
    | none, some r => (s, [], [.cloudInit (userData s r)])
    | some what, _ => refuse s what
    | none, none => refuse s b!"release"
  | _ => ignore s b!"not in linux mode"

/-- The provider polls of a tick: the server's details while it has no address, or (no server
yet) the server a reloaded page resumes, or the one a lost create made. One at a time. -/
def pollProvider (s : State) (p : Provider) : Out :=
  match s.server with
  | some srv =>
    match srv.ip with
    | none => if opPending .getServer s.pending then (s, [], []) else sendProvider s p (.getServer srv.id)
    | some _ => (s, [], [])
  | none =>
    match s.resumeId with
    | some id => if opPending .getServer s.pending then (s, [], []) else sendProvider s p (.getServer id)
    | none =>
      if s.createIssued && !(Bytes.beq s.createdName []) && !opPending .create s.pending
          && !opPending .findServer s.pending then
        sendProvider s p (.findServer s.createdName)
      else (s, [], [])

/-- A status request to the shown server; until a status answer settles the name, the next one
goes to the twin. -/
def pollStatus (s : State) (ip : IPv4) : Out :=
  let (s1, rs) := sendServer s ip .status
  ({ s1 with
      statusDomains := (s.nextId, s.serverDomain) :: s.statusDomains
      serverDomain := if s.domainKnown then s.serverDomain else s.serverDomain.twin }, rs, [])

/-- In the cloud, until a status request has been answered: the server's state at the provider,
one request at a time. A setup that stops before the server can answer switches the server off
(`cloudConfig`), and only the provider can say so (`serverStopped`). -/
def pollPower (s : State) (p : Provider) : Out :=
  match s.server with
  | some srv =>
    if s.domainKnown || opPending .getServer s.pending || !serverIdOk srv.id then (s, [], [])
    else sendProvider s p (.getServer srv.id)
  | none => (s, [], [])

/-- A cloud tick with the address shown: the status, then the provider's view of the server. -/
def tickCloud (s : State) (ip : IPv4) (p : Provider) : Out :=
  let o1 := pollStatus s ip
  let o2 := pollPower o1.1 p
  (o2.1, Lst.append o1.2.1 o2.2.1, Lst.append o1.2.2 o2.2.2)

def onTick (s : State) : Out :=
  match shownIp s with
  | some ip =>
    match s.mode with
    | .cloud p => tickCloud s ip p
    | _ => pollStatus s ip
  | none =>
    match s.mode with
    | .cloud p => pollProvider s p
    | _ => (s, [], [])

def onDelete (s : State) : Out :=
  match s.mode with
  | .cloud p =>
    match s.server with
    | some srv => sendProvider s p (.delete srv.id)
    | none => ignore s b!"no server"
  | _ => ignore s b!"not in cloud mode"

/-- `a-b-c-d` → `a.b.c.d`, refusing dots. -/
def undash : Bytes → Option Bytes
  | [] => some []
  | c :: rest =>
    if c = 46 then none
    else
      match undash rest with
      | some r => some ((if c = 45 then 46 else c) :: r)
      | none => none

/-- `a-b-c-d` as an address. -/
def dashedIp (l : Bytes) : Option IPv4 :=
  match undash l with
  | some dotted => IPv4.parse dotted
  | none => none

/-- Splits at the first `-`: what is before it (`acc`, reversed) and what is after. -/
def splitDash : Bytes → Bytes → Option (Bytes × Bytes)
  | _, [] => none
  | acc, c :: rest => if c = 45 then some (Lst.rev acc, rest) else splitDash (c :: acc) rest

/-- A server name's first label: `a-b-c-d` (no prefix) or `<prefix>-a-b-c-d`. -/
def parseServerLabel (l : Bytes) : Option (Bytes × IPv4) :=
  match dashedIp l with
  | some ip => some ([], ip)
  | none =>
    match splitDash [] l with
    | some (pre, rest) =>
      if namePrefixOk pre then
        match dashedIp rest with
        | some ip => some (pre, ip)
        | none => none
      else none
    | none => none

/-- The address the user typed: `a.b.c.d` (no prefix in it: `none`), or
`https://<prefix>-a-b-c-d.sslip.io` / `.nip.io`, the prefix optional, with an optional trailing
`/`, surrounding whitespace allowed. -/
def parseLinuxServer (text : Bytes) : Option (Option Bytes × IPv4 × ServerDomain) :=
  let t := strip text
  match Bytes.stripPrefix b!"https://" t with
  | none =>
    match IPv4.parse t with
    | some ip => some (none, ip, .sslip)
    | none => none
  | some rest =>
    let host := match Bytes.stripSuffix b!"/" rest with
      | some h => h
      | none => rest
    let label (d : ServerDomain) : Option (Bytes × IPv4) :=
      match Bytes.stripSuffix (Lst.append b!"." (serverSuffix d)) host with
      | some l => parseServerLabel l
      | none => none
    match label .sslip with
    | some (pre, ip) => some (some pre, ip, .sslip)
    | none =>
      match label .nip with
      | some (pre, ip) => some (some pre, ip, .nip)
      | none => none

/-- The first of two prefixes that is there. -/
def orPrefix : Option Bytes → Option Bytes → Option Bytes
  | some p, _ => some p
  | none, q => q

/-- The typed address's prefix; for a bare IP address the `SUSLIK_NAME_PREFIX` answer (a server
made with the cloud-init for another provider), and without one the address is refused: the
server's name cannot be known. -/
def onSetLinuxServer (s : State) (text : Bytes) : Out :=
  match s.mode with
  | .linux =>
    match parseLinuxServer text with
    | some (typed, ip, d) =>
      if ip.isPublic then
        match orPrefix typed (answerPrefix s) with
        | some p =>
          let (s1, ns) := setServer s ⟨[], [], some ip⟩ p d
          (s1, [], ns)
        | none => refuse s b!"address"
      else refuse s b!"address"
    | none => refuse s b!"address"
  | _ => ignore s b!"not in linux mode"

/-- A reloaded page resumes the server it created, by the provider's id when it had one, else
by the name it sent with the create (the create's response may have been lost). The provider is
asked for it (`getServer` by id, else `findServer` by name; later ticks ask again until it is
found), the server is set only from that answer, and no create is sent from here on. -/
def onResume (s : State) (id name : Bytes) : Out :=
  match s.mode with
  | .cloud p =>
    if s.createIssued then ignore s b!"create already sent"
    else if !s.has .cloudToken then refuse s b!"cloud token"
    else if Bytes.beq id [] && Bytes.beq name [] then refuse s b!"server"
    else if !(Bytes.beq id []) && !serverIdOk id then refuse s b!"server id"
    else if !(Bytes.beq name []) && !serverNameOk name then refuse s b!"name"
    else if Bytes.beq id [] then
      sendProvider { s with createIssued := true, createdName := name, resumeId := none } p
        (.findServer name)
    else
      sendProvider { s with createIssued := true, createdName := name, resumeId := some id } p
        (.getServer id)
  | _ => ignore s b!"not in cloud mode"

/-- The answers, to the shown server, once (again after a failure or a changed answer): a Linux
server's, or a cloud server's that asks for them again after refusing the ones its cloud-init
carried (a refused API key), so the person can fix them without a new server. -/
def onSendLinuxAnswers (s : State) : Out :=
  match s.mode with
  | .none => ignore s b!"no mode chosen"
  | _ =>
    if s.linuxAnswersSent then ignore s b!"answers already sent"
    else if !answersReady s then refuse s b!"answers"
    else
      match shownIp s with
      | some ip =>
        let (s1, rs) := sendServer s ip (.answers (linuxAnswersFile s.answers (s.has .openaiKey)))
        ({ s1 with linuxAnswersSent := true }, rs, [])
      | none => ignore s b!"server not shown"

def onServerShown (s : State) (ip : IPv4) : Out :=
  match s.server with
  | some srv =>
    match srv.ip with
    | some cur =>
      if optIpBeq (some cur) (some ip) then ({ s with serverShown := true }, [], [])
      else ignore s b!"not the server's address"
    | none => ignore s b!"no address"
  | none => ignore s b!"no server"

def onSendSigninCode (s : State) : Out :=
  if !s.has .signinCode then refuse s b!"sign-in code"
  else
    match shownIp s with
    | some ip => let (s1, rs) := sendServer s ip .signin; (s1, rs, [])
    | none => ignore s b!"server not shown"

def onRetry (s : State) : Out :=
  match shownIp s with
  | some ip => let (s1, rs) := sendServer s ip .retry; (s1, rs, [])
  | none => ignore s b!"server not shown"

/-- The "More features" keys given so far, to the shown server only, once (again after a
failure). With none given the keys file is empty. -/
def onSendKeys (s : State) : Out :=
  if s.keysSent then ignore s b!"keys already sent"
  else
    match shownIp s with
    | some ip =>
      let (s1, rs) := sendServer s ip (.keys false (keysFile s.haveSecret))
      ({ s1 with keysSent := true }, rs, [])
    | none => ignore s b!"server not shown"

/-- The late round: every key given by now, to the shown server only, once (again after a
failure); the same request as the first round. -/
def onSendKeysLate (s : State) : Out :=
  if s.lateKeysSent then ignore s b!"keys already sent"
  else
    match shownIp s with
    | some ip =>
      let (s1, rs) := sendServer s ip (.keys true (keysFile s.haveSecret))
      ({ s1 with lateKeysSent := true }, rs, [])
    | none => ignore s b!"server not shown"

/-! ## Backups -/

/-- Sends a backup call: a new id, recorded as pending. -/
def sendBackup (s : State) (c : BackupCall) : Out :=
  if c.ok then
    let id := s.nextId
    ({ s with nextId := id + 1, pending := (id, c.op) :: s.pending }, [c.request id], [])
  else refuse s b!"request"

/-- Stores the server's ssh key for the box; one `sshKeyOk` refuses clears it and is reported. -/
def onSetBoxSshKey (s : State) (v : Bytes) : Out :=
  if sshKeyOk v then ({ s with boxSshKey := some v }, [], [])
  else ({ s with boxSshKey := none }, [], [.invalid b!"backup ssh key"])

/-- Hetzner: the Storage Box, once, with the page's password and the server's ssh key. -/
def onCreateStorageBox (s : State) (name location : Bytes) : Out :=
  match s.mode with
  | .cloud .hetzner =>
    if s.boxIssued then ignore s b!"storage box already created"
    else if !s.has .cloudToken then refuse s b!"cloud token"
    else if !s.has .boxPassword then refuse s b!"box password"
    else if !backupNameOk name then refuse s b!"name"
    else if !boxLocationOk location then refuse s b!"location"
    else
      match s.boxSshKey with
      | some key =>
        let c := BackupCall.createBox ⟨name, location, key⟩
        if c.ok then sendBackup { s with boxIssued := true, boxName := name, boxId := none } c
        else refuse s b!"request"
      | none => refuse s b!"backup ssh key"
  | _ => ignore s b!"not in cloud mode at hetzner"

/-- Hetzner: reads the gate's own box. With no id known after a create was sent (its answer lost,
failed or unreadable) and none pending, `id` empty looks the box up by the create's name. -/
def onGetStorageBox (s : State) (id : Bytes) : Out :=
  match s.mode with
  | .cloud .hetzner =>
    match s.boxId with
    | some own => if Bytes.beq id own then sendBackup s (.getBox own) else refuse s b!"storage box"
    | none =>
      if Bytes.beq id [] && s.boxIssued && !(Bytes.beq s.boxName []) && !opPending .createBox s.pending
          && !opPending .findBox s.pending then
        sendBackup s (.findBox s.boxName)
      else refuse s b!"storage box"
  | _ => ignore s b!"not in cloud mode at hetzner"

/-- Hetzner: deletes the gate's own box. -/
def onDeleteStorageBox (s : State) (id : Bytes) : Out :=
  match s.mode with
  | .cloud .hetzner =>
    match s.boxId with
    | some own => if Bytes.beq id own then sendBackup s (.deleteBox own) else refuse s b!"storage box"
    | none => refuse s b!"storage box"
  | _ => ignore s b!"not in cloud mode at hetzner"

/-- DigitalOcean: a full-access Spaces key, once. -/
def onCreateSpacesKey (s : State) (name : Bytes) : Out :=
  match s.mode with
  | .cloud .digitalocean =>
    if s.spacesKeyIssued then ignore s b!"spaces key already created"
    else if !s.has .cloudToken then refuse s b!"cloud token"
    else if !backupNameOk name then refuse s b!"name"
    else sendBackup { s with spacesKeyIssued := true, spacesKeyId := none } (.createSpacesKey name)
  | _ => ignore s b!"not in cloud mode at digitalocean"

/-- DigitalOcean: deletes the Spaces key the gate made. -/
def onDeleteSpacesKey (s : State) : Out :=
  match s.mode with
  | .cloud .digitalocean =>
    match s.spacesKeyId with
    | some k => sendBackup s (.deleteSpacesKey k)
    | none => ignore s b!"no spaces key"
  | _ => ignore s b!"not in cloud mode at digitalocean"

/-- The answer to a Storage Box call, to the page; the box id from the gate's own create (or
the lookup by its name). A 4xx to the create means no box was made. -/
def onBoxResponse (s : State) (op : Op) (st : UInt16) (body : Bytes) : Out :=
  let n : List Note := [.storageBox op st body]
  match op with
  | .createBox =>
    if isOk st then ({ s with boxId := parseBoxId body }, [], n)
    else if 400 ≤ st && st < 500 then ({ s with boxIssued := false, boxName := [] }, [], n)
    else (s, [], n)
  | .findBox =>
    if isOk st then
      match findBoxId s.boxName body with
      | some id => ({ s with boxId := some id }, [], n)
      | none => (s, [], n)
    else (s, [], n)
  | .deleteBox => if isOk st || st = 404 then ({ s with boxId := none }, [], n) else (s, [], n)
  | _ => (s, [], n)

/-- The answer to a Spaces key call, to the page; the key id from the gate's own create. -/
def onSpacesResponse (s : State) (op : Op) (st : UInt16) (body : Bytes) : Out :=
  let n : List Note := [.spacesKey op st body]
  match op with
  | .createSpacesKey =>
    if isOk st then ({ s with spacesKeyId := parseSpacesKey body }, [], n)
    else if 400 ≤ st && st < 500 then ({ s with spacesKeyIssued := false }, [], n)
    else (s, [], n)
  | .deleteSpacesKey =>
    if isOk st || st = 404 then ({ s with spacesKeyId := none }, [], n) else (s, [], n)
  | _ => (s, [], n)

/-! ## Key checks and the relay -/

/-- Sends a request that needs no provider and no server: a new id, `op` recorded as pending. -/
def sendOther (s : State) (op : Op) (r : UInt32 → Request) : Out :=
  let id := s.nextId
  ({ s with nextId := id + 1, pending := (id, op) :: s.pending }, [r id], [])

/-- Checks the key `k` at its own service; any mode, no server needed. One check per service
pending at a time. -/
def onCheckKey (s : State) (k : SecretKind) : Out :=
  match k.checkedAt with
  | none => refuse s b!"key check"
  | some v =>
    if !s.has k then refuse s b!"secret"
    else if opPending (.keyCheck v) s.pending then ignore s b!"key check pending"
    else sendOther s (.keyCheck v) (fun id => v.request id)

/-- Linux mode, no server set: polls the relay topic, one poll pending at a time. -/
def onPollRelay (s : State) (topic : Bytes) : Out :=
  match s.mode with
  | .linux =>
    match s.server with
    | some _ => ignore s b!"server already set"
    | none =>
      if !relayTopicOk topic then refuse s b!"topic"
      else if opPending .relay s.pending then ignore s b!"relay poll pending"
      else sendOther s .relay (fun id => relayRequest id topic)
  | _ => ignore s b!"not in linux mode"

/-! ## Responses -/

/-- A response to a create, get or find: the server it describes replaces ours. -/
def onServerResponse (s : State) (p : Provider) (op : Op) (st : UInt16) (body : Bytes) : Out :=
  if isOk st then
    match p.parseFor op s.createdName body with
    | some srv =>
      let pre := match answerPrefix s with
        | some p => p
        | none => []
      let (s1, ns) := setServer s srv pre .sslip
      (s1, [], if p.serverOff body then Lst.append ns [.serverStopped] else ns)
    | none => (s, [], [.providerError op st body])
  else
    -- A 4xx to a create: the provider made no server, so another create may be sent.
    let s1 := match op with
      | .create => if 400 ≤ st && st < 500 then { s with createIssued := false, createdName := [] } else s
      | _ => s
    (s1, [], [.providerError op st body])

def onDeleteResponse (s : State) (st : UInt16) (body : Bytes) : Out :=
  if isOk st || st = 404 then
    ({ s with server := none, serverShown := false, domainKnown := false, linuxAnswersSent := false
              createdName := [], resumeId := none }, [], [.deleted])
  else (s, [], [.providerError .delete st body])

/-- A status answer; 200, 403 and 410 come only from the server itself, so its name stays. -/
def onStatusResponse (s : State) (d : Option ServerDomain) (st : UInt16) (body : Bytes) : Out :=
  let settled := st = 200 || st = 403 || st = 410
  let s1 := match d with
    | some dom => if settled && !s.domainKnown then { s with serverDomain := dom, domainKnown := true } else s
    | none => s
  (s1, [], [.status st body])

/-- The answer to request `op`, already removed from `pending`. -/
def onResponse (s : State) (op : Op) (d : Option ServerDomain) (st : UInt16) (body : Bytes) : Out :=
  match op with
  | .status => onStatusResponse s d st body
  | .linuxAnswers =>
    if isOk st then (s, [], [.answersAccepted])
    else ({ s with linuxAnswersSent := false }, [], [.providerError .linuxAnswers st body])
  | .signinCode => (s, [], [.posted .signinCode st])
  | .retry => (s, [], [.posted .retry st])
  | .keys => ({ s with keysSent := isOk st }, [], [.posted .keys st])
  | .keysLate => ({ s with lateKeysSent := isOk st }, [], [.posted .keysLate st])
  | .createBox | .getBox | .findBox | .deleteBox => onBoxResponse s op st body
  | .createSpacesKey | .deleteSpacesKey => onSpacesResponse s op st body
  | .keyCheck v => (s, [], [.keyChecked v.secret st])
  | .relay => (s, [], [.relay st (takeBytes relayCap body)])
  | _ =>
    match s.mode with
    | .cloud p =>
      match op with
      | .checkToken =>
        if isOk st then (s, [], [.tokenOk])
        else if st = 401 || st = 403 then (s, [], [.tokenRejected st])
        else (s, [], [.providerError .checkToken st body])
      | .catalogA | .catalogB =>
        if isOk st then (s, [], [.catalog op body]) else (s, [], [.providerError op st body])
      | .delete => onDeleteResponse s st body
      | _ => onServerResponse s p op st body
    | _ => ignore s b!"not in cloud mode"

/-- No answer to request `op` (already removed from `pending`). A lost create may still have
made the server (or the Storage Box): look it up by name, never create again. -/
def onNetError (s : State) (op : Op) : Out :=
  match op with
  | .status => (s, [], [.status 0 []])
  | .linuxAnswers => ({ s with linuxAnswersSent := false }, [], [.providerError .linuxAnswers 0 []])
  | .signinCode => (s, [], [.posted .signinCode 0])
  | .retry => (s, [], [.posted .retry 0])
  | .keys => ({ s with keysSent := false }, [], [.posted .keys 0])
  | .keysLate => ({ s with lateKeysSent := false }, [], [.posted .keysLate 0])
  | .createBox =>
    match s.mode with
    | .cloud .hetzner =>
      let (s1, rs, ns) := sendBackup s (.findBox s.boxName)
      (s1, rs, Lst.append ns [.storageBox .createBox 0 []])
    | _ => (s, [], [.storageBox .createBox 0 []])
  | .getBox | .findBox | .deleteBox => (s, [], [.storageBox op 0 []])
  | .createSpacesKey | .deleteSpacesKey => (s, [], [.spacesKey op 0 []])
  | .keyCheck v => (s, [], [.keyChecked v.secret 0])
  | .relay => (s, [], [.relay 0 []])
  | .create =>
    match s.mode with
    | .cloud p =>
      let (s1, rs, ns) := sendProvider s p (.findServer s.createdName)
      (s1, rs, Lst.append ns [.providerError .create 0 []])
    | _ => (s, [], [.providerError .create 0 []])
  | _ => (s, [], [.providerError op 0 []])

/-- Takes request `id` off the pending lists; `none` if it is not pending (a forged or repeated
answer). -/
def takePending (s : State) (id : UInt32) : Option (State × Op × Option ServerDomain) :=
  match lookupOp id s.pending with
  | some op =>
    some ({ s with pending := dropId id s.pending, statusDomains := dropId id s.statusDomains },
      op, lookupDomain id s.statusDomains)
  | none => none

def onResponseEvent (s : State) (id : UInt32) (st : UInt16) (body : Bytes) : Out :=
  match takePending s id with
  | some (s1, op, d) => onResponse s1 op d st body
  | none => ignore s b!"unknown request"

def onNetErrorEvent (s : State) (id : UInt32) : Out :=
  match takePending s id with
  | some (s1, op, _) => onNetError s1 op
  | none => ignore s b!"unknown request"

/-! ## The step -/

def step (s : State) (e : Event) : State × List Request × List Note :=
  match e with
  | .chooseCloud p => onChooseCloud s p
  | .chooseLinux => onChooseLinux s
  | .secretSet k => onSecretSet s k
  | .setAnswer k v => onSetAnswer s k v
  | .setRelease r pre => onSetRelease s r pre
  | .checkToken => onCheckToken s
  | .loadCatalog => onLoadCatalog s
  | .create region size name => onCreate s region size name
  | .tick => onTick s
  | .delete => onDelete s
  | .setLinuxServer text => onSetLinuxServer s text
  | .resume id name => onResume s id name
  | .sendLinuxAnswers => onSendLinuxAnswers s
  | .renderCloudInit => onRenderCloudInit s
  | .serverShown ip => onServerShown s ip
  | .sendSigninCode => onSendSigninCode s
  | .retry => onRetry s
  | .sendKeys => onSendKeys s
  | .sendKeysLate => onSendKeysLate s
  | .setBoxSshKey key => onSetBoxSshKey s key
  | .createStorageBox name location => onCreateStorageBox s name location
  | .getStorageBox id => onGetStorageBox s id
  | .deleteStorageBox id => onDeleteStorageBox s id
  | .createSpacesKey name => onCreateSpacesKey s name
  | .deleteSpacesKey => onDeleteSpacesKey s
  | .checkKey k => onCheckKey s k
  | .pollRelay topic => onPollRelay s topic
  | .response id st body => onResponseEvent s id st body
  | .netError id => onNetErrorEvent s id
