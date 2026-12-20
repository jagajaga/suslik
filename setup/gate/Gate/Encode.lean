-- SPDX-License-Identifier: AGPL-3.0-only
import Gate.Part

/-!
# The answers file and the cloud-config

The answers file (contract §1) is `KEY="value"` lines that `scripts/installer.py parse_env`
reads. `answersFile` builds it as `Part`s, the AI keys and the fetch token as secrets;
`envLines` is the same text once the secrets are substituted (`renderList_envParts`).
`parseEnvModel` transcribes `parse_env`, and `answers_roundtrip` proves that the installer
reads back exactly the values written, for every key of the form `[A-Z][A-Z0-9_]*` and every
value `valueOk` accepts.

`cloudConfig` is the `#cloud-config` user data a cloud server boots with: it writes the
answers file and runs the release's `setup.sh`, checked against its SHA-256, with the setup
code as its argument (contract §2).
-/

/-! ## Values -/

def isUpper (c : UInt8) : Bool := 65 ≤ c && c ≤ 90       -- A-Z

/-- Python's `str.splitlines` line boundaries that are one byte: `\n`, `\v`, `\f`, `\r`, and
the file, group and record separators 0x1c–0x1e. -/
def isBreak1 (c : UInt8) : Bool := (10 ≤ c && c ≤ 13) || (28 ≤ c && c ≤ 30)

/-- `c` followed by `rest` starts one of the multi-byte line boundaries of `str.splitlines`
in UTF-8: U+0085 (`C2 85`), U+2028 (`E2 80 A8`), U+2029 (`E2 80 A9`). -/
def seqBreak (c : UInt8) : Bytes → Bool
  | [] => false
  | d :: e =>
    (c = 0xC2 && d = 0x85)
      || (c = 0xE2 && d = 0x80 && (match e with
          | f :: _ => f = 0xA8 || f = 0xA9
          | [] => false))

/-- No line boundary of `str.splitlines` anywhere in the bytes. -/
def noLineBreak : Bytes → Bool
  | [] => true
  | c :: rest => !isBreak1 c && !seqBreak c rest && noLineBreak rest

/-- A byte a value may hold: not a control byte (which covers `\0`, `\n`, `\r`), not one of
the installer's `FORBIDDEN` `"`, `$`, `\`, backtick. -/
def valueByte (c : UInt8) : Bool := 32 ≤ c && c ≠ 34 && c ≠ 36 && c ≠ 92 && c ≠ 96

