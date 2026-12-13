-- SPDX-License-Identifier: AGPL-3.0-only
import Gate.Csp

/-!
# Destinations and URLs

A request's destination is a `Dest`: one of the provider APIs (Hetzner's two among them), a key
service's API (`Dest.keyCheck`), the relay (`Dest.relay`), or the user's new server named
through a wildcard DNS service by its IPv4 address and the install's name prefix
(`k7m2qx-203-0-113-7.sslip.io`; `203-0-113-7.sslip.io` with no prefix). The services resolve
such a name to the address in it whatever the prefix, so the prefix only makes the name (and its
certificate) unique per install. `hostOf` is the
host a browser's URL parser finds in such a URL, for the restricted shape the gate produces;
`url_host` (in `Gate.Part`) proves that a request's URL has its destination's host.
-/

/-! ## IPv4 addresses -/

structure IPv4 where
  a : UInt8
  b : UInt8
  c : UInt8
  d : UInt8
  deriving DecidableEq

/-- Decimal digits of a byte, no leading zeros. -/
def decimal (v : UInt8) : Bytes :=
  if v < 10 then [v + 48]
  else if v < 100 then [v / 10 + 48, v % 10 + 48]
  else [v / 100 + 48, v / 10 % 10 + 48, v % 10 + 48]

/-- Splits on `sep`; `cur` is the current piece, reversed. -/
def splitOnAux (sep : UInt8) : Bytes → Bytes → List Bytes
  | [], cur => [Lst.rev cur]
  | c :: rest, cur =>
    if c = sep then Lst.rev cur :: splitOnAux sep rest [] else splitOnAux sep rest (c :: cur)

def digitVal (c : UInt8) : Option UInt16 :=
  if isDigit c then some (c - 48).toUInt16 else none

/-- One decimal octet: 1–3 digits, no leading zero (except `0` itself), at most 255. -/
def parseOctet : Bytes → Option UInt8
  | [x] => match digitVal x with
    | some v => some v.toUInt8
    | none => none
  | [x, y] =>
    if x = 48 then none else
    match digitVal x, digitVal y with
    | some v, some w => some (v * 10 + w).toUInt8
    | _, _ => none
  | [x, y, z] =>
    if x = 48 then none else
    match digitVal x, digitVal y, digitVal z with
    | some v, some w, some u =>
      let n := v * 100 + w * 10 + u
      if n ≤ 255 then some n.toUInt8 else none
    | _, _, _ => none
  | _ => none

/-- A dotted quad: four octets, nothing else (no spaces, no leading zeros). -/
def IPv4.parse (s : Bytes) : Option IPv4 :=
  match splitOnAux 46 s [] with
  | [p, q, r, t] =>
    match parseOctet p, parseOctet q, parseOctet r, parseOctet t with
    | some a, some b, some c, some d => some ⟨a, b, c, d⟩
    | _, _, _, _ => none
  | _ => none

/-- Whether the address is globally routable: false for this-network (0/8), private
(10/8, 172.16/12, 192.168/16), shared (100.64/10), loopback (127/8), link-local
(169.254/16) and multicast or reserved (224/4 and above). The documentation ranges of
RFC 5737 count as public, so that test fixtures can use them. -/
def IPv4.isPublic (ip : IPv4) : Bool :=
  !(ip.a = 0 || ip.a = 10 || ip.a = 127 || ip.a ≥ 224
    || (ip.a = 100 && 64 ≤ ip.b && ip.b ≤ 127)
    || (ip.a = 169 && ip.b = 254)
    || (ip.a = 172 && 16 ≤ ip.b && ip.b ≤ 31)
    || (ip.a = 192 && ip.b = 168))

/-- `203-0-113-7`: the label the wildcard DNS services resolve back to the address. -/
def IPv4.dashed (ip : IPv4) : Bytes :=
  Lst.append (decimal ip.a) (45 :: Lst.append (decimal ip.b)
    (45 :: Lst.append (decimal ip.c) (45 :: decimal ip.d)))

/-- A byte a name prefix keeps: `[a-z0-9]`. -/
def isPrefixByte (c : UInt8) : Bool := isLower c || isDigit c

/-- The prefix's `[a-z0-9]` bytes, the others dropped. -/
def keepPrefix : Bytes → Bytes
  | [] => []
  | c :: rest => if isPrefixByte c then c :: keepPrefix rest else keepPrefix rest

