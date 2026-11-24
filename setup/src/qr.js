// SPDX-License-Identifier: AGPL-3.0-only
// A small QR Code encoder (ISO/IEC 18004): byte mode, error correction level M,
// versions 1 to 10, all eight masks scored by the standard penalty rules.

// Per version (index 1..10): [ecc codewords per block, [[block count, data codewords per block], ...]].
const QR_M_BLOCKS = [
  null,
  [10, [[1, 16]]],
  [16, [[1, 28]]],
  [26, [[1, 44]]],
  [18, [[2, 32]]],
  [24, [[2, 43]]],
  [16, [[4, 27]]],
  [18, [[4, 31]]],
  [22, [[2, 38], [2, 39]]],
  [22, [[3, 36], [2, 37]]],
  [26, [[4, 43], [1, 44]]],
];
const QR_ALIGNMENT = [null, [], [6, 18], [6, 22], [6, 26], [6, 30], [6, 34], [6, 22, 38], [6, 24, 42], [6, 26, 46], [6, 28, 50]];
const QR_MAX_VERSION = 10;

const QR_EXP = new Array(512);
const QR_LOG = new Array(256);
(() => {
  let x = 1;
  for (let i = 0; i < 255; i++) {
    QR_EXP[i] = x;
    QR_LOG[x] = i;
    x <<= 1;
    if (x & 0x100) x ^= 0x11d;
  }
  for (let i = 255; i < 512; i++) {
    const back = i - 255;
    QR_EXP[i] = QR_EXP[back];
  }
})();

function qrGfMul(a, b) {
  if (a === 0 || b === 0) return 0;
  const sum = QR_LOG[a] + QR_LOG[b];
  return QR_EXP[sum];
}

// Reed-Solomon remainder of `data` over GF(256) (polynomial 0x11D): `n` check bytes.
export function rsEcc(data, n) {
  let gen = [1];
  for (let i = 0; i < n; i++) {
    const next = new Array(gen.length + 1).fill(0);
    for (let j = 0; j < gen.length; j++) {
      const up = j + 1;
      next[j] ^= gen[j];
      next[up] ^= qrGfMul(gen[j], QR_EXP[i]);
    }
    gen = next;
  }
  const rem = new Array(n).fill(0);
  for (const byte of data) {
    const factor = byte ^ rem.shift();
    rem.push(0);
    for (let i = 0; i < n; i++) {
      const g = i + 1;
      rem[i] ^= qrGfMul(gen[g], factor);
    }
  }
  return rem;
}

function qrDataCapacity(version) {
  return QR_M_BLOCKS[version][1].reduce((sum, [count, size]) => sum + count * size, 0);
}

function qrCountBits(version) {
  return version <= 9 ? 8 : 16;
}

function qrPickVersion(byteLength) {
  for (let v = 1; v <= QR_MAX_VERSION; v++) {
    if (4 + qrCountBits(v) + 8 * byteLength <= 8 * qrDataCapacity(v)) return v;
  }
  throw new Error('QR payload too long (more than version 10 holds)');
}

function qrDataCodewords(bytes, version) {
  const bits = [];
  const put = (value, count) => {
    for (let i = count - 1; i >= 0; i--) bits.push((value >>> i) & 1);
  };
  put(0b0100, 4);
  put(bytes.length, qrCountBits(version));
  for (const b of bytes) put(b, 8);
  const capBits = 8 * qrDataCapacity(version);
  put(0, Math.min(4, capBits - bits.length));
  while (bits.length % 8 !== 0) bits.push(0);
  const out = [];
  for (let i = 0; i < bits.length; i += 8) {
    let b = 0;
    for (let j = 0; j < 8; j++) {
      const at = i + j;
      b = (b << 1) | bits[at];
    }
    out.push(b);
  }
  for (let pad = 0xec; out.length < qrDataCapacity(version); pad ^= 0xec ^ 0x11) out.push(pad);
  return out;
}

function qrInterleave(data, version) {
  const [eccLen, groups] = QR_M_BLOCKS[version];
  const blocks = [];
  let pos = 0;
  for (const [count, size] of groups) {
    for (let i = 0; i < count; i++) {
      const block = data.slice(pos, pos + size);
      pos += size;
      blocks.push({ data: block, ecc: rsEcc(block, eccLen) });
    }
  }
  const out = [];
  const longest = Math.max(...blocks.map((b) => b.data.length));
  for (let i = 0; i < longest; i++) for (const b of blocks) if (i < b.data.length) out.push(b.data[i]);
  for (let i = 0; i < eccLen; i++) for (const b of blocks) out.push(b.ecc[i]);
  return out;
}

