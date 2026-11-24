#!/usr/bin/env bash
# SPDX-License-Identifier: AGPL-3.0-only
# zbarimg (package zbar-tools) for the setup page's QR tests, on a runner without root.
# Uses the zbarimg on PATH when there is one. Otherwise downloads the package and the
# libraries it needs that the box lacks (apt-get download, no root: apt's lists and cache live
# under $ZBAR_DIR), unpacks them with dpkg -x into $ZBAR_DIR/root and, under GitHub Actions,
# puts them on PATH and LD_LIBRARY_PATH for the later steps. The .deb files stay in
# $ZBAR_DIR/debs, which the workflow caches. Fails loudly when zbarimg still does not run.
set -euo pipefail

if command -v zbarimg >/dev/null 2>&1; then zbarimg --version >/dev/null; exit 0; fi

dir="${ZBAR_DIR:-$HOME/.cache/suslik-zbar}"
root="$dir/root"
mkdir -p "$dir/debs" "$dir/lists/partial" "$dir/cache/archives/partial" "$root"
status="${ZBAR_DPKG_STATUS:-/var/lib/dpkg/status}"   # a test can hide installed packages here
apt=(apt-get -o "Dir::State::Lists=$dir/lists" -o "Dir::Cache=$dir/cache" -o "Dir::State::status=$status"
     -o Debug::NoLocking=1 -o APT::Sandbox::User= -o "Dir::Cache::archives=$dir/cache/archives")

if ! ls "$dir"/debs/zbar-tools_*.deb >/dev/null 2>&1; then
  "${apt[@]}" update -qq
  # What installing zbar-tools would fetch on this box: the package and the libraries it lacks.
  missing=$("${apt[@]}" install --print-uris -qq -y --no-install-recommends zbar-tools \
            | sed -n "s/^'[^']*' \([^_ ]*\)_.*/\1/p")
  echo "ci-zbar: downloading" $missing
  (cd "$dir/debs" && "${apt[@]}" download $missing)
fi
for deb in "$dir"/debs/*.deb; do dpkg -x "$deb" "$root"; done

# The unpacked ImageMagick (zbarimg reads images through it) looks for its coders and config at
# absolute /usr and /etc paths: point it at the prefix instead.
shopt -s nullglob
im=("$root"/usr/lib/*/ImageMagick-[67].*)
if [ "${#im[@]}" -gt 0 ]; then
  export MAGICK_CODER_MODULE_PATH="${im[0]}/modules-Q16/coders"
  export MAGICK_CODER_FILTER_PATH="${im[0]}/modules-Q16/filters"
  cfg=("$root"/etc/ImageMagick-[67] "$root"/usr/lib/*/ImageMagick-[67].*/config-Q16 "$root"/usr/share/ImageMagick-[67])
  MAGICK_CONFIGURE_PATH="$(IFS=:; echo "${cfg[*]}")"
  export MAGICK_CONFIGURE_PATH
fi
export PATH="$root/usr/bin:$PATH"
export LD_LIBRARY_PATH="$root/usr/lib/x86_64-linux-gnu:$root/usr/lib${LD_LIBRARY_PATH:+:$LD_LIBRARY_PATH}"

# Self-check: decode a QR code (25x25 modules for "suslik-zbar-selfcheck", quiet zone, 8x scale),
# as a PGM like the tests feed it. A broken library or image coder fails here, loudly.
rows="1111111000010100101111111 1000001001001001101000001 1011101011010000001011101 1011101010111111001011101 1011101011100000101011101 1000001010111011001000001 1111111010101010101111111 0000000010101010100000000 1011111001001111001111100 1011000101001000100101010 1010011001111101001010111 0100000111010011111000011 0111011100011110011011111 1000000010000100110100110 1010011011011101101011011 1011000001110011100010010 1010001100110001111111101 0000000011101101100011110 1111111001100110101010011 1000001010001100100010011 1011101010001011111111111 1011101011000000101111111 1011101010011001000100101 1000001001110010110101001 1111111010010000011111111"
pgm="$(mktemp --suffix=.pgm)"
python3 - "$pgm" $rows <<'PY'
import sys
out, rows, q, k = sys.argv[1], sys.argv[2:], 4, 8
n = len(rows) + 2 * q
grid = [[0] * n for _ in range(n)]
for y, r in enumerate(rows):
    for x, c in enumerate(r):
        grid[y + q][x + q] = int(c)
with open(out, "wb") as f:
    f.write(b"P5\n%d %d\n255\n" % (n * k, n * k))
    for row in grid:
        line = bytes(0 if v else 255 for v in row for _ in range(k))
        f.write(line * k)
PY
got="$(zbarimg --quiet --raw "$pgm" 2>"$pgm.err")" || got="$got (exit $?: $(head -c 300 "$pgm.err"))"
rm -f "$pgm" "$pgm.err"
if [ "$got" != "suslik-zbar-selfcheck" ]; then
  echo "::error::zbarimg cannot decode the self-check QR code (got: $got)" >&2
  exit 1
fi
if [ -n "${GITHUB_PATH:-}" ]; then
  echo "$root/usr/bin" >> "$GITHUB_PATH"
  {
    echo "LD_LIBRARY_PATH=$LD_LIBRARY_PATH"
    for v in MAGICK_CODER_MODULE_PATH MAGICK_CODER_FILTER_PATH MAGICK_CONFIGURE_PATH; do
      [ -z "${!v:-}" ] || echo "$v=${!v}"
    done
  } >> "$GITHUB_ENV"
fi
echo "ci-zbar: zbarimg $(zbarimg --version) from $root decodes the self-check code"
