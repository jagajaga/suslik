-- SPDX-License-Identifier: AGPL-3.0-only
import Gate.Encode

/-!
# A JSON reader for provider responses

Just enough of RFC 8259 to read a server's id, name and address out of a provider's response.
Strict: anything that is not JSON is `none` (trailing bytes, a trailing comma, a leading zero,
a raw control byte or a lone surrogate in a string). `\uXXXX` escapes, surrogate pairs included,
are decoded to UTF-8. Nesting deeper than 64 is refused.

Strings, numbers and whitespace are read by structural recursion over the bytes, each a loop.
Values, arrays and objects recurse through each other on a fuel argument: `parse` gives
`length + 1`, which is enough for every document (each step down the call chain consumes at
least one byte, or pairs with a closing bracket).
-/

inductive JValue
  | null
  | bool (b : Bool)
  | num (raw : Bytes)
  | str (s : Bytes)
  | arr (xs : List JValue)
  | obj (kvs : List (Bytes × JValue))

namespace Json

def isWs (c : UInt8) : Bool := c = 32 || c = 9 || c = 10 || c = 13

def skipWs : Bytes → Bytes
  | [] => []
  | c :: rest => if isWs c then skipWs rest else c :: rest

def lenAux {α : Type} : List α → Nat → Nat
  | [], n => n
  | _ :: xs, n => lenAux xs (n + 1)

/-! ## Strings -/

def hexVal (c : UInt8) : Option UInt32 :=
  if isDigit c then some (c - 48).toUInt32
  else if 97 ≤ c && c ≤ 102 then some (c - 87).toUInt32     -- a-f
  else if 65 ≤ c && c ≤ 70 then some (c - 55).toUInt32      -- A-F
  else none

def hex4 (a b c d : UInt8) : Option UInt32 :=
  match hexVal a, hexVal b, hexVal c, hexVal d with
  | some w, some x, some y, some z => some ((w <<< 12) ||| (x <<< 8) ||| (y <<< 4) ||| z)
  | _, _, _, _ => none

/-- The UTF-8 bytes of code point `cp` (≤ 0x10FFFF), reversed, in front of `acc`. -/
def pushUtf8 (cp : UInt32) (acc : Bytes) : Bytes :=
  let cont (v : UInt32) : UInt8 := ((0x80 : UInt32) ||| (v &&& 0x3f)).toUInt8
  if cp < 0x80 then cp.toUInt8 :: acc
  else if cp < 0x800 then cont cp :: ((0xc0 : UInt32) ||| (cp >>> 6)).toUInt8 :: acc
  else if cp < 0x10000 then
    cont cp :: cont (cp >>> 6) :: ((0xe0 : UInt32) ||| (cp >>> 12)).toUInt8 :: acc
  else cont cp :: cont (cp >>> 6) :: cont (cp >>> 12) :: ((0xf0 : UInt32) ||| (cp >>> 18)).toUInt8 :: acc

/-- The byte a one-letter escape stands for: `\" \\ \/ \b \f \n \r \t`. -/
def simpleEscape (e : UInt8) : Option UInt8 :=
  if e = 34 then some 34 else if e = 92 then some 92 else if e = 47 then some 47
  else if e = 98 then some 8 else if e = 102 then some 12 else if e = 110 then some 10
  else if e = 114 then some 13 else if e = 116 then some 9 else none

def isHigh (u : UInt32) : Bool := 0xD800 ≤ u && u ≤ 0xDBFF
def isLow (u : UInt32) : Bool := 0xDC00 ≤ u && u ≤ 0xDFFF

/-- The rest of a string after its opening `"`: its decoded bytes and what follows the closing
`"`. `acc` is the output so far, reversed. -/
def strAux : Bytes → Bytes → Option (Bytes × Bytes)
  | [], _ => none
  | c :: rest, acc =>
    if c = 34 then some (Lst.rev acc, rest)
    else if c = 92 then
      match rest with
      | [] => none
      | e :: rest1 =>
        if e = 117 then
          match rest1 with
          | a :: b :: c1 :: d :: rest2 =>
            match hex4 a b c1 d with
            | none => none
            | some u =>
              if isHigh u then
                match rest2 with
                | s :: t :: a' :: b' :: c' :: d' :: rest3 =>
                  if s = 92 && t = 117 then
                    match hex4 a' b' c' d' with
                    | some l =>
                      if isLow l then
                        strAux rest3 (pushUtf8 ((0x10000 : UInt32) + ((u - 0xD800) <<< 10) + (l - 0xDC00)) acc)
                      else none
                    | none => none
                  else none
                | _ => none
              else if isLow u then none
              else strAux rest2 (pushUtf8 u acc)
          | _ => none
        else
          match simpleEscape e with
          | some x => strAux rest1 (x :: acc)
          | none => none
    else if c < 32 then none
    else strAux rest (c :: acc)

/-! ## Numbers -/

