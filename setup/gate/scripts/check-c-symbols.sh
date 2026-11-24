#!/usr/bin/env bash
# SPDX-License-Identifier: AGPL-3.0-only
# Fails when the gate's generated C calls Lean code that the WebAssembly module will not have.
#
# The wasm links the C that Lean emits for Gate/*.lean against a minimal in-repo runtime only.
# A Lean function the gate does not define itself (an `l_*` / `lp_*` symbol from Init, say
# `l_List_reverse` or `l_instDecidableEqList`) would be a link error there. This script finds
# such calls early: it emits the C of every Gate module (`lake build +Gate.M:c`; the library
# itself has no `c` facet), compiles it with the toolchain's clang, and lists every `l_*`,
# `lp_*` or `initialize_*` symbol referenced but defined by no Gate module. Allowed: the
# initializers of Init and of the compile-time-only GateSyntax module, which the runtime stubs.
#
#   scripts/check-c-symbols.sh      exit 0 and "0 undefined" when the gate is self-contained
set -euo pipefail

here=$(cd "$(dirname "$0")/.." && pwd)
cd "$here"

mods=()
while IFS= read -r f; do
  m=${f%.lean}
  mods+=("+${m//\//.}:c")
done < <(find Gate -name '*.lean' | LC_ALL=C sort)
[ ${#mods[@]} -gt 0 ] || { echo "check-c-symbols: no Gate modules found" >&2; exit 1; }
lake build "${mods[@]}" >/dev/null

prefix=$(lean --print-prefix)
cc="$prefix/bin/leanc"  # the toolchain clang with its own sysroot
out=$(mktemp -d)
trap 'rm -rf "$out"' EXIT

n=0
while IFS= read -r f; do
  n=$((n + 1))
  "$cc" -c -O0 -w -o "$out/$n.o" "$f"
done < <(find .lake/build/ir/Gate -name '*.c' | LC_ALL=C sort)

nm --defined-only "$out"/*.o | awk 'NF == 3 { print $3 }' | LC_ALL=C sort -u > "$out/defined"
nm --undefined-only "$out"/*.o | awk 'NF == 2 { print $2 }' | LC_ALL=C sort -u > "$out/undefined"
printf '%s\n' initialize_Init initialize_gate_GateSyntax >> "$out/defined"
LC_ALL=C sort -u -o "$out/defined" "$out/defined"

LC_ALL=C comm -23 "$out/undefined" "$out/defined" | grep -E '^(l_|lp_|initialize_)' > "$out/missing" || true
runtime=$(LC_ALL=C comm -23 "$out/undefined" "$out/defined" | grep -Evc '^(l_|lp_|initialize_)' || true)

missing=$(wc -l < "$out/missing" | tr -d ' ')
echo "check-c-symbols: $n C files, $runtime runtime (lean_*) symbols for leanrt_min, $missing undefined Lean symbols"
if [ "$missing" -ne 0 ]; then
  sed 's/^/  undefined: /' "$out/missing"
  exit 1
fi