/-- What goes before the dashed address: `k7m2qx-`, or nothing for an empty prefix. The gate
only ever stores prefixes `namePrefixOk` accepts, which `keepPrefix` leaves as they are; the
filter makes every destination's host well formed by construction (`hostShapeOk_dest`). -/
def prefixLabel (pre : Bytes) : Bytes :=
  match keepPrefix pre with
  | [] => []
  | k => Lst.append k b!"-"

/-! ## Destinations -/

inductive Dest
  | provider (p : Provider)
  /-- Hetzner's Storage Box API (`hetznerApiHost`), for a Hetzner install's backups. -/
  | hetznerApi
  | server (pre : Bytes) (ip : IPv4) (d : ServerDomain)
  /-- A key service's API (`keyServiceHost`), for a check of the key the user typed. -/
  | keyCheck (v : KeyService)
  /-- The relay (`relayHost`) a Linux server reports its address to. -/
  | relay

def Dest.host : Dest → Bytes
  | .provider p => providerHost p
  | .hetznerApi => hetznerApiHost
  | .keyCheck v => keyServiceHost v
  | .relay => relayHost
  | .server pre ip d =>
    Lst.append (prefixLabel pre) (Lst.append ip.dashed (Lst.append b!"." (serverSuffix d)))

inductive Method
  | get
  | post
  | delete
  deriving DecidableEq

/-! ## The host of a URL -/

/-- Bytes that end a URL's authority: `/`, `?`, `#`. -/
def isAuthorityEnd (c : UInt8) : Bool := c = 47 || c = 63 || c = 35

def takeAuthority : Bytes → Bytes
  | [] => []
  | c :: rest => if isAuthorityEnd c then [] else c :: takeAuthority rest

/-- `lastLabelLowerAux fresh ok h`: the last dot-separated label of what was read so far and
`h` starts with `a-z`. `fresh`: a label starts at the next byte; `ok`: the current label
started with `a-z`. -/
def lastLabelLowerAux : Bool → Bool → Bytes → Bool
  | _, ok, [] => ok
  | fresh, ok, c :: rest =>
    if c = 46 then lastLabelLowerAux true false rest
    else lastLabelLowerAux false (if fresh then isLower c else ok) rest

/-- The host shapes `hostOf` accepts: dot-separated non-empty labels of `[a-z0-9-]` whose
last label starts with a letter. -/
def hostShapeOk (h : Bytes) : Bool := validHost h && lastLabelLowerAux true false h

/-- The host of an `https://` URL, as the WHATWG URL parser finds it, for the restricted
shape the gate writes: `https://` then the authority up to the first `/`, `?` or `#`.
`none` for anything outside that shape, which the parser might read differently:
* `@`, `:` or `\` in the authority (credentials, a port, a backslash read as a slash), and
  any other byte outside `[a-z0-9.-]` (upper case and percent-escapes, which the parser
  rewrites; tabs and newlines, which it deletes);
* an empty authority or an empty label (`https:///x`, `a..b`, a trailing dot);
* a last label that does not start with a letter: the parser would read a host ending in a
  number (`1.2.3.4`, `x.0x7f`) as an IPv4 address and rewrite it.
Labels starting `xn--` are not specially treated; no destination has one. -/
def hostOf (u : Bytes) : Option Bytes :=
  match Bytes.stripPrefix b!"https://" u with
  | none => none
  | some rest =>
    let h := takeAuthority rest
    if hostShapeOk h then some h else none

/-- Bytes allowed in a request path: `[A-Za-z0-9/._?=&-]`. -/
def isPathByte (c : UInt8) : Bool :=
  isLower c || (65 ≤ c && c ≤ 90) || isDigit c
    || c = 47 || c = 46 || c = 95 || c = 63 || c = 61 || c = 38 || c = 45

def allBytes (p : UInt8 → Bool) : Bytes → Bool
  | [] => true
  | c :: rest => p c && allBytes p rest

def pathOk : Bytes → Bool
  | [] => false
  | c :: rest => c = 47 && allBytes isPathByte rest

/-- A request path: starts with `/`, every byte in `[A-Za-z0-9/._?=&-]`. -/
def PathOk (p : Bytes) : Prop := pathOk p = true

instance (p : Bytes) : Decidable (PathOk p) := inferInstanceAs (Decidable (pathOk p = true))

/-! ## Lemmas for `url_host` -/

@[simp] theorem allBytes_eq_true (p : UInt8 → Bool) (xs : Bytes) :
    allBytes p xs = true ↔ ∀ x ∈ xs, p x = true := by
  induction xs with
  | nil => simp [allBytes]
  | cons x xs ih => simp [allBytes, ih]

