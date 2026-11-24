#!/usr/bin/env bash
# SPDX-License-Identifier: AGPL-3.0-only
# Fails when the gate's run-time Lean (Gate/**/*.lean) leaves the subset it is written in.
#
# Banned, outside comments and literals: `partial`, `unsafe`, `implemented_by`, `extern`,
# `opaque` (code Lean would not check, or C the gate does not own); `@[export` outside
# Gate/Wire.lean (the one module the page's host calls); `sorry`, `admit` and `axiom` (an
# unproven theorem); any `set_option debug.…` (e.g. `debug.skipKernelTC`, which the axiom
# check cannot see); `String`, `ToString`, `IO` and any string literal but a `b!"…"` byte
# literal (run-time strings and effects the WebAssembly runtime does not provide). A string
# literal or block comment still open at the end of a file is a violation too.
#
# The scanner knows Lean's comments (nested `/- -/`, `--`), string literals (with escapes;
# raw `r"…"`, `r#"…"#`) and char literals (`'x'`, `'"'`, `'\''`, `'\\'`, `'\x41'`,
# `'\u{41}'`), so none of them can hide code from it or make it skip code.
#
#   scripts/check-subset.sh              exit 0 and a one-line summary when the subset holds
#   scripts/check-subset.sh --self-test  check the scanner against known cases
set -euo pipefail

here=$(cd "$(dirname "$0")/.." && pwd)
cd "$here"

