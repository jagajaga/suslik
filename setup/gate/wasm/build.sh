#!/usr/bin/env bash
# SPDX-License-Identifier: AGPL-3.0-only
# Builds the gate's WebAssembly module, .lake/build/gate.wasm, with no imports, and writes the
# page's connect-src directive to .lake/build/connect-src.txt (`lake exe gate-csp`).
#
# The module is the C that Lean emits for Gate.Wire and the Gate modules it imports, compiled
# with wasi-sdk's clang and linked against wasm/leanrt_min.c (the minimal Lean runtime) and
# wasm/glue.c (the exports). Gate/Proofs.lean is not linked: nothing at run time imports it, and
# its C needs closure arities the runtime does not provide.
#
# The toolchain is wasi-sdk as pinned in wasm/TOOLCHAIN, its tarball checked by sha256:
#   - WASI_SDK=/path/to/sdk: an SDK unpacked by this script, which leaves the tarball's sha256
#     in $WASI_SDK/.tarball-sha256; any other directory is refused;
#   - otherwise the cache, ${SUSLIK_WASI_SDK_CACHE:-${XDG_CACHE_HOME:-~/.cache}/suslik-wasi-sdk}:
#     the tarball is downloaded to dl/ if missing, checked, and unpacked to x/.
# A tarball whose sha256 differs is refused, never used.
#
# Before linking, every undefined Lean symbol (`l_*`, `lp_*`, `initialize_*`) fails the build
# by name (scripts/check-c-symbols.sh, then again on the objects actually linked); a missing
# runtime symbol fails the link, since nothing may become an import.
#
#   wasm/build.sh      exit 0 with .lake/build/gate.wasm and .lake/build/connect-src.txt
set -euo pipefail

here=$(cd "$(dirname "$0")/.." && pwd)
cd "$here"

toolchain_value() {
  sed -n "s/^$1=//p" wasm/TOOLCHAIN
}
version=$(toolchain_value WASI_SDK_VERSION)
tarball=$(toolchain_value WASI_SDK_TARBALL)
url=$(toolchain_value WASI_SDK_URL)
sha=$(toolchain_value WASI_SDK_SHA256)
[ -n "$version" ] && [ -n "$tarball" ] && [ -n "$url" ] && [ ${#sha} -eq 64 ] || {
  echo "build.sh: wasm/TOOLCHAIN is incomplete" >&2; exit 1; }

# ---- The toolchain ---------------------------------------------------------------------------

if [ -n "${WASI_SDK:-}" ]; then
  stamp=$(cat "$WASI_SDK/.tarball-sha256" 2>/dev/null || true)
  if [ "$stamp" != "$sha" ]; then
    echo "build.sh: WASI_SDK=$WASI_SDK was not unpacked from $tarball with sha256 $sha" >&2
    echo "build.sh: unset WASI_SDK to use the checked cache" >&2
    exit 1
  fi
else
  cache=${SUSLIK_WASI_SDK_CACHE:-${XDG_CACHE_HOME:-$HOME/.cache}/suslik-wasi-sdk}
  mkdir -p "$cache/dl" "$cache/x"
  if [ ! -f "$cache/dl/$tarball" ]; then
    echo "build.sh: downloading $url" >&2
    curl -fsSL --retry 3 -o "$cache/dl/$tarball.part" "$url"
    mv "$cache/dl/$tarball.part" "$cache/dl/$tarball"
  fi
  got=$(sha256sum "$cache/dl/$tarball" | cut -d' ' -f1)
  if [ "$got" != "$sha" ]; then
    echo "build.sh: $cache/dl/$tarball has sha256 $got, wasm/TOOLCHAIN pins $sha; refusing it" >&2
    exit 1
  fi
  WASI_SDK="$cache/x/${tarball%.tar.gz}"
  if [ "$(cat "$WASI_SDK/.tarball-sha256" 2>/dev/null || true)" != "$sha" ]; then
    rm -rf "$WASI_SDK" "$cache/x/.unpack"
    mkdir -p "$cache/x/.unpack"
    tar -xzf "$cache/dl/$tarball" -C "$cache/x/.unpack"
    mv "$cache/x/.unpack/${tarball%.tar.gz}" "$WASI_SDK"
    rmdir "$cache/x/.unpack"
    printf '%s\n' "$sha" > "$WASI_SDK/.tarball-sha256"
  fi
fi
cc="$WASI_SDK/bin/clang"
nm="$WASI_SDK/bin/llvm-nm"
[ -x "$cc" ] && [ -x "$nm" ] || { echo "build.sh: no clang/llvm-nm in $WASI_SDK/bin" >&2; exit 1; }
case "$(head -n 1 "$WASI_SDK/VERSION" 2>/dev/null)" in
  "$version".*) ;;
  *) echo "build.sh: $WASI_SDK is not wasi-sdk $version" >&2; exit 1 ;;