theorem decimal_digits (v : UInt8) : ∀ x ∈ decimal v, isDigit x = true := by
  have hv := v.toNat_lt
  simp only [decimal, isDigit]
  split
  · simp only [List.mem_singleton, forall_eq, Bool.and_eq_true, decide_eq_true_eq,
      UInt8.le_iff_toNat_le, UInt8.lt_iff_toNat_lt, UInt8.toNat_add] at *
    simp at *; omega
  · split
    · simp only [List.mem_cons, List.not_mem_nil, or_false, forall_eq_or_imp, forall_eq,
        Bool.and_eq_true, decide_eq_true_eq, UInt8.le_iff_toNat_le, UInt8.lt_iff_toNat_lt,
        UInt8.toNat_add, UInt8.toNat_div, UInt8.toNat_mod] at *
      simp at *; omega
    · simp only [List.mem_cons, List.not_mem_nil, or_false, forall_eq_or_imp, forall_eq,
        Bool.and_eq_true, decide_eq_true_eq, UInt8.le_iff_toNat_le, UInt8.lt_iff_toNat_lt,
        UInt8.toNat_add, UInt8.toNat_div, UInt8.toNat_mod] at *
      simp at *; omega

theorem decimal_ne_nil (v : UInt8) : decimal v ≠ [] := by
  simp only [decimal]; split
  · simp
  · split <;> simp

/-- A label byte that is not a dot: `validHostAux` steps over it to "inside a label". -/
theorem validHostAux_labelByte (fresh : Bool) (c : UInt8) (rest : Bytes)
    (h : isLower c = true ∨ isDigit c = true ∨ c = 45) :
    validHostAux fresh (c :: rest) = validHostAux false rest := by
  have hc : c ≠ 46 := by
    rintro rfl; simp [isDigit, isLower] at h
  have hl : (isLower c || isDigit c || c = 45) = true := by
    rcases h with h | h | h <;> simp [h]
  rw [validHostAux.eq_3 _ _ _ hc]; simp [hl]

theorem validHostAux_label (fresh : Bool) (l rest : Bytes) (hne : l ≠ [])
    (h : ∀ x ∈ l, isLower x = true ∨ isDigit x = true ∨ x = 45) :
    validHostAux fresh (l ++ rest) = validHostAux false rest := by
  induction l generalizing fresh with
  | nil => exact absurd rfl hne
  | cons c l ih =>
    rw [List.cons_append, validHostAux_labelByte _ _ _ (h c (by simp))]
    cases l with
    | nil => rfl
    | cons d l => exact ih false (by simp) (fun x hx => h x (by simp [hx]))

theorem lastLabelLowerAux_append_dot (fresh ok : Bool) (l rest : Bytes) :
    lastLabelLowerAux fresh ok (l ++ 46 :: rest) = lastLabelLowerAux true false rest := by
  induction l generalizing fresh ok with
  | nil => simp [lastLabelLowerAux]
  | cons c l ih =>
    rw [List.cons_append, lastLabelLowerAux.eq_2]
    split <;> exact ih _ _

theorem dashed_ne_nil (ip : IPv4) : ip.dashed ≠ [] := by
  simp [IPv4.dashed, decimal_ne_nil]

theorem dashed_bytes (ip : IPv4) : ∀ x ∈ ip.dashed, isDigit x = true ∨ x = 45 := by
  intro x hx
  simp only [IPv4.dashed, Lst.append_eq, List.mem_append, List.mem_cons] at hx
  rcases hx with h | h | h | h | h | h | h <;>
    first
    | exact Or.inr h
    | exact Or.inl (decimal_digits _ x h)

theorem keepPrefix_bytes (pre : Bytes) : ∀ x ∈ keepPrefix pre, isPrefixByte x = true := by
  induction pre with
  | nil => simp [keepPrefix]
  | cons c rest ih =>
    simp only [keepPrefix]
    split
    · rename_i hc
      intro x hx
      rcases List.mem_cons.mp hx with rfl | hx
      · exact hc
      · exact ih x hx
    · exact ih

