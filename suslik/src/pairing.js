// SPDX-License-Identifier: AGPL-3.0-only

// Pairing an app with a one-time code (contract §4). The owner mints an 8-symbol code (valid 15 minutes, up to
// 5 devices, one use per device_id); the app trades it for an ordinary owner device token. Only the code's SHA-256
// is stored. Failed attempts are counted per address: 10 within 10 minutes lock that address for the rest of it.
import crypto from 'node:crypto';
import { OWNER_ID, tokenHash } from './auth.js';

export const PAIR_ALPHABET = 'ABCDEFGHJKMNPQRSTUVWXYZ23456789';
const CODE_LENGTH = 8;
const VALID_MS = 15 * 60_000;
const MAX_DEVICES = 5;
const MAX_FAILURES = 10;
/** The apps that pair: Android, the Mac and the iPhone (suslik-mac iOS/). */
const PLATFORMS = new Set(['android', 'mac', 'ios']);
const FAILURE_WINDOW_MS = 10 * 60_000;
const KEEP_MS = 24 * 3600_000;
const DEVICE_ID = /^[A-Za-z0-9-]{16,64}$/;

export class PairError extends Error {
  constructor (status, code, extra = {}) {
    super(code);
    this.status = status;
    this.code = code;
    Object.assign(this, extra);
  }
}

export class Pairing {
  constructor ({ db, auth, clock = () => Date.now(), onPaired = () => {} }) {
    this.db = db;
    this.auth = auth;
    this.clock = clock;
    this.onPaired = onPaired;
    db.exec(`
      CREATE TABLE IF NOT EXISTS pair_codes (
        code_hash TEXT PRIMARY KEY, created_at INTEGER, expires_at INTEGER, devices TEXT NOT NULL DEFAULT '[]'
      );
      CREATE TABLE IF NOT EXISTS pair_failures (ip TEXT, at INTEGER);
      CREATE INDEX IF NOT EXISTS pair_failures_ip ON pair_failures (ip, at);
    `);
  }

  /** A new code, valid 15 minutes. `expires` is unix seconds. */
  mint () {
    const now = this.clock();
    this.db.prepare('DELETE FROM pair_codes WHERE expires_at < ?').run(Math.floor((now - KEEP_MS) / 1000));
    let code = '';
    for (let i = 0; i < CODE_LENGTH; i++) code += PAIR_ALPHABET[crypto.randomInt(PAIR_ALPHABET.length)];
    const expires = Math.floor(now / 1000) + VALID_MS / 1000;
    this.db.prepare('INSERT INTO pair_codes (code_hash, created_at, expires_at) VALUES (?, ?, ?)')
      .run(tokenHash(code), Math.floor(now / 1000), expires);
    return { code, expires };
  }

  redeem ({ code, deviceName, platform, deviceId, ip }) {
    const now = this.clock();
    const addr = String(ip ?? '');
    this.db.prepare('DELETE FROM pair_failures WHERE at <= ?').run(now - FAILURE_WINDOW_MS);
    const recent = this.db.prepare('SELECT at FROM pair_failures WHERE ip = ? ORDER BY at').all(addr);
    if (recent.length >= MAX_FAILURES) {
      const retryAfter = Math.max(1, Math.ceil((recent[0].at + FAILURE_WINDOW_MS - now) / 1000));
      throw new PairError(429, 'pair_rate_limited', { retryAfter });
    }
    const fail = () => {
      this.db.prepare('INSERT INTO pair_failures (ip, at) VALUES (?, ?)').run(addr, now);
      return new PairError(401, 'pair_invalid');
    };
    const clean = typeof code === 'string' ? code.toUpperCase().replace(/[\s-]/g, '') : '';
    if (!clean || !PLATFORMS.has(platform) || typeof deviceId !== 'string' || !DEVICE_ID.test(deviceId)) throw fail();
    const row = this.db.prepare('SELECT * FROM pair_codes WHERE code_hash = ?').get(tokenHash(clean));
    if (!row || row.expires_at * 1000 <= now) throw fail();
    const devices = JSON.parse(row.devices);
    if (devices.length >= MAX_DEVICES || devices.includes(deviceId)) throw fail();
    devices.push(deviceId);
    this.db.prepare('UPDATE pair_codes SET devices = ? WHERE code_hash = ?').run(JSON.stringify(devices), row.code_hash);
    const { token } = this.auth.issueToken(deviceName, OWNER_ID, { account: 'owner', method: 'pair' });
    try { this.onPaired({ platform }); } catch { /* a failing hook never fails the pairing */ }
    return { token };
  }
}