/-- `-?(0|[1-9][0-9]*)(\.[0-9]+)?([eE][+-]?[0-9]+)?`, as a small automaton. States: 0 start,
1 after `-`, 2 after a leading `0`, 3 in the integer digits, 4 after `.`, 5 in the fraction,
6 after `e`, 7 after the exponent's sign, 8 in the exponent. Accepting: 2, 3, 5, 8. -/
def numStep (st : UInt8) (c : UInt8) : Option UInt8 :=
  let d := isDigit c
  if st = 0 then (if c = 45 then some 1 else if c = 48 then some 2 else if d then some 3 else none)
  else if st = 1 then (if c = 48 then some 2 else if d then some 3 else none)
  else if st = 2 || st = 3 then
    (if st = 3 && d then some 3 else if c = 46 then some 4
     else if c = 101 || c = 69 then some 6 else none)
  else if st = 4 then (if d then some 5 else none)
  else if st = 5 then
    (if d then some 5 else if c = 101 || c = 69 then some 6 else none)
  else if st = 6 then (if c = 43 || c = 45 then some 7 else if d then some 8 else none)
  else if st = 7 || st = 8 then (if d then some 8 else none)
  else none

def numAccepts (st : UInt8) : Bool := st = 2 || st = 3 || st = 5 || st = 8

/-- Reads the longest prefix the automaton follows; `acc` is the number so far, reversed. -/
def numAux : UInt8 → Bytes → Bytes → Option (Bytes × Bytes)
  | st, [], acc => if numAccepts st then some (Lst.rev acc, []) else none
  | st, c :: rest, acc =>
    match numStep st c with
    | some st' => numAux st' rest (c :: acc)
    | none => if numAccepts st then some (Lst.rev acc, c :: rest) else none

/-! ## Values -/

def maxDepth : Nat := 64

/-- `lit word v bs`: `bs` starts with `word`; `v` and the rest. -/
def lit (word : Bytes) (v : JValue) (bs : Bytes) : Option (JValue × Bytes) :=
  match Bytes.stripPrefix word bs with
  | some rest => some (v, rest)
  | none => none

mutual
/-- A value at nesting depth `d`, after optional whitespace. -/
def value : Nat → Nat → Bytes → Option (JValue × Bytes)
  | 0, _, _ => none
  | f + 1, d, bs =>
    match skipWs bs with
    | [] => none
    | c :: rest =>
      if c = 91 then                                       -- [
        if d < maxDepth then
          match skipWs rest with
          | c2 :: rest2 => if c2 = 93 then some (.arr [], rest2) else arr f (d + 1) rest []
          | [] => none
        else none
      else if c = 123 then                                 -- {
        if d < maxDepth then
          match skipWs rest with
          | c2 :: rest2 => if c2 = 125 then some (.obj [], rest2) else obj f (d + 1) rest []
          | [] => none
        else none
      else if c = 34 then
        match strAux rest [] with
        | some (s, r) => some (.str s, r)
        | none => none
      else if c = 116 then lit b!"rue" (.bool true) rest
      else if c = 102 then lit b!"alse" (.bool false) rest
      else if c = 110 then lit b!"ull" .null rest
      else
        match numAux 0 (c :: rest) [] with
        | some (raw, r) => some (.num raw, r)
        | none => none

/-- Array elements from the first; `acc` holds those read, reversed. -/
def arr : Nat → Nat → Bytes → List JValue → Option (JValue × Bytes)
  | 0, _, _, _ => none
  | f + 1, d, bs, acc =>
    match value f d bs with
    | none => none
    | some (v, r) =>
      match skipWs r with
      | c :: r2 =>
        if c = 44 then arr f d r2 (v :: acc)
        else if c = 93 then some (.arr (Lst.rev (v :: acc)), r2)
        else none
      | [] => none

/-- Object members from the first; `acc` holds those read, reversed. -/
def obj : Nat → Nat → Bytes → List (Bytes × JValue) → Option (JValue × Bytes)
  | 0, _, _, _ => none
  | f + 1, d, bs, acc =>
    match skipWs bs with
    | c :: rest =>
      if c = 34 then
        match strAux rest [] with
        | none => none
        | some (k, r) =>
          match skipWs r with
          | c2 :: r2 =>
            if c2 = 58 then
              match value f d r2 with
              | none => none
              | some (v, r3) =>
                match skipWs r3 with
                | c3 :: r4 =>
                  if c3 = 44 then obj f d r4 ((k, v) :: acc)
                  else if c3 = 125 then some (.obj (Lst.rev ((k, v) :: acc)), r4)
                  else none
                | [] => none
            else none
          | [] => none
      else none
    | [] => none
end

/-- The JSON document `b`, or `none` if `b` is not exactly one JSON value (whitespace around
it allowed). -/
def parse (b : Bytes) : Option JValue :=
  match value (lenAux b 1) 0 b with
  | some (v, rest) =>
    match skipWs rest with
    | [] => some v
    | _ :: _ => none
  | none => none

end Json

/-- The first member named `k`. -/
def lookupKey (k : Bytes) : List (Bytes × JValue) → Option JValue
  | [] => none
  | (k', v) :: rest => if Bytes.beq k k' then some v else lookupKey k rest

/-- The member `k` of an object; `none` for anything else. A repeated name: the first. -/
def JValue.field (v : JValue) (k : Bytes) : Option JValue :=
  match v with
  | .obj kvs => lookupKey k kvs
  | _ => none

/-- Follows object members by name: `v.path [a, b]` is `v.a.b`. -/
def JValue.path : JValue → List Bytes → Option JValue
  | v, [] => some v
  | v, k :: ks =>
    match v.field k with
    | some w => w.path ks
    | none => none