/-- A value the answers file can carry and the installer read back unchanged (contract §1):
none of `"`, `$`, `\`, backtick (the installer's `FORBIDDEN`), no control byte (so no `\0`,
`\n`, `\r`), and none of the other line boundaries Python's `str.splitlines` splits on
(U+0085, U+2028, U+2029), which would cut the line as surely as a newline. -/
def valueOk (v : Bytes) : Bool := allBytes valueByte v && noLineBreak v

/-- `OWNER_NAME` additionally has no `,` or `=` (the installer's name rules). -/
def ownerNameOk (v : Bytes) : Bool := valueOk v && allBytes (fun c => c ≠ 44 && c ≠ 61) v

def keyByte (c : UInt8) : Bool := isUpper c || isDigit c || c = 95

def keyOk : Bytes → Bool
  | [] => false
  | c :: rest => isUpper c && allBytes keyByte rest

/-- An answers-file key: `[A-Z][A-Z0-9_]*`. -/
def KeyOk (k : Bytes) : Prop := keyOk k = true

instance (k : Bytes) : Decidable (KeyOk k) := inferInstanceAs (Decidable (keyOk k = true))

/-! ## Lines -/

/-- `KEY="value"` and a newline. -/
def envLine (k v : Bytes) : Bytes := Lst.append k (61 :: 34 :: Lst.append v [34, 10])

/-- The answers file's text for the given keys and values. -/
def envLines : List (Bytes × Bytes) → Bytes
  | [] => []
  | (k, v) :: kvs => Lst.append (envLine k v) (envLines kvs)

/-- `envLines` as parts: each value is a part (a literal or a secret). -/
def envParts : List (Bytes × Part) → List Part
  | [] => []
  | (k, v) :: es => .lit (Lst.append k b!"=\"") :: v :: .lit [34, 10] :: envParts es

/-! ## The answers -/

/-- The public answers a setup client sends (contract §1). -/
inductive AnswerKey
  | ownerName
  | ownerTz
  | aiProvider
  | monthlyLimit
  | setupPageOrigin
  /-- `SETUP_KEYS=yes`: the page sends "More features" keys to the server once it asks for
  them (`POST /setup/keys`); `answersReady` requires it whenever a feature key is given, and
  allows it with none yet (keys may be typed during the install). -/
  | setupKeys
  | importCap
  /-- The install's name prefix (`[a-z0-9]{4,16}`): the server's name is
  `<prefix>-<dashed-ip>.sslip.io`. -/
  | namePrefix
  deriving DecidableEq

def AnswerKey.name : AnswerKey → Bytes
  | .ownerName => b!"OWNER_NAME"
  | .ownerTz => b!"OWNER_TZ"
  | .aiProvider => b!"AI_PROVIDER"
  | .monthlyLimit => b!"AI_MONTHLY_LIMIT_USD"
  | .setupPageOrigin => b!"SETUP_PAGE_ORIGIN"
  | .setupKeys => b!"SETUP_KEYS"
  | .importCap => b!"MEMORY_IMPORT_CAP"
  | .namePrefix => b!"SUSLIK_NAME_PREFIX"

/-- Whether `v` may be sent as the answer `k`. -/
def answerValueOk : AnswerKey → Bytes → Bool
  | .ownerName, v => ownerNameOk v
  | _, v => valueOk v

def lookupAnswer (k : AnswerKey) : List (AnswerKey × Bytes) → Option Bytes
  | [] => none
  | (k', v) :: rest => if k = k' then some v else lookupAnswer k rest

/-- The AI keys an answers file carries for `AI_PROVIDER = provider` (contract §1):
`ANTHROPIC_API_KEY` only with `anthropic-key`; `OPENAI_API_KEY` always with `openai-key`,
otherwise only when the user gave one (`withOpenai`, the graph key). -/
def aiKeys (provider : Option Bytes) (withOpenai : Bool) : List SecretKind :=
  let openai := if withOpenai then [SecretKind.openaiKey] else []
  match provider with
  | some p =>
    if Bytes.beq p b!"anthropic-key" then .anthropicKey :: openai
    else if Bytes.beq p b!"openai-key" then [.openaiKey]
    else openai
  | none => openai

/-- The answers-file key of the secrets an answers file may carry; `none` for the others
(the cloud token, the sign-in code, and `SETUP_CODE`, which is never in an answers file). -/
def answerSecretName : SecretKind → Option Bytes
  | .anthropicKey => some b!"ANTHROPIC_API_KEY"
  | .openaiKey => some b!"OPENAI_API_KEY"
  | .fetchToken => some b!"SUSLIK_FETCH_TOKEN"
  | .cloudToken => none
  | .setupCode => none
  | .signinCode => none
  | .feature _ => none
  | .boxPassword => none

def publicEntries (pub : List (AnswerKey × Bytes)) : List AnswerKey → List (Bytes × Part)
  | [] => []
  | k :: ks =>
    match lookupAnswer k pub with
    | some v => (k.name, .lit v) :: publicEntries pub ks
    | none => publicEntries pub ks

def secretEntries : List SecretKind → List (Bytes × Part)
  | [] => []
  | k :: ks =>
    match answerSecretName k with
    | some n => (n, .secret k) :: secretEntries ks
    | none => secretEntries ks

/-- The entries of an answers file: the public answers among `keys`, in that order; then the
AI keys; then `SUSLIK_FETCH_TOKEN` when `withFetch`. -/
def answerEntries (keys : List AnswerKey) (pub : List (AnswerKey × Bytes))
    (withOpenai withFetch : Bool) : List (Bytes × Part) :=
  Lst.append (publicEntries pub keys)
    (secretEntries (Lst.append (aiKeys (lookupAnswer .aiProvider pub) withOpenai)
      (if withFetch then [.fetchToken] else [])))

/-- The cloud-init answers file (contract §1): `OWNER_NAME`, `OWNER_TZ`, `AI_PROVIDER`,
`AI_MONTHLY_LIMIT_USD`, `MEMORY_IMPORT_CAP`, `SETUP_PAGE_ORIGIN`, `SUSLIK_NAME_PREFIX` as given in `pub` (absent ones left out), then
`ANTHROPIC_API_KEY`/`OPENAI_API_KEY` as secrets by `AI_PROVIDER` (`aiKeys`), then
`SUSLIK_FETCH_TOKEN` (a secret) when `withFetch`. Nothing else: no `SETUP_CODE` (contract §2), and
`MODULES`, `START`, `SUSLIK_PUBLIC_NAME` and the rest are the server's to fill in. The values in
`pub` are expected to have passed `answerValueOk`. -/
def answersFile (pub : List (AnswerKey × Bytes)) (withOpenai withFetch : Bool) : List Part :=
  envParts (answerEntries
    [.ownerName, .ownerTz, .aiProvider, .monthlyLimit, .importCap, .setupPageOrigin, .setupKeys, .namePrefix] pub
    withOpenai withFetch)

/-- The answers a Linux server is sent by `POST /setup/answers` (contract §3): the same file
without `SETUP_PAGE_ORIGIN`, `SUSLIK_NAME_PREFIX` (the server has its name by then) and
`SUSLIK_FETCH_TOKEN`. -/
def linuxAnswersFile (pub : List (AnswerKey × Bytes)) (withOpenai : Bool) : List Part :=
  envParts (answerEntries [.ownerName, .ownerTz, .aiProvider, .monthlyLimit, .importCap, .setupKeys] pub
    withOpenai false)

/-! ## The "More features" keys -/

/-- The key's name in the keys file and on the server (`secrets.env`). -/
def FeatureKey.envName : FeatureKey → Bytes
  | .elevenlabs => b!"ELEVENLABS_API_KEY"
  | .deepseek => b!"DEEPSEEK_API_KEY"
  | .googleClientId => b!"GOOGLE_OAUTH_CLIENT_ID"
  | .googleClientSecret => b!"GOOGLE_OAUTH_CLIENT_SECRET"
  | .whatsappKey => b!"WHATSAPP_DECRYPTION_KEY"
  | .telegramApiId => b!"TG_API_ID"
  | .telegramApiHash => b!"TG_API_HASH"
  | .fireflies => b!"FIREFLIES_API_KEY"
  | .serpapi => b!"SERPAPI_KEY"
  | .travelpayouts => b!"TRAVELPAYOUTS_TOKEN"
  | .backupEndpoint => b!"BACKUP_S3_ENDPOINT"
  | .backupBucket => b!"BACKUP_S3_BUCKET"
  | .backupAccessKey => b!"BACKUP_S3_ACCESS_KEY"
  | .backupSecretKey => b!"BACKUP_S3_SECRET_KEY"
  | .backupKind => b!"BACKUP_KIND"
  | .backupSftpHost => b!"BACKUP_SFTP_HOST"
  | .backupSftpUser => b!"BACKUP_SFTP_USER"
  | .connectInApp => b!"CONNECT_IN_APP"

/-- Whether `k` is among `owned`. -/
def ownsKind (k : SecretKind) : List SecretKind → Bool
  | [] => false
  | k' :: rest => if k = k' then true else ownsKind k rest

/-- The entries of the keys file: each feature key of `fs` the user gave, as a secret. -/
def featureEntries (owned : List SecretKind) : List FeatureKey → List (Bytes × Part)
  | [] => []
  | f :: fs =>
    if ownsKind (.feature f) owned then (f.envName, .secret (.feature f)) :: featureEntries owned fs
    else featureEntries owned fs

/-- Whether the user gave any feature key. -/
def anyFeature (owned : List SecretKind) : Bool :=
  match featureEntries owned FeatureKey.all with
  | [] => false
  | _ :: _ => true

/-- The keys file `POST /setup/keys` carries (contract §3): `NAME="value"` for each feature key
given, and nothing else. -/
def keysFile (owned : List SecretKind) : List Part := envParts (featureEntries owned FeatureKey.all)

/-! ## The installer's reader, modelled -/

/-- Splits at Python's `str.splitlines` boundaries. `cur` is the current line, reversed;
`skip` is the number of bytes of a multi-byte boundary still to drop. `\r\n` counts as two
boundaries here and one in Python; the empty line between them does not match a key and is
dropped by `parseLines`, so the result is the same. -/
def splitLinesAux : Nat → Bytes → Bytes → List Bytes
  | skip + 1, cur, _ :: rest => splitLinesAux skip cur rest
  | _, cur, [] => [Lst.rev cur]
  | 0, cur, c :: rest =>
    if isBreak1 c then Lst.rev cur :: splitLinesAux 0 [] rest
    else if seqBreak c rest then Lst.rev cur :: splitLinesAux (if c = 0xC2 then 1 else 2) [] rest
    else splitLinesAux 0 (c :: cur) rest

/-- Reads `[A-Z0-9_]*=`; `acc` is the key so far, reversed. -/
def keyAux : Bytes → Bytes → Option (Bytes × Bytes)
  | _, [] => none
  | acc, c :: rest =>
    if c = 61 then some (Lst.rev acc, rest)
    else if keyByte c then keyAux (c :: acc) rest
    else none

/-- `^([A-Z][A-Z0-9_]*)=(.*)$` on one line: the key and everything after the first `=`. -/
def splitKey : Bytes → Option (Bytes × Bytes)
  | [] => none
  | c :: rest => if isUpper c then keyAux [c] rest else none

/-- ASCII whitespace as Python's `str.strip()` sees it. -/
def isStripSpace (c : UInt8) : Bool := c = 32 || (9 ≤ c && c ≤ 13) || (28 ≤ c && c ≤ 31)

def dropSpace : Bytes → Bytes
  | [] => []
  | c :: rest => if isStripSpace c then dropSpace rest else c :: rest

def strip (s : Bytes) : Bytes := Lst.rev (dropSpace (Lst.rev (dropSpace s)))

/-- One pair of surrounding `"` dropped, when there is one (`len >= 2`). -/
def unquote : Bytes → Bytes
  | [] => []
  | c :: rest =>
    if c = 34 then
      match Bytes.stripSuffix [34] rest with
      | some mid => mid
      | none => c :: rest
    else c :: rest

