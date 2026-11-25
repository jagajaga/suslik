// SPDX-License-Identifier: AGPL-3.0-only
import assert from 'node:assert/strict';
import { test } from 'node:test';
import { base32, fromBase64, newNamePrefix, newSetupCode } from '../src/base32.js';

const enc = (s) => new TextEncoder().encode(s);

test('base32 matches RFC 4648', () => {
  const vectors = { '': '', f: 'MY', fo: 'MZXQ', foo: 'MZXW6', foob: 'MZXW6YQ', fooba: 'MZXW6YTB', foobar: 'MZXW6YTBOI' };
  for (const [plain, coded] of Object.entries(vectors)) assert.equal(base32(enc(plain)), coded);
});

test('setup code is 52 chars of A-Z2-7 and differs each time', () => {
  const pattern = new RegExp('^[A-Z2-7]{52}$');
  const a = newSetupCode();
  assert.match(a, pattern);
  assert.notEqual(a, newSetupCode());
});

test('fromBase64 matches RFC 4648 and skips padding and line breaks', () => {
  const vectors = { '': '', f: 'Zg==', fo: 'Zm8=', foo: 'Zm9v', foob: 'Zm9vYg==', fooba: 'Zm9vYmE=', foobar: 'Zm9vYmFy' };
  for (const [plain, coded] of Object.entries(vectors)) assert.deepEqual(fromBase64(coded), enc(plain));
  const bytes = Uint8Array.from({ length: 300 }, (_, i) => (i * 7) & 0xff);
  assert.deepEqual(fromBase64(Buffer.from(bytes).toString('base64').replace(/(.{60})/g, '$1\n')), bytes);
});

test('name prefix is 6 lower-case base32 characters and differs each time', () => {
  const pattern = new RegExp('^[a-z2-7]{6}$');
  const a = newNamePrefix();
  assert.match(a, pattern);
  assert.notEqual(a, newNamePrefix());
  // RFC 4648 of the four random bytes, the first six characters, lower-cased
  assert.equal(newNamePrefix((a8) => a8.fill(0)), 'aaaaaa');
  assert.equal(newNamePrefix((a8) => a8.fill(255)), '777777');
  assert.equal(newNamePrefix((a8) => { a8.set([0x66, 0x6f, 0x6f, 0x62]); return a8; }), 'mzxw6y');
});
