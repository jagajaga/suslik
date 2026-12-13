-- SPDX-License-Identifier: AGPL-3.0-only
import Gate.Url

/-!
# Requests and secrets

The gate describes every request as a `Request` whose headers and body are trees of `Part`s:
literal bytes, a named secret (`Part.secret k`), or an encoding (base64, a JSON string body)
of further parts. The gate's state never holds a secret value; `render` substitutes them from
`Secrets` only when the request leaves the gate.

The byte encoders `render` applies (`base64`, `jsonEscape`) live here rather than in
`Gate.Encode`, which builds `Part` trees and so comes after this module.

Theorems: `render_noninterference` (a secret a request does not list cannot change a single
byte of it) and `url_host` (a request's URL has its destination's host).
-/

/-- The optional keys of the page's "More features" step (`setup/src/keys.js`, contract §1):
each unlocks a feature of the assistant and goes only to the new server (`POST /setup/keys`),
never to a provider. The `backup…` keys are where backups go (`setup/src/backups.js`): an
S3-compatible bucket's endpoint, name, access key and secret key, which the server checks itself;
then the kind (`s3` or `storagebox`) and a Storage Box's sftp host and user. `connectInApp` is not a
secret: the services the person chose to connect in the app later (`telegram.whatsapp.google`). -/
inductive FeatureKey
  | elevenlabs
  | deepseek
  | googleClientId
  | googleClientSecret
  | whatsappKey
  | telegramApiId
  | telegramApiHash
  | fireflies
  | serpapi
  | travelpayouts
  | backupEndpoint
  | backupBucket
  | backupAccessKey
  | backupSecretKey
  | backupKind
  | backupSftpHost
  | backupSftpUser
  | connectInApp
  deriving DecidableEq

/-- Every feature key, in the order the keys file lists them. -/
def FeatureKey.all : List FeatureKey :=
  [ .elevenlabs, .deepseek, .googleClientId, .googleClientSecret, .whatsappKey, .telegramApiId
  , .telegramApiHash, .fireflies, .serpapi, .travelpayouts
  , .backupEndpoint, .backupBucket, .backupAccessKey, .backupSecretKey
  , .backupKind, .backupSftpHost, .backupSftpUser, .connectInApp ]

/-- The secrets the user types into the page. `signinCode` is the code the user pastes back
for a Claude subscription sign-in (contract §3); `feature f` is one of the optional keys;
`boxPassword` is the password the page makes up for a Hetzner Storage Box, which goes only in
the request that creates the box (the server reaches the box with its own ssh key). -/
inductive SecretKind
  | cloudToken
  | anthropicKey
  | openaiKey
  | setupCode
  | fetchToken
  | signinCode
  | feature (f : FeatureKey)
  | boxPassword
  deriving DecidableEq

/-- The secret values, outside the gate's state. -/
structure Secrets where
  get : SecretKind → Option Bytes

inductive Part
  | lit (b : Bytes)
  | secret (k : SecretKind)
  | b64 (ps : List Part)
  | jsonStr (ps : List Part)

/-! ## Byte encoders -/

/-- The RFC 4648 base64 alphabet, for `v < 64`. -/
def b64Char (v : UInt8) : UInt8 :=
  if v < 26 then v + 65        -- A-Z
  else if v < 52 then v + 71   -- a-z
  else if v < 62 then v - 4    -- 0-9
  else if v = 62 then 43       -- +
  else 47                      -- /

/-- `acc` is the output so far, reversed. -/
def base64Aux : Bytes → Bytes → Bytes
  | x :: y :: z :: rest, acc =>
    base64Aux rest
      (b64Char (z &&& 63) :: b64Char (((y &&& 15) <<< 2) ||| (z >>> 6))
        :: b64Char (((x &&& 3) <<< 4) ||| (y >>> 4)) :: b64Char (x >>> 2) :: acc)
  | [x, y], acc =>
    Lst.rev (61 :: b64Char ((y &&& 15) <<< 2)
      :: b64Char (((x &&& 3) <<< 4) ||| (y >>> 4)) :: b64Char (x >>> 2) :: acc)
  | [x], acc => Lst.rev (61 :: 61 :: b64Char ((x &&& 3) <<< 4) :: b64Char (x >>> 2) :: acc)
  | [], acc => Lst.rev acc

/-- RFC 4648 base64, with `=` padding. -/
def base64 (b : Bytes) : Bytes := base64Aux b []

def hexDigit (v : UInt8) : UInt8 := if v < 10 then v + 48 else v + 87   -- 0-9a-f

/-- `acc` is the output so far, reversed. -/
def jsonEscapeAux : Bytes → Bytes → Bytes
  | [], acc => Lst.rev acc
  | c :: rest, acc =>
    if c = 34 then jsonEscapeAux rest (34 :: 92 :: acc)            -- \"
    else if c = 92 then jsonEscapeAux rest (92 :: 92 :: acc)       -- \\
    else if c < 32 then                                             -- \u00XX
      jsonEscapeAux rest (hexDigit (c &&& 15) :: hexDigit (c >>> 4) :: 48 :: 48 :: 117 :: 92 :: acc)
    else jsonEscapeAux rest (c :: acc)