def parseLine (l : Bytes) : Option (Bytes × Bytes) :=
  match splitKey l with
  | some (k, v) => some (k, unquote (strip v))
  | none => none

def parseLines : List Bytes → List (Bytes × Bytes)
  | [] => []
  | l :: ls =>
    match parseLine l with
    | some kv => kv :: parseLines ls
    | none => parseLines ls

/-- `scripts/installer.py parse_env`, transcribed:
```
for line in text.splitlines():
    m = re.match(r"^([A-Z][A-Z0-9_]*)=(.*)$", line)
    if m:
        value = m.group(2).strip()
        if len(value) >= 2 and value[0] == value[-1] == '"':
            value = value[1:-1]
        out[m.group(1)] = value
```
over the file's UTF-8 bytes. `parse_env` returns `dict(parseEnvModel text)`: the dict keeps a
repeated key's last value, at its first position. Approximations, none of which reaches a
file `envLines` writes:
* the file is assumed to be valid UTF-8 (`read_file` would raise otherwise);
* `strip` removes ASCII whitespace only; Python also strips non-ASCII spaces (U+00A0 …).
  Values written by `envLines` are quoted, so their ends are `"` and nothing is stripped. -/
def parseEnvModel (text : Bytes) : List (Bytes × Bytes) := parseLines (splitLinesAux 0 [] text)