scan=$(cat <<'PY'
import re, sys

WORDS = re.compile(r"\b(partial|unsafe|implemented_by|extern|opaque|sorry|admit|axiom"
                   r"|String|ToString|IO)\b")
EXPORT = re.compile(r"@\[\s*export\b")
# `debug.x`, also written with guillemets: `«debug.x»`, `«debug».x`.
DEBUG = re.compile(r"\bset_option\s+«?debug(»)?\.")
CHAR = re.compile(r"'(?:\\(?:x[0-9a-fA-F]{2}|u\{[0-9a-fA-F]+\}|[^\n])|[^\\'\n])'")
RAW = re.compile(r"r(#*)\"")

def ident_char(c):
    return c.isalnum() or c in "_'!?" or ord(c) > 127

def code_only(text):
    """(code, problems): comments and literal contents blanked (newlines kept), plus
    (offset, message) for string literals other than b!"…" and for unterminated ones."""
    out, problems, i, n = [], [], 0, len(text)
    def blank(s):
        return "".join("\n" if ch == "\n" else " " for ch in s)
    while i < n:
        prev = text[i - 1] if i else "\n"
        if text.startswith("/-", i):
            start, depth, i = i, 1, i + 2
            while i < n and depth:
                if text.startswith("/-", i): depth += 1; i += 2
                elif text.startswith("-/", i): depth -= 1; i += 2
                else: i += 1
            if depth:
                problems.append((start, "block comment not closed"))
            out.append(blank(text[start:i]))
        elif text.startswith("--", i):
            j = text.find("\n", i)
            j = n if j < 0 else j
            out.append(blank(text[i:j])); i = j
        elif text[i] == "'" and not ident_char(prev) and CHAR.match(text, i):
            m = CHAR.match(text, i)
            out.append("'" + blank(m.group(0)[1:-1]) + "'"); i = m.end()
        elif text[i] == "r" and (not ident_char(prev) or text[max(0, i - 2):i] == "b!") \
                and RAW.match(text, i):
            m = RAW.match(text, i)
            end = text.find("\"" + m.group(1), m.end())
            byte_lit = text[max(0, i - 2):i] == "b!"
            if not byte_lit:
                problems.append((i, "string literal (only b!\"…\" is allowed)"))
            if end < 0:
                problems.append((i, "string literal not closed"))
                end = n
            else:
                end += 1 + len(m.group(1))
            out.append(blank(text[i:end])); i = end
        elif text[i] == "\"":
            start = i
            if text[max(0, i - 2):i] != "b!":
                problems.append((i, "string literal (only b!\"…\" is allowed)"))
            i += 1
            while i < n and text[i] != "\"":
                i += 2 if text[i] == "\\" else 1
            if i >= n:
                problems.append((start, "string literal not closed"))
            i = min(i + 1, n)
            out.append("\"" + blank(text[start + 1:i - 1]) + "\"")
        else:
            out.append(text[i]); i += 1
    return "".join(out), problems

def violations(name, text):
    code, problems = code_only(text)
    found = list(problems)
    for m in WORDS.finditer(code):
        found.append((m.start(), m.group(0) + " is outside the gate subset"))
    for m in DEBUG.finditer(code):
        found.append((m.start(), "set_option debug.* is outside the gate subset"))
    if name != "Gate/Wire.lean":
        for m in EXPORT.finditer(code):
            found.append((m.start(), "@[export outside Gate/Wire.lean"))
    return sorted((text.count("\n", 0, off) + 1, msg) for off, msg in found)

SELF_TEST = [
    # (source, expected number of violations)
    ("def a : Nat := 1\n", 0),
    ("/- sorry /- nested IO -/ partial -/\n-- unsafe String\ndef a := 1\n", 0),
    ('def b : List UInt8 := b!"sorry IO \\" unsafe"\n', 0),
    ('def b : List UInt8 := b!r"a\\"\ntheorem t : True := sorry\n', 1),
    ("theorem t : True := sorry\n", 1),
    ("theorem t : True := by admit\n", 1),
    ("axiom bad : False\n", 1),
    ("partial def f : Nat → Nat := f\n", 1),
    ("@[implemented_by g] def f := 1\n", 1),
    ("@[extern \"x\"] opaque f : Nat\n", 3),
    ("@[export foo] def f := 1\n", 1),
    ("set_option debug.skipKernelTC true in\ntheorem t : 1 = 1 := rfl\n", 1),
    ("set_option «debug.skipKernelTC» true in\ntheorem t : 1 = 1 := rfl\n", 1),
    ("set_option «debug».skipKernelTC true in\ntheorem t : 1 = 1 := rfl\n", 1),
    ("set_option\n  debug.skipKernelTC true in\ntheorem t : 1 = 1 := rfl\n", 1),
    ("def s := \"plain\"\n", 1),
    ("def s := s!\"{sorry}\"\n", 1),
    ("def s := r#\"x\"#\n", 1),
    ("def f (x : String) := x\n", 1),
    ("instance : ToString Nat := ⟨fun _ => b!\"\"⟩\n", 1),
    ("def m : IO Unit := pure ()\n", 1),
    # char literals do not open strings, and primes in names are not char literals
    ("def q : UInt8 := '\"'.toNat.toUInt8\ntheorem t : True := sorry\n", 1),
    ("def q := '\\''\ntheorem t : True := sorry\n", 1),
    ("def q := '\\\\'\ntheorem t : True := sorry\n", 1),
    ("def q := 'x'\ndef r := '\\x41'\ndef u := '\\u{41}'\n", 0),
    ("theorem t (h' : 1 = 1) (s' : Nat) : s' = s' := rfl\ntheorem u : True := sorry\n", 1),
    # unterminated literals and comments
    ("def a := 1\n/- open\ntheorem t : True := sorry\n", 1),
    ('def b := b!"open\ntheorem t : True := sorry\n', 1),
]

if sys.argv[1:] == ["--self-test"]:
    bad = 0
    for src, want in SELF_TEST:
        got = violations("Gate/X.lean", src)
        if len(got) != want:
            print(f"self-test: expected {want}, got {got} for {src!r}")
            bad += 1
    print(f"check-subset self-test: {len(SELF_TEST)} cases, {bad} failed")
    sys.exit(1 if bad else 0)

files = [l.strip() for l in sys.stdin if l.strip()]
bad = 0
for f in files:
    for line, msg in violations(f, open(f, encoding="utf-8").read()):
        print(f"{f}:{line}: {msg}")
        bad += 1
print(f"check-subset: {len(files)} files, {bad} violations")
sys.exit(1 if bad else 0)
PY
)

if [ "${1:-}" = "--self-test" ]; then
  python3 -I -c "$scan" --self-test < /dev/null
else
  python3 -I -c "$scan" --self-test < /dev/null > /dev/null || {
    echo "check-subset: the scanner fails its own self-test; run with --self-test" >&2; exit 1; }
  find Gate -name '*.lean' | LC_ALL=C sort | python3 -I -c "$scan"
fi
