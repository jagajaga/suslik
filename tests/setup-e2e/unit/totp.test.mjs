// SPDX-License-Identifier: AGPL-3.0-only
import test from 'node:test';
import assert from 'node:assert/strict';
import {totp} from '../lib/totp.mjs';

const SHA1 = 'GEZDGNBVGY3TQOJQGEZDGNBVGY3TQOJQ'; // "12345678901234567890"
const SHA256 = 'GEZDGNBVGY3TQOJQGEZDGNBVGY3TQOJQGEZDGNBVGY3TQOJQGEZA'; // 32 bytes
const SHA512 = 'GEZDGNBVGY3TQOJQGEZDGNBVGY3TQOJQGEZDGNBVGY3TQOJQGEZDGNBVGY3TQOJQGEZDGNBVGY3TQOJQGEZDGNBVGY3TQOJQGEZDGNA'; // 64 bytes

test('totp matches RFC 6238 SHA1 vector at T=59', () => {
  assert.equal(totp(`otpauth://totp/x?secret=${SHA1}&digits=8`, 59), '94287082');
});

test('totp matches the other SHA1 vectors', () => {
  assert.equal(totp(`otpauth://totp/x?secret=${SHA1}&digits=8`, 1111111109), '07081804');
  assert.equal(totp(`otpauth://totp/x?secret=${SHA1}&digits=8`, 20000000000), '65353130');
});

test('totp defaults to SHA1, 6 digits, 30 seconds', () => {
  assert.equal(totp(`otpauth://totp/x?secret=${SHA1}`, 59), '287082');
});

test('totp honours algorithm and period', () => {
  assert.equal(totp(`otpauth://totp/x?secret=${SHA256}&digits=8&algorithm=SHA256`, 59), '46119246');
  assert.equal(totp(`otpauth://totp/x?secret=${SHA512}&digits=8&algorithm=SHA512`, 59), '90693936');
  // period 60: T=59 is still counter 0, which is 30 s counter 0 as well
  assert.equal(totp(`otpauth://totp/x?secret=${SHA1}&digits=8&period=60`, 59), totp(`otpauth://totp/x?secret=${SHA1}&digits=8`, 0));
});

test('totp tolerates lower case and padding in the secret', () => {
  assert.equal(totp(`otpauth://totp/x?secret=${SHA1.toLowerCase()}====`, 59), '287082');
});

test('totp rejects a URI without a secret', () => {
  assert.throws(() => totp('otpauth://totp/x', 59));
});