/-- The contents of a JSON string literal with value `b`: `"` and `\` escaped, bytes below
0x20 as `\u00XX`, everything else (including UTF-8 bytes ≥ 0x80) unchanged. -/
def jsonEscape (b : Bytes) : Bytes := jsonEscapeAux b []

/-! ## Rendering -/

mutual
/-- The secrets a part refers to. -/
def Part.secrets : Part → List SecretKind
  | .lit _ => []
  | .secret k => [k]
  | .b64 ps => Part.secretsList ps
  | .jsonStr ps => Part.secretsList ps

def Part.secretsList : List Part → List SecretKind
  | [] => []
  | p :: ps => Lst.append (Part.secrets p) (Part.secretsList ps)
end

mutual
/-- A part's bytes; `none` if a secret it refers to is unset. -/
def Part.render (σ : Secrets) : Part → Option Bytes
  | .lit b => some b
  | .secret k => σ.get k
  | .b64 ps =>
    match Part.renderList σ ps with
    | some b => some (base64 b)
    | none => none
  | .jsonStr ps =>
    match Part.renderList σ ps with
    | some b => some (jsonEscape b)
    | none => none

def Part.renderList (σ : Secrets) : List Part → Option Bytes
  | [] => some []
  | p :: ps =>
    match Part.render σ p, Part.renderList σ ps with
    | some a, some b => some (Lst.append a b)
    | _, _ => none
end

structure Request where
  id : UInt32
  method : Method
  dest : Dest
  path : Bytes
  headers : List (Bytes × List Part)
  body : List Part

def Request.url (r : Request) : Bytes :=
  Lst.append b!"https://" (Lst.append r.dest.host r.path)

def headerSecrets : List (Bytes × List Part) → List SecretKind
  | [] => []
  | (_, ps) :: hs => Lst.append (Part.secretsList ps) (headerSecrets hs)

/-- Every secret the request's headers and body refer to. -/
def Request.secrets (r : Request) : List SecretKind :=
  Lst.append (headerSecrets r.headers) (Part.secretsList r.body)

/-- A request as it leaves the gate, secrets substituted. -/
structure Rendered where
  id : UInt32
  method : Method
  url : Bytes
  headers : List (Bytes × Bytes)
  body : Bytes

def renderHeaders (σ : Secrets) : List (Bytes × List Part) → Option (List (Bytes × Bytes))
  | [] => some []
  | (n, ps) :: hs =>
    match Part.renderList σ ps, renderHeaders σ hs with
    | some v, some rest => some ((n, v) :: rest)
    | _, _ => none

/-- The request with its secrets filled in; `none` if one it refers to is unset. -/
def render (σ : Secrets) (r : Request) : Option Rendered :=
  match renderHeaders σ r.headers, Part.renderList σ r.body with
  | some hs, some b => some ⟨r.id, r.method, r.url, hs, b⟩
  | _, _ => none

/-! ## Non-interference -/

mutual
theorem Part.render_congr (σ τ : Secrets) :
    (p : Part) → (∀ k ∈ p.secrets, σ.get k = τ.get k) → p.render σ = p.render τ
  | .lit _, _ => rfl
  | .secret k, h => h k (by simp [Part.secrets])
  | .b64 ps, h => by
    simp only [Part.render, Part.renderList_congr σ τ ps (by simpa [Part.secrets] using h)]
  | .jsonStr ps, h => by
    simp only [Part.render, Part.renderList_congr σ τ ps (by simpa [Part.secrets] using h)]

theorem Part.renderList_congr (σ τ : Secrets) :
    (ps : List Part) → (∀ k ∈ Part.secretsList ps, σ.get k = τ.get k) →
      Part.renderList σ ps = Part.renderList τ ps
  | [], _ => rfl
  | p :: ps, h => by
    simp only [Part.secretsList, Lst.append_eq, List.mem_append] at h
    simp only [Part.renderList, Part.render_congr σ τ p (fun k hk => h k (Or.inl hk)),
      Part.renderList_congr σ τ ps (fun k hk => h k (Or.inr hk))]
end

theorem renderHeaders_congr (σ τ : Secrets) (hs : List (Bytes × List Part))
    (h : ∀ k ∈ headerSecrets hs, σ.get k = τ.get k) : renderHeaders σ hs = renderHeaders τ hs := by
  induction hs with
  | nil => rfl
  | cons nps hs ih =>
    obtain ⟨n, ps⟩ := nps
    simp only [headerSecrets, Lst.append_eq, List.mem_append] at h
    simp only [renderHeaders, Part.renderList_congr σ τ ps (fun k hk => h k (Or.inl hk)),
      ih (fun k hk => h k (Or.inr hk))]

/-- A secret a request does not list cannot change a single byte of it. -/
theorem render_noninterference (r : Request) (σ τ : Secrets)
    (h : ∀ k ∈ r.secrets, σ.get k = τ.get k) : render σ r = render τ r := by
  simp only [Request.secrets, Lst.append_eq, List.mem_append] at h
  simp only [render, renderHeaders_congr σ τ r.headers (fun k hk => h k (Or.inl hk)),
    Part.renderList_congr σ τ r.body (fun k hk => h k (Or.inr hk))]

/-! ## The URL's host -/

/-- A request's URL has its destination's host, as the browser's URL parser reads it. -/
theorem url_host (r : Request) (hp : PathOk r.path) : hostOf r.url = some r.dest.host := by
  have hs := hostShapeOk_dest r.dest
  have hnoend := validHostAux_noAuthorityEnd true _ (Bool.and_eq_true _ _ ▸ hs).1
  obtain ⟨p, hp'⟩ : ∃ p, r.path = 47 :: p := by
    unfold PathOk pathOk at hp
    split at hp
    · cases hp
    · rename_i c rest heq
      simp only [Bool.and_eq_true, decide_eq_true_eq] at hp
      exact ⟨rest, by rw [heq, hp.1]⟩
  have hstrip : Bytes.stripPrefix b!"https://" r.url = some (r.dest.host ++ r.path) := by
    rw [Bytes.stripPrefix_eq_some]; simp [Request.url]
  simp only [hostOf, hstrip, takeAuthority_append _ _ hnoend, hp']
  simp [takeAuthority, isAuthorityEnd, hs]
