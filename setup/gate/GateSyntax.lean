-- SPDX-License-Identifier: AGPL-3.0-only
import Lean

/-!
# `b!"…"`: byte-string literals without a run-time `String`

`b!"api.hetzner.cloud"` elaborates, at compile time, to the `List UInt8` literal
`[97, 112, 105, …]`. The gate never holds a `String` at run time; this module is
compile-time only and is not linked into the WebAssembly module.
Only ASCII (0x00–0x7f) is accepted; control bytes are written as escapes (`\n`).
-/

open Lean Elab Term Meta

/-- `b!"text"`: the ASCII bytes of `text` as a `List UInt8` literal. -/
syntax:max (name := byteLit) "b!" str : term

@[term_elab byteLit] def elabByteLit : TermElab := fun stx _ => do
  let some s := stx[1].isStrLit? | throwUnsupportedSyntax
  let mut acc : Expr := mkApp (mkConst ``List.nil [Level.zero]) (mkConst ``UInt8)
  for c in s.toList.reverse do
    let n := c.toNat
    unless n ≤ 0x7f do
      throwErrorAt stx[1] "b!: only ASCII is allowed, got U+{String.ofList (Nat.toDigits 16 n)}"
    let byte ← mkNumeral (mkConst ``UInt8) n
    acc := mkApp3 (mkConst ``List.cons [Level.zero]) (mkConst ``UInt8) byte acc
  return acc
