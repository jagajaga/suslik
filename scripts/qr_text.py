# SPDX-License-Identifier: AGPL-3.0-only
"""A small QR Code encoder for the terminal (ISO/IEC 18004): byte mode, error correction level M,
versions 1 to 10, all eight masks scored by the standard penalty rules.

The same encoder as the setup page's setup/src/qr.js, line for line, so the terminal's done screen
shows the same symbol the page draws (tests/test_qr_text.py decodes it with zbar). Stdlib only.

    matrix(text) -> list of rows of bools (True: a dark module)
    render(matrix) -> text that draws it in a terminal, two rows of modules per line
"""
from __future__ import annotations

# Per version (index 1..10): (ecc codewords per block, ((block count, data codewords per block), ...)).
M_BLOCKS = [
    None,
    (10, ((1, 16),)),
    (16, ((1, 28),)),
    (26, ((1, 44),)),
    (18, ((2, 32),)),
    (24, ((2, 43),)),
    (16, ((4, 27),)),
    (18, ((4, 31),)),
    (22, ((2, 38), (2, 39))),
    (22, ((3, 36), (2, 37))),
    (26, ((4, 43), (1, 44))),
]
ALIGNMENT = [None, [], [6, 18], [6, 22], [6, 26], [6, 30], [6, 34], [6, 22, 38], [6, 24, 42], [6, 26, 46],
             [6, 28, 50]]
MAX_VERSION = 10

EXP = [0] * 512
LOG = [0] * 256
_x = 1
for _i in range(255):
    EXP[_i] = _x
    LOG[_x] = _i
    _x <<= 1
    if _x & 0x100:
        _x ^= 0x11D
for _i in range(255, 512):
    EXP[_i] = EXP[_i - 255]


class TooLong(ValueError):
    """More than a version-10 symbol holds."""


def _mul(a: int, b: int) -> int:
    return 0 if a == 0 or b == 0 else EXP[LOG[a] + LOG[b]]


def rs_ecc(data: list[int], n: int) -> list[int]:
    """Reed-Solomon remainder of `data` over GF(256) (polynomial 0x11D): `n` check bytes."""
    gen = [1]
    for i in range(n):
        nxt = [0] * (len(gen) + 1)
        for j, g in enumerate(gen):
            nxt[j] ^= g
            nxt[j + 1] ^= _mul(g, EXP[i])
        gen = nxt
    rem = [0] * n
    for byte in data:
        factor = byte ^ rem.pop(0)
        rem.append(0)
        for i in range(n):
            rem[i] ^= _mul(gen[i + 1], factor)
    return rem


def _capacity(version: int) -> int:
    return sum(count * size for count, size in M_BLOCKS[version][1])


def _count_bits(version: int) -> int:
    return 8 if version <= 9 else 16


def pick_version(length: int) -> int:
    for v in range(1, MAX_VERSION + 1):
        if 4 + _count_bits(v) + 8 * length <= 8 * _capacity(v):
            return v
    raise TooLong("QR payload too long (more than version 10 holds)")


def _data_codewords(data: bytes, version: int) -> list[int]:
    bits: list[int] = []

    def put(value: int, count: int) -> None:
        for i in range(count - 1, -1, -1):
            bits.append((value >> i) & 1)
    put(0b0100, 4)
    put(len(data), _count_bits(version))
    for b in data:
        put(b, 8)
    cap = 8 * _capacity(version)
    put(0, min(4, cap - len(bits)))
    while len(bits) % 8:
        bits.append(0)
    out = []
    for i in range(0, len(bits), 8):
        b = 0
        for j in range(8):
            b = (b << 1) | bits[i + j]
        out.append(b)
    pad = 0xEC
    while len(out) < _capacity(version):
        out.append(pad)
        pad ^= 0xEC ^ 0x11
    return out


def _interleave(data: list[int], version: int) -> list[int]:
    ecc_len, groups = M_BLOCKS[version]
    blocks, pos = [], 0
    for count, size in groups:
        for _ in range(count):
            block = data[pos:pos + size]
            pos += size
            blocks.append((block, rs_ecc(block, ecc_len)))
    out = []
    longest = max(len(b) for b, _ in blocks)
    for i in range(longest):
        out += [b[i] for b, _ in blocks if i < len(b)]
    for i in range(ecc_len):
        out += [e[i] for _, e in blocks]
    return out


def _bch(value: int, poly: int, degree: int) -> int:
    rem = value
    for _ in range(degree):
        rem = (rem << 1) ^ ((rem >> (degree - 1)) * poly)
    return (value << degree) | rem


def _draw_format(modules, is_function, mask: int) -> None:
    size = len(modules)
    bits = _bch(mask, 0x537, 10) ^ 0x5412        # level M is 00, so the 5 data bits are the mask

    def put(x, y, dark):
        modules[y][x] = dark
        is_function[y][x] = True

    def bit(i):
        return (bits >> i) & 1 == 1
    for i in range(6):
        put(8, i, bit(i))
    put(8, 7, bit(6))
    put(8, 8, bit(7))
    put(7, 8, bit(8))
    for i in range(9, 15):
        put(14 - i, 8, bit(i))
    for i in range(8):
        put(size - 1 - i, 8, bit(i))
    for i in range(8, 15):
        put(8, size - 15 + i, bit(i))
    put(8, size - 8, True)