function qrBchBits(value, poly, degree) {
  let rem = value;
  for (let i = 0; i < degree; i++) rem = (rem << 1) ^ ((rem >>> (degree - 1)) * poly);
  return (value << degree) | rem;
}

function qrDrawFunctionPatterns(version, modules, isFunction) {
  const size = modules.length;
  const set = (x, y, dark) => {
    modules[y][x] = dark;
    isFunction[y][x] = true;
  };
  for (let i = 0; i < size; i++) {
    set(6, i, i % 2 === 0);
    set(i, 6, i % 2 === 0);
  }
  const finder = (cx, cy) => {
    for (let dy = -4; dy <= 4; dy++) {
      for (let dx = -4; dx <= 4; dx++) {
        const x = cx + dx;
        const y = cy + dy;
        if (x < 0 || y < 0 || x >= size || y >= size) continue;
        const dist = Math.max(Math.abs(dx), Math.abs(dy));
        set(x, y, dist !== 2 && dist !== 4);
      }
    }
  };
  finder(3, 3);
  finder(size - 4, 3);
  finder(3, size - 4);
  const align = QR_ALIGNMENT[version];
  for (let i = 0; i < align.length; i++) {
    for (let j = 0; j < align.length; j++) {
      const last = align.length - 1;
      if ((i === 0 && j === 0) || (i === 0 && j === last) || (i === last && j === 0)) continue;
      for (let dy = -2; dy <= 2; dy++) {
        for (let dx = -2; dx <= 2; dx++) set(align[i] + dx, align[j] + dy, Math.max(Math.abs(dx), Math.abs(dy)) !== 1);
      }
    }
  }
  qrDrawFormat(modules, isFunction, 0);
  if (version >= 7) {
    const bits = qrBchBits(version, 0x1f25, 12);
    for (let i = 0; i < 18; i++) {
      const dark = ((bits >>> i) & 1) === 1;
      const a = size - 11 + (i % 3);
      const b = Math.floor(i / 3);
      set(a, b, dark);
      set(b, a, dark);
    }
  }
}

function qrDrawFormat(modules, isFunction, mask) {
  const size = modules.length;
  const bits = qrBchBits(mask, 0x537, 10) ^ 0x5412; // level M is 00, so the 5 data bits are the mask
  const set = (x, y, dark) => {
    modules[y][x] = dark;
    isFunction[y][x] = true;
  };
  const bit = (i) => ((bits >>> i) & 1) === 1;
  for (let i = 0; i <= 5; i++) set(8, i, bit(i));
  set(8, 7, bit(6));
  set(8, 8, bit(7));
  set(7, 8, bit(8));
  for (let i = 9; i < 15; i++) set(14 - i, 8, bit(i));
  for (let i = 0; i < 8; i++) set(size - 1 - i, 8, bit(i));
  for (let i = 8; i < 15; i++) set(8, size - 15 + i, bit(i));
  set(8, size - 8, true);
}

function qrPlaceData(codewords, modules, isFunction) {
  const size = modules.length;
  let i = 0;
  for (let right = size - 1; right >= 1; right -= 2) {
    if (right === 6) right = 5;
    for (let vert = 0; vert < size; vert++) {
      for (let j = 0; j < 2; j++) {
        const x = right - j;
        const upward = ((right + 1) & 2) === 0;
        const y = upward ? size - 1 - vert : vert;
        if (!isFunction[y][x] && i < codewords.length * 8) {
          const byteAt = i >>> 3, shift = 7 - (i & 7);
          modules[y][x] = ((codewords[byteAt] >>> shift) & 1) === 1;
          i++;
        }
      }
    }
  }
}

const QR_MASKS = [
  (x, y) => (x + y) % 2 === 0,
  (x, y) => y % 2 === 0,
  (x) => x % 3 === 0,
  (x, y) => (x + y) % 3 === 0,
  (x, y) => (Math.floor(x / 3) + Math.floor(y / 2)) % 2 === 0,
  (x, y) => ((x * y) % 2) + ((x * y) % 3) === 0,
  (x, y) => (((x * y) % 2) + ((x * y) % 3)) % 2 === 0,
  (x, y) => (((x + y) % 2) + ((x * y) % 3)) % 2 === 0,
];

