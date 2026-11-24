// SPDX-License-Identifier: AGPL-3.0-only
import test from 'node:test';
import assert from 'node:assert/strict';
import { spawnSync } from 'node:child_process';
import { mkdtempSync, writeFileSync, rmSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import { qrMatrix, rsEcc } from '../src/qr.js';

test('reed-solomon matches the ISO 1-M worked example', () => assert.deepEqual(
  rsEcc([32, 91, 11, 120, 209, 114, 220, 77, 67, 64, 236, 17, 236, 17, 236, 17], 10),
  [196, 35, 39, 119, 235, 215, 231, 226, 93, 23]));

test('qr version grows with input and stops at 10', () => {
  assert.equal(qrMatrix('a').length, 21);
  assert.equal(qrMatrix('x'.repeat(14)).length, 21);
  assert.equal(qrMatrix('x'.repeat(15)).length, 25);
  assert.equal(qrMatrix('x'.repeat(213)).length, 57);
  assert.throws(() => qrMatrix('x'.repeat(214)), /too long/);
});

test('fixed patterns are in place', () => {
  const m = qrMatrix('hello');
  assert.equal(m[0][0], true);
  assert.equal(m[3][3], true);
  assert.equal(m[1][1], false);
  assert.equal(m[m.length - 8][8], true); // dark module
  assert.equal(m[6][8], true);
  assert.equal(m[6][9], false);
});

// The mask the penalty rules pick, read back from the format bits (level M: the 5 data bits are the mask).
const maskOf = (m) => {
  let bits = 0;
  for (let i = 9; i < 15; i++) if (m[8][14 - i]) bits |= 1 << i;
  return ((bits ^ 0x5412) >>> 10) & 7;
};

test('the penalty rules pick the same mask as the encoder always has', () => {
  // Recorded from the encoder before its run count stopped using a regular expression; 48
  // payloads of 1 to 189 bytes, one digit per payload.
  const texts = Array.from({ length: 48 }, (_, n) => Array.from({ length: 1 + n * 4 }, (_, i) => String.fromCharCode(33 + ((i * 31 + n * 17) % 94))).join(''));
  assert.equal(texts.map((t) => maskOf(qrMatrix(t))).join(''), '202445042126242213217520226342264424262327273226');
});

const haveZbar = spawnSync('zbarimg', ['--version']).status === 0;
if (process.env.CI && !haveZbar) throw new Error('zbarimg is required when CI is set (apt install zbar-tools)');

function pgm(matrix, scale = 8, quiet = 4) {
  const n = (matrix.length + 2 * quiet) * scale;
  const px = Buffer.alloc(n * n, 255);
  matrix.forEach((row, y) => row.forEach((dark, x) => {
    if (!dark) return;
    for (let dy = 0; dy < scale; dy++) for (let dx = 0; dx < scale; dx++) px[((y + quiet) * scale + dy) * n + (x + quiet) * scale + dx] = 0;
  }));
  return Buffer.concat([Buffer.from(`P5\n${n} ${n}\n255\n`), px]);
}

const payloads = [
  'https://203-0-113-7.sslip.io/pair?code=K7M2QX9P',
  'A',
  'otpauth://totp/Suslik:owner?secret=JBSWY3DPEHPK3PXP&issuer=Suslik',
  'https://198-51-100-23.nip.io/pair?code=ABCD2345&x=' + 'q'.repeat(30),
  'Grüße, Suslik ✓',
  'z'.repeat(120),
  // near the version-10 limit (213 bytes fits 10-M; 214 does not)
  Array.from({ length: 213 }, (_, i) => 'abcdefghijklmnopqrstuvwxyz0123456789-_/:.'[(i * 7) % 41]).join(''),
];

test('zbarimg decodes the rendered symbols', { skip: haveZbar ? false : 'zbarimg is not installed (apt install zbar-tools); QR decoding NOT checked' }, () => {
  const dir = mkdtempSync(join(tmpdir(), 'qr-'));
  try {
    payloads.forEach((text, i) => {
      const file = join(dir, `${i}.pgm`);
      writeFileSync(file, pgm(qrMatrix(text)));
      const r = spawnSync('zbarimg', ['--raw', '-q', file], { encoding: 'utf8' });
      assert.equal(r.status, 0, `payload ${i}: ${r.stderr}`);
      assert.equal(r.stdout.replace(/\n$/, ''), text, `payload ${i}`);
    });
  } finally {
    rmSync(dir, { recursive: true });
  }
});

test('every version 1 to 10 decodes', { skip: haveZbar ? false : 'zbarimg is not installed; QR decoding NOT checked' }, () => {
  const dir = mkdtempSync(join(tmpdir(), 'qr-'));
  try {
    for (const len of [14, 26, 42, 62, 84, 106, 122, 152, 180, 213]) {
      const text = Array.from({ length: len }, (_, i) => String.fromCharCode(97 + ((i * 5 + len) % 26))).join('');
      const file = join(dir, `v${len}.pgm`);
      writeFileSync(file, pgm(qrMatrix(text)));
      const r = spawnSync('zbarimg', ['--raw', '-q', file], { encoding: 'utf8' });
      assert.equal(r.stdout.replace(/\n$/, ''), text, `length ${len}`);
    }
  } finally {
    rmSync(dir, { recursive: true });
  }
});