def _draw_function_patterns(version: int, modules, is_function) -> None:
    size = len(modules)

    def put(x, y, dark):
        modules[y][x] = dark
        is_function[y][x] = True
    for i in range(size):
        put(6, i, i % 2 == 0)
        put(i, 6, i % 2 == 0)

    def finder(cx, cy):
        for dy in range(-4, 5):
            for dx in range(-4, 5):
                x, y = cx + dx, cy + dy
                if 0 <= x < size and 0 <= y < size:
                    dist = max(abs(dx), abs(dy))
                    put(x, y, dist not in (2, 4))
    finder(3, 3)
    finder(size - 4, 3)
    finder(3, size - 4)
    align = ALIGNMENT[version]
    last = len(align) - 1
    for i in range(len(align)):
        for j in range(len(align)):
            if (i, j) in ((0, 0), (0, last), (last, 0)):
                continue
            for dy in range(-2, 3):
                for dx in range(-2, 3):
                    put(align[i] + dx, align[j] + dy, max(abs(dx), abs(dy)) != 1)
    _draw_format(modules, is_function, 0)
    if version >= 7:
        bits = _bch(version, 0x1F25, 12)
        for i in range(18):
            dark = (bits >> i) & 1 == 1
            a, b = size - 11 + i % 3, i // 3
            put(a, b, dark)
            put(b, a, dark)


def _place(codewords: list[int], modules, is_function) -> None:
    size = len(modules)
    i = 0
    right = size - 1
    while right >= 1:
        if right == 6:
            right = 5
        for vert in range(size):
            for j in range(2):
                x = right - j
                upward = ((right + 1) & 2) == 0
                y = size - 1 - vert if upward else vert
                if not is_function[y][x] and i < len(codewords) * 8:
                    modules[y][x] = (codewords[i >> 3] >> (7 - (i & 7))) & 1 == 1
                    i += 1
        right -= 2


MASKS = [
    lambda x, y: (x + y) % 2 == 0,
    lambda x, y: y % 2 == 0,
    lambda x, y: x % 3 == 0,
    lambda x, y: (x + y) % 3 == 0,
    lambda x, y: (x // 3 + y // 2) % 2 == 0,
    lambda x, y: (x * y) % 2 + (x * y) % 3 == 0,
    lambda x, y: ((x * y) % 2 + (x * y) % 3) % 2 == 0,
    lambda x, y: ((x + y) % 2 + (x * y) % 3) % 2 == 0,
]


def _apply_mask(modules, is_function, mask: int) -> None:
    f = MASKS[mask]
    for y, row in enumerate(modules):
        for x in range(len(row)):
            if not is_function[y][x] and f(x, y):
                row[x] = not row[x]


def _penalty(modules) -> int:
    size = len(modules)
    score = 0
    lines = []
    for a in range(size):
        lines.append("".join("1" if d else "0" for d in modules[a]))
        lines.append("".join("1" if row[a] else "0" for row in modules))
    for line in lines:
        prev, run = "", 0
        for c in line:
            if c == prev:
                run += 1
                continue
            if run >= 5:
                score += 3 + (run - 5)
            prev, run = c, 1
        if run >= 5:
            score += 3 + (run - 5)
        for pat in ("10111010000", "00001011101"):
            i = line.find(pat)
            while i != -1:
                score += 40
                i = line.find(pat, i + 1)
    for y in range(size - 1):
        for x in range(size - 1):
            c = modules[y][x]
            if c == modules[y][x + 1] == modules[y + 1][x] == modules[y + 1][x + 1]:
                score += 3
    dark = sum(d for row in modules for d in row)
    total = size * size
    off = abs(dark * 20 - total * 10)
    score += 10 * (-(-off // total) - 1)
    return score


def matrix(text: str) -> list[list[bool]]:
    """The QR symbol for `text` (UTF-8, byte mode, level M, smallest version 1..10) as rows of dark modules."""
    data = text.encode("utf-8")
    version = pick_version(len(data))
    size = version * 4 + 17
    modules = [[False] * size for _ in range(size)]
    is_function = [[False] * size for _ in range(size)]
    _draw_function_patterns(version, modules, is_function)
    _place(_interleave(_data_codewords(data, version), version), modules, is_function)
    best, best_score = 0, None
    for mask in range(8):
        _apply_mask(modules, is_function, mask)
        _draw_format(modules, is_function, mask)
        score = _penalty(modules)
        if best_score is None or score < best_score:
            best, best_score = mask, score
        _apply_mask(modules, is_function, mask)
    _apply_mask(modules, is_function, best)
    _draw_format(modules, is_function, best)
    return modules


def render(rows: list[list[bool]], quiet: int = 2, indent: str = "  ") -> str:
    """Dark modules as dark, two rows per text line with half blocks, inside a light quiet zone.

    The light modules are the full and half blocks and the dark ones are spaces: on the dark terminals
    servers are usually reached from, that draws dark modules on a light symbol, as a camera expects. On a
    light terminal the symbol comes out inverted, which most phone cameras still read."""
    size = len(rows)
    span = size + 2 * quiet

    def dark(x, y):
        x, y = x - quiet, y - quiet
        return 0 <= x < size and 0 <= y < size and rows[y][x]
    out = []
    for y in range(0, span, 2):
        line = []
        for x in range(span):
            top, bottom = not dark(x, y), (y + 1 < span and not dark(x, y + 1))
            line.append("█" if top and bottom else "▀" if top else "▄" if bottom else " ")
        out.append(indent + "".join(line))
    return "\n".join(out)
