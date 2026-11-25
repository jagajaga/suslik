// SPDX-License-Identifier: AGPL-3.0-only
// RFC 4648 base32 without padding, and the setup code (contract §2).
const BASE32_ALPHABET = 'ABCDEFGHIJKLMNOPQRSTUVWXYZ234567';

export function base32(bytes) {
  let out = '';
  let acc = 0;
  let bits = 0;
  for (const b of bytes) {
    acc = (acc << 8) | b;
    bits += 8;
    while (bits >= 5) {
      out += BASE32_ALPHABET.charAt((acc >> (bits - 5)) & 31);
      bits -= 5;
    }
    acc &= (1 << bits) - 1;
  }
  if (bits > 0) out += BASE32_ALPHABET.charAt((acc << (5 - bits)) & 31);
  return out;
}

export function newSetupCode() {
  return base32(crypto.getRandomValues(new Uint8Array(32)));
}

// The install's name prefix (contract §1, SUSLIK_NAME_PREFIX): six lower-case base32 characters,
// so the server's name <prefix>-<dashed-ip>.sslip.io, and its certificate, are its own even when
// the provider hands out an address an earlier server had.
export function newNamePrefix(fill) {
  const rng = fill ?? ((a) => crypto.getRandomValues(a));
  return base32(rng(new Uint8Array(4))).slice(0, 6).toLowerCase();
}

const BASE64_ALPHABET = 'ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789+/';

// RFC 4648 base64 to bytes; padding and whitespace are skipped (the page's #gate-wasm block).
export function fromBase64(text) {
  const out = [];
  let acc = 0;
  let bits = 0;
  for (const ch of text) {
    const v = BASE64_ALPHABET.indexOf(ch);
    if (v < 0) continue;
    acc = ((acc << 6) | v) & 0x3fff;
    bits += 6;
    if (bits >= 8) {
      bits -= 8;
      out.push((acc >> bits) & 0xff);
    }
  }
  return new Uint8Array(out);
}