/-! ## Release and cloud-config -/

/-- The release the page was built for (contract §6). -/
structure Release where
  version : Bytes
  setupSha256 : Bytes
  setupUrl : Bytes

def lenEq : Nat → Bytes → Bool
  | 0, [] => true
  | n + 1, _ :: rest => lenEq n rest
  | _, _ => false

def lenLe : Nat → Bytes → Bool
  | _, [] => true
  | 0, _ :: _ => false
  | n + 1, _ :: rest => lenLe n rest

def isHexLower (c : UInt8) : Bool := isDigit c || (97 ≤ c && c ≤ 102)

def isVersionByte (c : UInt8) : Bool := isDigit c || isUpper c || isLower c || c = 46 || c = 45

/-- `[0-9A-Za-z.-]{1,40}`. -/
def versionOk (v : Bytes) : Bool :=
  match v with
  | [] => false
  | _ :: _ => lenLe 40 v && allBytes isVersionByte v

/-- 64 lowercase hex digits. -/
def sha256Ok (s : Bytes) : Bool := lenEq 64 s && allBytes isHexLower s

/-- `https://github.com/` or `https://api.github.com/`, then only `[A-Za-z0-9/._?=&%-]`. -/
def setupUrlOk (u : Bytes) : Bool :=
  let ok (rest : Bytes) := allBytes (fun c => isPathByte c || c = 37) rest
  match Bytes.stripPrefix b!"https://github.com/" u with
  | some rest => ok rest
  | none =>
    match Bytes.stripPrefix b!"https://api.github.com/" u with
    | some rest => ok rest
    | none => false

/-- Whether the release fields may be used in a cloud-config. -/
def releaseOk (r : Release) : Bool :=
  versionOk r.version && sha256Ok r.setupSha256 && setupUrlOk r.setupUrl

def cat : List Bytes → Bytes := Bytes.join []

/-- The `#cloud-config` user data for a new cloud server:
```
#cloud-config
write_files:
  - path: /etc/suslik/answers.env
    permissions: "0600"
    encoding: b64
    content: <base64 of the answers file>
runcmd:
  - [sh, -c, "curl -fsSL --retry 3 '<setupUrl>' -o /root/suslik-setup.sh && echo '<setupSha256>  /root/suslik-setup.sh' | sha256sum -c - && mkdir -p -m 0755 /run/sshd && SUSLIK_CLOUD_SERVER=1 sh /root/suslik-setup.sh <setup code> || { echo '<why>'; poweroff; }"]
ssh_pwauth: false
```
With `withGithub` (pre-release builds, contract §6) `curl` also sends
`-H 'Authorization: Bearer <fetch token>' -H 'Accept: application/octet-stream'`. The URL is
single-quoted for the shell (`releaseOk` admits `&` and `?`). The release is expected to have
passed `releaseOk`.