function qrApplyMask(modules, isFunction, mask) {
  const size = modules.length;
  for (let y = 0; y < size; y++) {
    for (let x = 0; x < size; x++) if (!isFunction[y][x] && QR_MASKS[mask](x, y)) modules[y][x] = !modules[y][x];
  }
}

function qrPenalty(modules) {
  const size = modules.length;
  let score = 0;
  const lines = [];
  for (let a = 0; a < size; a++) {
    lines.push(modules[a].map((d) => (d ? '1' : '0')).join(''));
    lines.push(modules.map((row) => (row[a] ? '1' : '0')).join(''));
  }
  for (const line of lines) {
    // Runs of one colour, counted by hand: in Firefox a global match here (twice per row and
    // column, eight masks) threw "too much recursion" from the regexp engine and the done
    // screen never appeared (CI, 2026-11-24).
    let prev = '';
    let run = 0;
    for (const c of line) {
      if (c === prev) {
        run++;
        continue;
      }
      if (run >= 5) score += 3 + (run - 5);
      prev = c;
      run = 1;
    }
    if (run >= 5) score += 3 + (run - 5);
    for (const pat of ['10111010000', '00001011101']) {
      for (let i = line.indexOf(pat); i !== -1; i = line.indexOf(pat, i + 1)) score += 40;
    }
  }
  for (let y = 0; y < size - 1; y++) {
    for (let x = 0; x < size - 1; x++) {
      const nx = x + 1, ny = y + 1;
      const c = modules[y][x];
      if (c === modules[y][nx] && c === modules[ny][x] && c === modules[ny][nx]) score += 3;
    }
  }
  let dark = 0;
  for (const row of modules) for (const d of row) if (d) dark++;
  const total = size * size;
  const off = Math.abs(dark * 20 - total * 10);
  score += 10 * (Math.ceil(off / total) - 1);
  return score;
}

// The QR symbol for `text` (UTF-8, byte mode, level M, smallest version 1..10) as rows of dark modules.
export function qrMatrix(text) {
  const bytes = Array.from(new TextEncoder().encode(text));
  const version = qrPickVersion(bytes.length);
  const size = version * 4 + 17;
  const grid = (v) => Array.from({ length: size }, () => new Array(size).fill(v));
  const modules = grid(false);
  const isFunction = grid(false);
  qrDrawFunctionPatterns(version, modules, isFunction);
  qrPlaceData(qrInterleave(qrDataCodewords(bytes, version), version), modules, isFunction);
  let best = 0;
  let bestScore = Infinity;
  for (let mask = 0; mask < 8; mask++) {
    qrApplyMask(modules, isFunction, mask);
    qrDrawFormat(modules, isFunction, mask);
    const score = qrPenalty(modules);
    if (score < bestScore) {
      best = mask;
      bestScore = score;
    }
    qrApplyMask(modules, isFunction, mask);
  }
  qrApplyMask(modules, isFunction, best);
  qrDrawFormat(modules, isFunction, best);
  return modules;
}

const SVG_NS = 'http://www.w3.org/2000/svg';

// Draws the matrix as black on white (whatever the theme) with a 4-module quiet zone.
export function qrSvg(matrix, moduleSize = 6, label = 'QR code') {
  const quiet = 4;
  const span = (matrix.length + 2 * quiet) * moduleSize;
  const svg = document.createElementNS(SVG_NS, 'svg');
  svg.setAttribute('viewBox', `0 0 ${span} ${span}`);
  svg.setAttribute('class', 'qr'); // sized by page CSS (fits 360 px), not by fixed attributes
  svg.setAttribute('shape-rendering', 'crispEdges');
  svg.setAttribute('role', 'img');
  svg.setAttribute('aria-label', label);
  const background = document.createElementNS(SVG_NS, 'rect');
  background.setAttribute('width', String(span));
  background.setAttribute('height', String(span));
  background.setAttribute('fill', '#ffffff');
  svg.appendChild(background);
  let d = '';
  matrix.forEach((row, y) => {
    row.forEach((dark, x) => {
      if (dark) d += `M${(x + quiet) * moduleSize} ${(y + quiet) * moduleSize}h${moduleSize}v${moduleSize}h-${moduleSize}z`;
    });
  });
  const path = document.createElementNS(SVG_NS, 'path');
  path.setAttribute('d', d);
  path.setAttribute('fill', '#000000');
  svg.appendChild(path);
  return svg;
}
