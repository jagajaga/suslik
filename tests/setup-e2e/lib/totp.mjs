// SPDX-License-Identifier: AGPL-3.0-only
// RFC 6238 one-time codes from an otpauth:// URI, with node:crypto and no dependency.
import {createHmac} from 'node:crypto';

const ALPHABET = 'ABCDEFGHIJKLMNOPQRSTUVWXYZ234567';

export function base32Decode(text) {
  const clean = text.replace(/[\s=-]/g, '').toUpperCase();
  let bits = 0;
  let value = 0;
  const out = [];
  for (const ch of clean) {
    const i = ALPHABET.indexOf(ch);
    if (i < 0) throw new Error('invalid base32 secret');
    value = (value << 5) | i;
    bits += 5;
    if (bits >= 8) {
      out.push((value >>> (bits - 8)) & 0xff);
      bits -= 8;
    }
  }
  return Buffer.from(out);
}

const ALGORITHMS = {SHA1: 'sha1', SHA256: 'sha256', SHA512: 'sha512'};

export function totp(uri, unixSeconds) {
  const u = new URL(uri);
  if (u.protocol !== 'otpauth:') throw new Error('not an otpauth URI');
  const secret = u.searchParams.get('secret');
  if (!secret) throw new Error('otpauth URI has no secret');
  const algorithm = ALGORITHMS[(u.searchParams.get('algorithm') ?? 'SHA1').toUpperCase()];
  if (!algorithm) throw new Error('unsupported otpauth algorithm');
  const digits = Number(u.searchParams.get('digits') ?? 6);
  const period = Number(u.searchParams.get('period') ?? 30);
  if (!Number.isInteger(digits) || digits < 1 || digits > 10) throw new Error('invalid otpauth digits');
  if (!Number.isInteger(period) || period < 1) throw new Error('invalid otpauth period');

  const counter = Buffer.alloc(8);
  counter.writeBigUInt64BE(BigInt(Math.floor(unixSeconds / period)));
  const h = createHmac(algorithm, base32Decode(secret)).update(counter).digest();
  const offset = h[h.length - 1] & 0x0f;
  const bin = ((h[offset] & 0x7f) << 24) | (h[offset + 1] << 16) | (h[offset + 2] << 8) | h[offset + 3];
  return String(bin % 10 ** digits).padStart(digits, '0');
}
