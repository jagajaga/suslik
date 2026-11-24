-- SPDX-License-Identifier: AGPL-3.0-only
import Gate.Csp

/-! `lake exe gate-csp`: prints the page's `connect-src` directive, newline-terminated. -/

def main : IO Unit :=
  IO.print (String.ofList ((renderDirective connectSrc).map (fun b => Char.ofNat b.toNat)) ++ "\n")