esac

# ---- The gate's C ---------------------------------------------------------------------------

# Emits every Gate module's C and fails naming any Lean symbol the gate does not define.
scripts/check-c-symbols.sh

ir=.lake/build/ir
# The modules Gate.Wire imports, transitively, from the initializers each C file declares.
mods=()
todo=(Gate_Wire)
while [ ${#todo[@]} -gt 0 ]; do
  m=${todo[0]}
  todo=("${todo[@]:1}")
  case " ${mods[*]:-} " in *" $m "*) continue ;; esac
  mods+=("$m")
  f="$ir/${m//_//}.c"
  [ -f "$f" ] || { echo "build.sh: no C for $m ($f)" >&2; exit 1; }
  while IFS= read -r dep; do
    [ "$dep" = GateSyntax ] || todo+=("$dep")  # compile time only; leanrt_min stubs it
  done < <(sed -n 's/^lean_object\* initialize_gate_\([A-Za-z0-9_]*\)(uint8_t builtin);$/\1/p' "$f")
done
case " ${mods[*]} " in *" Gate_Proofs "*)
  echo "build.sh: Gate.Proofs is imported at run time; it must not be" >&2; exit 1 ;;
esac

out=.lake/build/wasm
rm -rf "$out"
mkdir -p "$out"
include="$(lean --print-prefix)/include"
# LEAN_EMSCRIPTEN selects lean.h's 32-bit LEAN_SCALAR_PTR_LITERAL, the scalar fields of a static
# constructor (`State.init`'s flags): without it each 8-byte literal is cast to one 4-byte pointer,
# its upper half dropped, and a flag past the first 8 scalar bytes is read from beyond the object.
# lean.h uses the macro for nothing else.
cflags=(--target=wasm32-wasip1 -O2 -I "$include" -DNDEBUG -DLEAN_EMSCRIPTEN -fno-exceptions
  -ffunction-sections -fdata-sections -Wno-unused-command-line-argument)

objs=()
for m in "${mods[@]}"; do
  "$cc" "${cflags[@]}" -w -c -o "$out/$m.o" "$ir/${m//_//}.c"
  objs+=("$out/$m.o")
done
for f in leanrt_min glue; do
  "$cc" "${cflags[@]}" -Wall -Wextra -Werror -c -o "$out/$f.o" "wasm/$f.c"
  objs+=("$out/$f.o")
done

# The objects linked must define every Lean symbol they use.
"$nm" --defined-only "${objs[@]}" | awk 'NF == 3 { print $3 }' | LC_ALL=C sort -u > "$out/defined"
"$nm" --undefined-only "${objs[@]}" | awk 'NF == 2 { print $2 }' | LC_ALL=C sort -u > "$out/undefined"
LC_ALL=C comm -23 "$out/undefined" "$out/defined" > "$out/missing"
if grep -E '^(l_|lp_|initialize_)' "$out/missing" > "$out/missing-lean"; then
  echo "build.sh: Lean symbols used but not defined by the gate:" >&2
  sed 's/^/  /' "$out/missing-lean" >&2
  exit 1
fi

"$cc" --target=wasm32-wasip1 -O2 -mexec-model=reactor -nostartfiles \
  -Wl,--no-entry -Wl,--gc-sections -Wl,-z,stack-size=8388608 \
  -Wl,--export=gate_init,--export=gate_alloc,--export=gate_step,--export=gate_reset \
  -Wl,--strip-all -o .lake/build/gate.wasm "${objs[@]}"

lake exe gate-csp > .lake/build/connect-src.txt

echo "build.sh: .lake/build/gate.wasm ($(wc -c < .lake/build/gate.wasm) bytes, ${#mods[@]} Gate modules), .lake/build/connect-src.txt"
