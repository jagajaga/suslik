-- SPDX-License-Identifier: AGPL-3.0-only
import Gate.Allowlist

/-!
# The page's `connect-src`, modelled, and proven to agree with the allowlist

The browser lets the page open a connection only to what the Content Security Policy's
`connect-src` directive allows. `connectSrc` is that directive, derived from `allowlist`;
`renderDirective` is its text (what `lake exe gate-csp` prints and the page carries),
`parseDirective` reads such text back, and `cspAllows` is CSP Level 3's
"does url match expression" (§6.7.2.5) for the only form used here: a host-source with a
scheme and a host or `*.`-wildcard host, no port, no path.

Modelling assumptions (all about inputs the URL parser has already normalised):
* `scheme` and `host` are a parsed URL's, so already lowercase; matching is exact bytes
  rather than ASCII case-insensitive.
* No port: the gate's URLs use the scheme's default port, which a portless source matches.
* A wildcard needs a non-empty label before the dot (`x.sslip.io`): CSP itself would also
  let the degenerate host `.sslip.io` through. The model is stricter by exactly that host,
  which no request of the gate ever names.

Theorems: `parse_render` (the text reads back as the model), `csp_iff_allowlist` (for
https, the CSP allows exactly the hosts some allowlist rule matches) and `csp_https_only`
(it allows no other scheme).
-/

/-- A CSP host-source `scheme://host` or `scheme://*.host`. -/
structure SourceExpr where
  scheme : Bytes
  host : Bytes
  wildcard : Bool

def HostRule.toSource (r : HostRule) : SourceExpr := ⟨b!"https", r.host, r.wildcard⟩

/-- The page's `connect-src`: every allowlist rule, over https. -/
def connectSrc : List SourceExpr := Lst.map HostRule.toSource allowlist

/-! ## Text -/

def renderSource (e : SourceExpr) : Bytes :=
  Lst.append e.scheme
    (Lst.append b!"://" (if e.wildcard then Lst.append b!"*." e.host else e.host))

/-- `connect-src` followed by the sources, separated by single spaces. -/
def renderDirective (src : List SourceExpr) : Bytes :=
  Bytes.join b!" " (b!"connect-src" :: Lst.map renderSource src)

def isLower (c : UInt8) : Bool := 97 ≤ c && c ≤ 122      -- a-z
def isDigit (c : UInt8) : Bool := 48 ≤ c && c ≤ 57       -- 0-9
def isSpace (c : UInt8) : Bool := c = 32 || c = 9        -- space, tab

/-- Reads `scheme://`: lowercase letters (in `acc`, reversed), then `://`. Returns the scheme
and the rest. -/
def parseScheme : Bytes → Bytes → Option (Bytes × Bytes)
  | acc, 58 :: 47 :: 47 :: rest =>                         -- "://"
    match acc with
    | [] => none
    | _ => some (Lst.rev acc, rest)
  | acc, c :: rest => if isLower c then parseScheme (c :: acc) rest else none
  | _, [] => none

/-- `validHostAux fresh h`: `h` is non-empty labels of `[a-z0-9-]` separated by dots;
`fresh` means a label has to start here. -/
def validHostAux : Bool → Bytes → Bool
  | fresh, [] => !fresh
  | fresh, 46 :: rest => if fresh then false else validHostAux true rest
  | _, c :: rest => if isLower c || isDigit c || c = 45 then validHostAux false rest else false

def validHost (h : Bytes) : Bool := validHostAux true h

/-- One source expression: `scheme://host` or `scheme://*.host`; anything else is `none`. -/
def parseSource (tok : Bytes) : Option SourceExpr :=
  match parseScheme [] tok with
  | none => none
  | some (scheme, rest) =>
    match rest with
    | 42 :: 46 :: host => if validHost host then some ⟨scheme, host, true⟩ else none
    | host => if validHost host then some ⟨scheme, host, false⟩ else none

def pushWord (cur : Bytes) (out : List Bytes) : List Bytes :=
  match cur with
  | [] => out
  | _ => Lst.rev cur :: out

/-- Splits on spaces and tabs, dropping empty words. `cur` and `out` are reversed. -/
def splitWords : Bytes → Bytes → List Bytes → List Bytes
  | [], cur, out => Lst.rev (pushWord cur out)
  | c :: rest, cur, out =>
    if isSpace c then splitWords rest [] (pushWord cur out) else splitWords rest (c :: cur) out

def parseSources : List Bytes → List SourceExpr → Option (List SourceExpr)
  | [], acc => some (Lst.rev acc)
  | t :: ts, acc =>
    match parseSource t with
    | some e => parseSources ts (e :: acc)
    | none => none

/-- Reads a `connect-src` directive back; `none` unless every source is a host-source. -/
def parseDirective (b : Bytes) : Option (List SourceExpr) :=
  match splitWords b [] [] with
  | name :: toks => if Bytes.beq name b!"connect-src" then parseSources toks [] else none
  | [] => none