Until `setup.sh` hands over to the setup status server, nothing on the server can answer the
page (it has no certificate yet): when the download, its check or `setup.sh` fails, the server
switches itself off, and the page learns that from the provider (`Provider.serverOff`,
`Note.serverStopped`). `SUSLIK_CLOUD_SERVER=1` tells `setup.sh` it runs on a new cloud server (its
firewall and ssh rules, and the same switch-off for a failure before the status server answers).
`ssh_pwauth: false` turns ssh password logins off from the first boot. -/
def cloudConfig (answers : List Part) (release : Release) (withGithub : Bool) : List Part :=
  let nl : Bytes := [10]
  let head : Part := .lit (cat
    [ b!"#cloud-config", nl, b!"write_files:", nl
    , b!"  - path: /etc/suslik/answers.env", nl
    , b!"    permissions: \"0600\"", nl
    , b!"    encoding: b64", nl
    , b!"    content: " ])
  let curl : Part := .lit (cat [nl, b!"runcmd:", nl, b!"  - [sh, -c, \"curl -fsSL --retry 3 "])
  let auth : List Part :=
    if withGithub then
      [ .lit b!"-H 'Authorization: Bearer ", .secret .fetchToken
      , .lit b!"' -H 'Accept: application/octet-stream' " ]
    else []
  let run : Part := .lit (cat
    [ b!"'", release.setupUrl, b!"' -o /root/suslik-setup.sh && echo '", release.setupSha256
    , b!"  /root/suslik-setup.sh' | sha256sum -c - && mkdir -p -m 0755 /run/sshd && SUSLIK_CLOUD_SERVER=1 sh /root/suslik-setup.sh " ])
  let stop : Part := .lit (cat
    [ b!" || { echo 'Suslik setup stopped before it could report to the setup page; switching this server off. "
    , b!"Its log: /var/log/cloud-init-output.log'; poweroff; }\"]", nl
    , b!"ssh_pwauth: false", nl ])
  Lst.append [head, .b64 answers, curl]
    (Lst.append auth [run, .secret .setupCode, stop])

/-! ## The answers file renders to `envLines` -/

/-- The entries with their values rendered; `none` if a secret is unset. -/
def renderEntries (σ : Secrets) : List (Bytes × Part) → Option (List (Bytes × Bytes))
  | [] => some []
  | (k, p) :: es =>
    match p.render σ, renderEntries σ es with
    | some v, some rest => some ((k, v) :: rest)
    | _, _ => none

/-- `envLines` is the answers file once its secrets are substituted. -/
theorem renderList_envParts (σ : Secrets) (es : List (Bytes × Part)) (kvs : List (Bytes × Bytes))
    (h : renderEntries σ es = some kvs) :
    Part.renderList σ (envParts es) = some (envLines kvs) := by
  induction es generalizing kvs with
  | nil => cases h; rfl
  | cons e es ih =>
    obtain ⟨k, p⟩ := e
    simp only [renderEntries] at h
    split at h
    · rename_i v rest hv hrest
      cases h
      simp [envParts, envLines, envLine, Part.renderList, Part.render, hv, ih rest hrest]
    · cases h

/-! ## The installer reads back what was written -/

theorem splitLines_step (cur : Bytes) (c : UInt8) (rest : Bytes) (h1 : isBreak1 c = false)
    (h2 : seqBreak c rest = false) :
    splitLinesAux 0 cur (c :: rest) = splitLinesAux 0 (c :: cur) rest := by
  simp [splitLinesAux, h1, h2]

theorem seqBreak_ascii (c : UInt8) (rest : Bytes) (hc : c < 0x80) : seqBreak c rest = false := by
  cases rest with
  | nil => rfl
  | cons d e =>
    have h1 : c ≠ 0xC2 := by rintro rfl; exact absurd hc (by decide)
    have h2 : c ≠ 0xE2 := by rintro rfl; exact absurd hc (by decide)
    simp [seqBreak, h1, h2]

