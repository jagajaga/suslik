// SPDX-License-Identifier: AGPL-3.0-only

// Manual check of AutheliaClient against an Authelia instance:
//   AUTHELIA_URL=http://authelia:9091/authelia U=.. P=.. TOTP_SECRET=.. node scripts/authelia-probe.mjs
import { AutheliaClient } from '../src/authelia.js';
import { base32Decode, totpAt } from '../src/auth.js';
const c = new AutheliaClient({ url: process.env.AUTHELIA_URL, host: process.env.AUTHELIA_HOST || 'suslik.example.com' });
const code = process.env.TOTP_SECRET ? totpAt(base32Decode(process.env.TOTP_SECRET), Math.floor(Date.now() / 30_000)) : (process.env.CODE || '000000');
try {
  console.log('verified as', await c.verify({ username: process.env.U, password: process.env.P, totp: code, clientIp: '203.0.113.7' }));
} catch (e) {
  console.log('refused', e.status, e.message);
}