theorem prefixLabel_bytes (pre : Bytes) :
    ∀ x ∈ prefixLabel pre, isLower x = true ∨ isDigit x = true ∨ x = 45 := by
  intro x hx
  unfold prefixLabel at hx
  have hk := keepPrefix_bytes pre
  generalize keepPrefix pre = k at hx hk
  cases k with
  | nil => simp at hx
  | cons c cs =>
    simp only [Lst.append_eq, List.mem_append] at hx
    rcases hx with hx | hx
    · have := hk x hx
      simp only [isPrefixByte, Bool.or_eq_true] at this
      rcases this with h | h
      · exact .inl h
      · exact .inr (.inl h)
    · simp at hx
      exact .inr (.inr hx)

/-- The server's label: the prefix label, then the dashed address. -/
theorem serverLabel_ok (pre : Bytes) (ip : IPv4) :
    prefixLabel pre ++ ip.dashed ≠ [] ∧
      ∀ x ∈ prefixLabel pre ++ ip.dashed, isLower x = true ∨ isDigit x = true ∨ x = 45 := by
  refine ⟨by simp [dashed_ne_nil], ?_⟩
  intro x hx
  rcases List.mem_append.mp hx with hx | hx
  · exact prefixLabel_bytes pre x hx
  · rcases dashed_bytes ip x hx with h | h
    · exact .inr (.inl h)
    · exact .inr (.inr h)

theorem serverSuffix_ok (d : ServerDomain) (pre : Bytes) :
    validHostAux false (46 :: serverSuffix d) = true
      ∧ lastLabelLowerAux true false (pre ++ 46 :: serverSuffix d) = true := by
  refine ⟨by cases d <;> rfl, ?_⟩
  have : ∃ s, pre ++ 46 :: serverSuffix d = (pre ++ 46 :: s) ++ 46 :: b!"io" := by
    cases d
    · exact ⟨b!"sslip", by simp [serverSuffix]⟩
    · exact ⟨b!"nip", by simp [serverSuffix]⟩
  obtain ⟨s, hs⟩ := this
  rw [hs, lastLabelLowerAux_append_dot]; rfl

/-- Every destination's host has the shape `hostOf` accepts. -/
theorem hostShapeOk_dest (dest : Dest) : hostShapeOk dest.host = true := by
  cases dest with
  | provider p => cases p <;> rfl
  | hetznerApi => rfl
  | keyCheck v => cases v <;> rfl
  | relay => rfl
  | server pre ip d =>
    obtain ⟨hv, hl⟩ := serverSuffix_ok d (prefixLabel pre ++ ip.dashed)
    obtain ⟨hne, hb⟩ := serverLabel_ok pre ip
    simp only [Dest.host, Lst.append_eq, hostShapeOk, validHost, Bool.and_eq_true]
    refine ⟨?_, ?_⟩
    · rw [show b!"." ++ serverSuffix d = 46 :: serverSuffix d from rfl, ← List.append_assoc,
        validHostAux_label _ _ _ hne hb]
      exact hv
    · rw [show b!"." ++ serverSuffix d = 46 :: serverSuffix d from rfl, ← List.append_assoc]
      exact hl

/-- A valid host has none of the bytes that end an authority. -/
theorem validHostAux_noAuthorityEnd (fresh : Bool) (h : Bytes) (hv : validHostAux fresh h = true) :
    ∀ x ∈ h, isAuthorityEnd x = false := by
  induction h generalizing fresh with
  | nil => simp
  | cons c rest ih =>
    intro x hx
    by_cases hc : c = 46
    · subst hc
      rw [validHostAux.eq_2] at hv
      rcases List.mem_cons.mp hx with rfl | hx
      · rfl
      · split at hv
        · cases hv
        · exact ih true hv x hx
    · rw [validHostAux.eq_3 _ _ _ hc] at hv
      split at hv
      · rename_i hl
        rcases List.mem_cons.mp hx with rfl | hx
        · simp only [Bool.or_eq_true, isLower, isDigit, Bool.and_eq_true, decide_eq_true_eq]
            at hl
          simp only [isAuthorityEnd, Bool.or_eq_false_iff, decide_eq_false_iff_not]
          simp only [UInt8.le_iff_toNat_le, ← UInt8.toNat_inj] at *
          simp at *; omega
        · exact ih false hv x hx
      · cases hv

theorem takeAuthority_append (h rest : Bytes) (hh : ∀ x ∈ h, isAuthorityEnd x = false) :
    takeAuthority (h ++ rest) = h ++ takeAuthority rest := by
  induction h with
  | nil => rfl
  | cons c h ih =>
    simp only [List.cons_append, takeAuthority, hh c (by simp), Bool.false_eq_true, ↓reduceIte,
      ih (fun x hx => hh x (by simp [hx]))]