/-! ## Matching (CSP Level 3, §6.7.2) -/

/-- Scheme-part match (§6.7.2.8): `a` is the expression's scheme, `b` the URL's. -/
def schemePartMatch (a b : Bytes) : Bool :=
  Bytes.beq a b
    || (Bytes.beq a b!"http" && Bytes.beq b b!"https")
    || (Bytes.beq a b!"ws" && (Bytes.beq b b!"wss" || Bytes.beq b b!"http" || Bytes.beq b b!"https"))
    || (Bytes.beq a b!"wss" && Bytes.beq b b!"https")

/-- Host-part match (§6.7.2.6): for `*.host`, the URL's host ends with the pattern minus its
`*`, i.e. `.host` (and, stricter than CSP, is longer than it); otherwise it equals `host`. -/
def hostPartMatch (e : SourceExpr) (host : Bytes) : Bool :=
  if e.wildcard then
    let remaining := Lst.append b!"." e.host
    Bytes.isSuffixOf remaining host && !Bytes.beq remaining host
  else
    Bytes.beq e.host host

def sourceMatches (e : SourceExpr) (scheme host : Bytes) : Bool :=
  schemePartMatch e.scheme scheme && hostPartMatch e host

/-- Whether a connection to `scheme://host` is allowed by the source list `src`. -/
def cspAllows (src : List SourceExpr) (scheme host : Bytes) : Bool :=
  Lst.any (fun e => sourceMatches e scheme host) src

/-! ## Agreement -/

-- The text is long enough that the default recursion depth does not reach its end.
set_option maxRecDepth 4096 in
theorem parse_render : parseDirective (renderDirective connectSrc) = some connectSrc := by
  rfl

/-- Per rule: its https source matches an https URL's host iff the rule matches the host. -/
theorem toSource_matches (r : HostRule) (h : Bytes) :
    sourceMatches r.toSource b!"https" h = r.matches h := by
  have hs : schemePartMatch b!"https" b!"https" = true := by rfl
  obtain ⟨host, w⟩ := r
  simp only [sourceMatches, HostRule.toSource, hs, Bool.true_and, hostPartMatch,
    HostRule.matches]
  cases w with
  | false => simp only [Bool.false_eq_true, ↓reduceIte]; exact Bytes.beq_comm _ _
  | true =>
    simp only [↓reduceIte]
    generalize Lst.append b!"." host = rem
    apply Bool.eq_iff_iff.mpr
    simp only [Bool.and_eq_true, Bool.not_eq_eq_eq_not, Bool.not_true, Bytes.isSuffixOf_eq_true]
    have hb : Bytes.beq rem h = false ↔ rem ≠ h := by
      rw [ne_eq, ← Bytes.beq_eq_true]; simp
    rw [hb]
    constructor
    · rintro ⟨⟨f, rfl⟩, hne⟩
      cases f with
      | nil => exact absurd rfl hne
      | cons x xs =>
        have : Bytes.stripSuffix rem (x :: xs ++ rem) = some (x :: xs) :=
          (Bytes.stripSuffix_eq_some _ _ _).mpr rfl
        rw [this]
    · intro hm
      split at hm
      · rename_i f x xs hf
        have := (Bytes.stripSuffix_eq_some _ _ _).mp hf
        subst this
        refine ⟨⟨_, rfl⟩, ?_⟩
        intro he
        have := congrArg List.length he
        simp at this
        omega
      · cases hm

theorem csp_iff_allowlist (h : Bytes) :
    cspAllows connectSrc b!"https" h = true ↔ ∃ r ∈ allowlist, r.matches h = true := by
  simp only [cspAllows, Lst.any_eq_true, connectSrc, Lst.map_eq, List.mem_map]
  constructor
  · rintro ⟨_, ⟨r, hr, rfl⟩, hm⟩
    exact ⟨r, hr, (toSource_matches r h) ▸ hm⟩
  · rintro ⟨r, hr, hm⟩
    exact ⟨_, ⟨r, hr, rfl⟩, (toSource_matches r h).symm ▸ hm⟩

theorem csp_https_only (s h : Bytes) (hs : s ≠ b!"https") : cspAllows connectSrc s h = false := by
  have hne : Bytes.beq b!"https" s = false := by
    cases hb : Bytes.beq b!"https" s with
    | false => rfl
    | true => exact absurd ((Bytes.beq_eq_true _ _).mp hb).symm hs
  have hscheme : schemePartMatch b!"https" s = false := by
    simp only [schemePartMatch, hne]
    rfl
  apply Bool.eq_false_iff.mpr
  intro hc
  simp only [cspAllows, Lst.any_eq_true, connectSrc, Lst.map_eq, List.mem_map] at hc
  obtain ⟨_, ⟨r, _, rfl⟩, hm⟩ := hc
  simp [sourceMatches, HostRule.toSource, hscheme] at hm