/-- A line without boundaries, then `\n`: one line, and the rest split on its own. -/
theorem splitLines_line (cur s rest : Bytes) (hs : noLineBreak s = true) :
    splitLinesAux 0 cur (s ++ 10 :: rest) = (cur.reverse ++ s) :: splitLinesAux 0 [] rest := by
  induction s generalizing cur with
  | nil => simp [splitLinesAux, isBreak1]
  | cons c s ih =>
    simp only [noLineBreak, Bool.and_eq_true, Bool.not_eq_eq_eq_not, Bool.not_true] at hs
    obtain ⟨⟨hb, hq⟩, hs⟩ := hs
    have hq' : seqBreak c (s ++ 10 :: rest) = false := by
      match s, hq with
      | [], _ => simp [seqBreak]
      | [d], hq =>
        simp only [seqBreak, Bool.or_eq_false_iff] at hq
        simp [seqBreak, hq.1]
      | d :: e :: s', hq => simpa [seqBreak] using hq
    rw [List.cons_append, splitLines_step _ _ _ hb hq', ih _ hs]
    simp

def asciiSafe (c : UInt8) : Bool := 32 ≤ c && c < 0x80

theorem noLineBreak_ascii_append (a b : Bytes) (ha : ∀ x ∈ a, asciiSafe x = true) :
    noLineBreak (a ++ b) = noLineBreak b := by
  induction a with
  | nil => rfl
  | cons c a ih =>
    have hc := ha c (by simp)
    simp only [asciiSafe, Bool.and_eq_true, decide_eq_true_eq] at hc
    have hb : isBreak1 c = false := by
      simp only [isBreak1, Bool.or_eq_false_iff, Bool.and_eq_false_iff, decide_eq_false_iff_not,
        UInt8.le_iff_toNat_le, UInt8.lt_iff_toNat_lt] at *
      simp at *; omega
    simp only [List.cons_append, noLineBreak, hb, seqBreak_ascii c _ hc.2, Bool.not_false,
      Bool.true_and, ih (fun x hx => ha x (by simp [hx]))]

theorem noLineBreak_append_ascii (a b : Bytes) (ha : noLineBreak a = true)
    (hb : noLineBreak b = true) (hh : ∀ c r, b = c :: r → c < 0x80) :
    noLineBreak (a ++ b) = true := by
  induction a with
  | nil => exact hb
  | cons c a ih =>
    simp only [noLineBreak, Bool.and_eq_true, Bool.not_eq_eq_eq_not, Bool.not_true] at ha
    obtain ⟨⟨h1, h2⟩, ha⟩ := ha
    have h2' : seqBreak c (a ++ b) = false := by
      match a, b, h2, hh with
      | [], [], _, _ => rfl
      | [], d :: r, _, hh => exact seqBreak_ascii' c d r (hh d r rfl)
      | [d], [], h2, _ => simpa using h2
      | [d], f :: r, h2, hh =>
        have hf := hh f r rfl
        have hf1 : f ≠ 0xA8 := by rintro rfl; exact absurd hf (by decide)
        have hf2 : f ≠ 0xA9 := by rintro rfl; exact absurd hf (by decide)
        simp only [seqBreak, Bool.or_eq_false_iff] at h2
        simp [seqBreak, h2.1, hf1, hf2]
      | d :: e :: s, _, h2, _ => simpa [seqBreak] using h2
    simp only [List.cons_append, noLineBreak, h1, h2', Bool.not_false, Bool.true_and,
      ih ha]
where
  seqBreak_ascii' (c d : UInt8) (r : Bytes) (hd : d < 0x80) : seqBreak c (d :: r) = false := by
    have h1 : d ≠ 0x85 := by rintro rfl; exact absurd hd (by decide)
    have h2 : d ≠ 0x80 := by rintro rfl; exact absurd hd (by decide)
    simp [seqBreak, h1, h2]

theorem keyAux_key (acc k rest : Bytes) (hk : ∀ x ∈ k, keyByte x = true) :
    keyAux acc (k ++ 61 :: rest) = some (acc.reverse ++ k, rest) := by
  induction k generalizing acc with
  | nil => simp [keyAux]
  | cons c k ih =>
    have hc := hk c (by simp)
    have hne : c ≠ 61 := by
      rintro rfl; simp [keyByte, isUpper, isDigit] at hc
    rw [List.cons_append, keyAux.eq_2]
    simp [hne, hc, ih _ (fun x hx => hk x (by simp [hx]))]

theorem parseLine_envLine (k v : Bytes) (hk : KeyOk k) :
    parseLine (k ++ 61 :: 34 :: (v ++ [34])) = some (k, v) := by
  match k, hk with
  | c :: k', hk =>
    simp only [KeyOk, keyOk, Bool.and_eq_true, allBytes_eq_true] at hk
    have hsplit : splitKey (c :: (k' ++ 61 :: 34 :: (v ++ [34])))
        = some (c :: k', 34 :: (v ++ [34])) := by
      simp [splitKey, hk.1, keyAux_key _ _ _ hk.2]
    rw [List.cons_append]
    have h34 : isStripSpace 34 = false := by decide
    simp [parseLine, hsplit, strip, dropSpace, h34, unquote,
      (Bytes.stripSuffix_eq_some [34] (v ++ [34]) v).mpr rfl]

theorem keyByte_ascii (c : UInt8) (h : keyByte c = true) : asciiSafe c = true := by
  simp only [keyByte, isUpper, isDigit, Bool.or_eq_true, Bool.and_eq_true, decide_eq_true_eq]
    at h
  simp only [asciiSafe, Bool.and_eq_true, decide_eq_true_eq, UInt8.le_iff_toNat_le,
    UInt8.lt_iff_toNat_lt, ← UInt8.toNat_inj] at *
  simp at *; omega

/-- What the installer reads from the answers file is exactly what was written: every key
of the form `[A-Z][A-Z0-9_]*`, with every value `valueOk` accepts, in order. -/
theorem answers_roundtrip (kvs : List (Bytes × Bytes))
    (hk : ∀ kv ∈ kvs, KeyOk kv.1) (hv : ∀ kv ∈ kvs, valueOk kv.2 = true) :
    parseEnvModel (envLines kvs) = kvs := by
  induction kvs with
  | nil => rfl
  | cons kv kvs ih =>
    obtain ⟨k, v⟩ := kv
    have hk1 := hk (k, v) (by simp)
    have hv1 := hv (k, v) (by simp)
    simp only [valueOk, Bool.and_eq_true] at hv1
    have hline : noLineBreak (k ++ 61 :: 34 :: (v ++ [34])) = true := by
      have hka : ∀ x ∈ k ++ [61, 34], asciiSafe x = true := by
        intro x hx
        simp only [List.mem_append, List.mem_cons, List.not_mem_nil, or_false] at hx
        rcases hx with hx | rfl | rfl
        · match k, hk1 with
          | c :: k', hk1 =>
            simp only [KeyOk, keyOk, Bool.and_eq_true, allBytes_eq_true] at hk1
            rcases List.mem_cons.mp hx with rfl | hx
            · apply keyByte_ascii; simp [keyByte, hk1.1]
            · exact keyByte_ascii x (hk1.2 x hx)
        · rfl
        · rfl
      have := noLineBreak_ascii_append (k ++ [61, 34]) (v ++ [34]) hka
      simp only [List.append_assoc, List.cons_append, List.nil_append] at this
      rw [this]
      exact noLineBreak_append_ascii v [34] hv1.2 rfl (by intro c r h; cases h; decide)
    have hsplit : envLines ((k, v) :: kvs)
        = (k ++ 61 :: 34 :: (v ++ [34])) ++ 10 :: envLines kvs := by
      simp [envLines, envLine]
    rw [parseEnvModel, hsplit, splitLines_line _ _ _ hline]
    simp only [List.reverse_nil, List.nil_append, parseLines, parseLine_envLine k v hk1]
    exact congrArg _ (ih (fun kv h => hk kv (by simp [h])) (fun kv h => hv kv (by simp [h])))

/-! ## Secrets in parts -/

theorem secretsList_append (a b : List Part) :
    Part.secretsList (a ++ b) = Part.secretsList a ++ Part.secretsList b := by
  induction a with
  | nil => simp [Part.secretsList]
  | cons p ps ih => simp [Part.secretsList, ih]

theorem secretsList_envParts {k : SecretKind} (es : List (Bytes × Part))
    (h : k ∈ Part.secretsList (envParts es)) : ∃ e ∈ es, k ∈ e.2.secrets := by
  induction es with
  | nil => simp [envParts, Part.secretsList] at h
  | cons e es ih =>
    obtain ⟨n, v⟩ := e
    simp only [envParts, Part.secretsList, Part.secrets, Lst.append_eq, List.nil_append,
      List.mem_append] at h
    rcases h with h | h
    · exact ⟨(n, v), List.mem_cons_self .., h⟩
    · obtain ⟨e', he', hk⟩ := ih h
      exact ⟨e', List.mem_cons_of_mem _ he', hk⟩

theorem publicEntries_lit (pub : List (AnswerKey × Bytes)) (ks : List AnswerKey) :
    ∀ e ∈ publicEntries pub ks, e.2.secrets = [] := by
  induction ks with
  | nil => simp [publicEntries]
  | cons k ks ih =>
    simp only [publicEntries]
    split
    · intro e he
      rcases List.mem_cons.mp he with rfl | he
      · rfl
      · exact ih e he
    · exact ih

theorem secretEntries_secrets {k : SecretKind} (ks : List SecretKind) :
    ∀ e ∈ secretEntries ks, k ∈ e.2.secrets → k ∈ ks ∧ answerSecretName k ≠ none := by
  induction ks with
  | nil => simp [secretEntries]
  | cons k' ks ih =>
    simp only [secretEntries]
    split
    · rename_i n hn
      intro e he hk
      rcases List.mem_cons.mp he with rfl | he
      · simp only [Part.secrets, List.mem_singleton] at hk
        subst hk
        exact ⟨List.mem_cons_self .., by simp [hn]⟩
      · have := ih e he hk
        exact ⟨List.mem_cons_of_mem _ this.1, this.2⟩
    · intro e he hk
      have := ih e he hk
      exact ⟨List.mem_cons_of_mem _ this.1, this.2⟩

theorem answerEntries_secrets {k : SecretKind} (keys pub w f)
    (h : k ∈ Part.secretsList (envParts (answerEntries keys pub w f))) :
    k ∈ aiKeys (lookupAnswer .aiProvider pub) w ++ (if f then [.fetchToken] else [])
      ∧ answerSecretName k ≠ none := by
  obtain ⟨e, he, hk⟩ := secretsList_envParts _ h
  simp only [answerEntries, Lst.append_eq, List.mem_append] at he
  rcases he with he | he
  · simp [publicEntries_lit pub keys e he] at hk
  · exact secretEntries_secrets _ e he hk

/-- A cloud server's user data names neither the sign-in code nor the cloud token. -/
theorem cloudConfig_secrets {k : SecretKind} (pub w f r g)
    (h : k ∈ Part.secretsList (cloudConfig (answersFile pub w f) r g)) :
    k ≠ .signinCode ∧ k ≠ .cloudToken := by
  unfold cloudConfig at h
  simp only [Lst.append_eq, secretsList_append, Part.secretsList, Part.secrets,
    List.mem_append, List.nil_append, List.append_nil] at h
  rcases h with h | h | h
  · have hn := (answerEntries_secrets _ _ _ _ h).2
    exact ⟨by rintro rfl; exact hn rfl, by rintro rfl; exact hn rfl⟩
  · cases g <;> simp [Part.secretsList, Part.secrets] at h
    subst h
    exact ⟨by decide, by decide⟩
  · simp at h
    subst h
    exact ⟨by decide, by decide⟩


/-- A keys file holds feature keys and nothing else. -/
theorem keysFile_secrets {k : SecretKind} (owned : List SecretKind)
    (h : k ∈ Part.secretsList (keysFile owned)) : ∃ f, k = .feature f := by
  unfold keysFile at h
  obtain ⟨e, he, hk⟩ := secretsList_envParts _ h
  generalize FeatureKey.all = fs at he
  induction fs with
  | nil => simp [featureEntries] at he
  | cons f fs ih =>
    simp only [featureEntries] at he
    split at he
    · rcases List.mem_cons.mp he with rfl | he
      · simp only [Part.secrets, List.mem_singleton] at hk
        exact ⟨f, hk⟩
      · exact ih he
    · exact ih he

/-- No feature key is ever in a cloud server's user data (so never sent to a provider). -/
theorem cloudConfig_no_feature {k : SecretKind} (pub w f r g)
    (h : k ∈ Part.secretsList (cloudConfig (answersFile pub w f) r g)) : ∀ x, k ≠ .feature x := by
  unfold cloudConfig at h
  simp only [Lst.append_eq, secretsList_append, Part.secretsList, Part.secrets,
    List.mem_append, List.nil_append, List.append_nil] at h
  intro x hx
  subst hx
  rcases h with h | h | h
  · exact (answerEntries_secrets _ _ _ _ h).2 rfl
  · cases g <;> simp [Part.secretsList, Part.secrets] at h
  · simp at h

/-- The Storage Box password is never in a cloud server's user data. -/
theorem cloudConfig_no_box {k : SecretKind} (pub w f r g)
    (h : k ∈ Part.secretsList (cloudConfig (answersFile pub w f) r g)) : k ≠ .boxPassword := by
  unfold cloudConfig at h
  simp only [Lst.append_eq, secretsList_append, Part.secretsList, Part.secrets,
    List.mem_append, List.nil_append, List.append_nil] at h
  rintro rfl
  rcases h with h | h | h
  · exact (answerEntries_secrets _ _ _ _ h).2 rfl
  · cases g <;> simp [Part.secretsList, Part.secrets] at h
  · simp at h
