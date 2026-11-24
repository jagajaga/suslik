-- SPDX-License-Identifier: AGPL-3.0-only
import GateSyntax

/-!
# Bytes and the gate's own list helpers

The gate's run-time code is compiled to C and then to a WebAssembly module that links
against a minimal runtime only, so it may not call into Lean's `Init` library: `++`,
`List.map`, `List.reverse`, the `DecidableEq (List _)` instance and friends compile to
`Init` symbols that the module does not have. Everything the gate needs on lists is
defined here instead, tail-recursive, with a lemma tying each one to its `Init`
counterpart so that proofs can use `Init`'s library.
-/

/-- Byte strings. `b!"…"` (see `GateSyntax`) writes ASCII literals of this type. -/
abbrev Bytes := List UInt8

/-! ## Generic lists -/

namespace Lst

/-- `revAppend xs acc` is `xs` reversed, then `acc`. -/
def revAppend {α : Type} : List α → List α → List α
  | [], acc => acc
  | x :: xs, acc => revAppend xs (x :: acc)

def rev {α : Type} (xs : List α) : List α := revAppend xs []

/-- `append xs ys` is `xs` then `ys` (the gate's `++`). -/
def append {α : Type} (xs ys : List α) : List α := revAppend (rev xs) ys

def mapRevAux {α β : Type} (f : α → β) : List α → List β → List β
  | [], acc => acc
  | x :: xs, acc => mapRevAux f xs (f x :: acc)

def map {α β : Type} (f : α → β) (xs : List α) : List β := rev (mapRevAux f xs [])

def any {α : Type} (p : α → Bool) : List α → Bool
  | [] => false
  | x :: xs => if p x then true else any p xs

theorem revAppend_eq {α : Type} (xs acc : List α) : revAppend xs acc = xs.reverse ++ acc := by
  induction xs generalizing acc with
  | nil => rfl
  | cons x xs ih => simp [revAppend, ih]

@[simp] theorem rev_eq {α : Type} (xs : List α) : rev xs = xs.reverse := by
  simp [rev, revAppend_eq]

@[simp] theorem append_eq {α : Type} (xs ys : List α) : append xs ys = xs ++ ys := by
  simp [append, revAppend_eq]

theorem mapRevAux_eq {α β : Type} (f : α → β) (xs : List α) (acc : List β) :
    mapRevAux f xs acc = (xs.map f).reverse ++ acc := by
  induction xs generalizing acc with
  | nil => rfl
  | cons x xs ih => simp [mapRevAux, ih]

@[simp] theorem map_eq {α β : Type} (f : α → β) (xs : List α) : map f xs = xs.map f := by
  simp [map, mapRevAux_eq]

@[simp] theorem any_eq_true {α : Type} (p : α → Bool) (xs : List α) :
    any p xs = true ↔ ∃ x ∈ xs, p x = true := by
  induction xs with
  | nil => simp [any]
  | cons x xs ih => by_cases h : p x = true <;> simp [any, h, ih]

end Lst

/-! ## Byte strings -/

namespace Bytes

/-- Equality of byte strings, own code. -/
def beq : Bytes → Bytes → Bool
  | [], [] => true
  | a :: as, b :: bs => if a = b then beq as bs else false
  | _, _ => false

/-- `isPrefixOf p xs`: `xs` starts with `p`. -/
def isPrefixOf : Bytes → Bytes → Bool
  | [], _ => true
  | a :: as, b :: bs => if a = b then isPrefixOf as bs else false
  | _ :: _, [] => false

/-- `isSuffixOf s xs`: `xs` ends with `s`. -/
def isSuffixOf (s xs : Bytes) : Bool := isPrefixOf (Lst.rev s) (Lst.rev xs)

/-- `stripPrefix p xs`: `some rest` when `xs = p ++ rest`, else `none`. -/
def stripPrefix : Bytes → Bytes → Option Bytes
  | [], xs => some xs
  | a :: as, b :: bs => if a = b then stripPrefix as bs else none
  | _ :: _, [] => none

/-- `stripSuffix s xs`: `some front` when `xs = front ++ s`, else `none`. -/
def stripSuffix (s xs : Bytes) : Option Bytes :=
  match stripPrefix (Lst.rev s) (Lst.rev xs) with
  | some r => some (Lst.rev r)
  | none => none

/-- `joinAux sep xs acc`: `acc` holds the output so far, reversed. -/
def joinAux (sep : Bytes) : List Bytes → Bytes → Bytes
  | [], acc => acc
  | x :: xs, acc => joinAux sep xs (Lst.revAppend x (Lst.revAppend sep acc))

/-- `join sep xs`: the elements of `xs` with `sep` between them. -/
def join (sep : Bytes) : List Bytes → Bytes
  | [] => []
  | x :: xs => Lst.rev (joinAux sep xs (Lst.rev x))

theorem beq_eq_true (a b : Bytes) : beq a b = true ↔ a = b := by
  induction a generalizing b with
  | nil => cases b <;> simp [beq]
  | cons x xs ih =>
    cases b with
    | nil => simp [beq]
    | cons y ys => by_cases h : x = y <;> simp [beq, h, ih]

theorem beq_comm (a b : Bytes) : beq a b = beq b a := by
  apply Bool.eq_iff_iff.mpr
  simp only [beq_eq_true]
  exact ⟨Eq.symm, Eq.symm⟩

theorem isPrefixOf_eq_true (p xs : Bytes) : isPrefixOf p xs = true ↔ ∃ t, xs = p ++ t := by
  induction p generalizing xs with
  | nil => simp [isPrefixOf]
  | cons a as ih =>
    cases xs with
    | nil => simp [isPrefixOf]
    | cons b bs =>
      by_cases h : a = b
      · subst h; simp [isPrefixOf, ih]
      · simp [isPrefixOf, h]; intro hb; exact absurd hb.symm h

theorem isSuffixOf_eq_true (s xs : Bytes) : isSuffixOf s xs = true ↔ ∃ f, xs = f ++ s := by
  simp only [isSuffixOf, Lst.rev_eq, isPrefixOf_eq_true]
  constructor
  · rintro ⟨t, ht⟩
    refine ⟨t.reverse, ?_⟩
    have := congrArg List.reverse ht
    simpa using this
  · rintro ⟨f, rfl⟩
    exact ⟨f.reverse, by simp⟩

theorem stripPrefix_eq_some (p xs r : Bytes) : stripPrefix p xs = some r ↔ xs = p ++ r := by
  induction p generalizing xs with
  | nil => simp [stripPrefix, eq_comm]
  | cons a as ih =>
    cases xs with
    | nil => simp [stripPrefix]
    | cons b bs =>
      by_cases h : a = b
      · subst h; simp [stripPrefix, ih]
      · simp [stripPrefix, h]; intro hb; exact absurd hb.symm h

theorem stripSuffix_eq_some (s xs f : Bytes) : stripSuffix s xs = some f ↔ xs = f ++ s := by
  unfold stripSuffix
  split
  · rename_i r hr
    rw [stripPrefix_eq_some, Lst.rev_eq, Lst.rev_eq] at hr
    simp only [Option.some.injEq, Lst.rev_eq]
    constructor
    · rintro rfl
      have := congrArg List.reverse hr
      simpa using this
    · rintro rfl
      rw [List.reverse_append] at hr
      have := List.append_cancel_left hr
      subst this
      simp
  · rename_i hn
    simp only [reduceCtorEq, false_iff]
    rintro rfl
    have := (stripPrefix_eq_some (Lst.rev s) (Lst.rev (f ++ s)) f.reverse).mpr (by simp)
    rw [hn] at this
    cases this

end Bytes
