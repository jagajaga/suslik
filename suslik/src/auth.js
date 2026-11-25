// SPDX-License-Identifier: AGPL-3.0-only

// Owner authentication: password (scrypt) + TOTP, passkeys, per-device bearer tokens,
// rate limiting and lockout per address / account name. Secrets are never logged.
import crypto from 'node:crypto';
import { nowSec } from './db.js';

const SCRYPT = { N: 32768, r: 8, p: 1, maxmem: 128 * 1024 * 1024 };

export class AuthError extends Error {
  constructor (status, message, extra = {}) {
    super(message);
    this.status = status;
    Object.assign(this, extra);
  }
}

// --- password ---

export function hashPassword (password) {
  const salt = crypto.randomBytes(16);
  const hash = crypto.scryptSync(password.normalize('NFKC'), salt, 32, SCRYPT);
  return `scrypt$${SCRYPT.N}$${SCRYPT.r}$${SCRYPT.p}$${salt.toString('base64')}$${hash.toString('base64')}`;
}

export function verifyPassword (password, stored) {
  if (!stored || typeof password !== 'string') return false;
  const [kind, N, r, p, salt, hash] = stored.split('$');
  if (kind !== 'scrypt') return false;
  const expected = Buffer.from(hash, 'base64');
  const actual = crypto.scryptSync(password.normalize('NFKC'), Buffer.from(salt, 'base64'), expected.length,
    { N: Number(N), r: Number(r), p: Number(p), maxmem: SCRYPT.maxmem });
  return crypto.timingSafeEqual(actual, expected);
}

// --- TOTP (RFC 6238, SHA-1, 30 s, 6 digits) ---

const B32 = 'ABCDEFGHIJKLMNOPQRSTUVWXYZ234567';

export function base32Encode (buf) {
  let bits = 0, value = 0, out = '';
  for (const byte of buf) {
    value = (value << 8) | byte;
    bits += 8;
    while (bits >= 5) {
      out += B32[(value >>> (bits - 5)) & 31];
      bits -= 5;
    }
  }
  if (bits > 0) out += B32[(value << (5 - bits)) & 31];
  return out;
}

export function base32Decode (str) {
  const clean = str.toUpperCase().replace(/[^A-Z2-7]/g, '');
  let bits = 0, value = 0;
  const out = [];
  for (const ch of clean) {
    value = (value << 5) | B32.indexOf(ch);
    bits += 5;
    if (bits >= 8) {
      out.push((value >>> (bits - 8)) & 255);
      bits -= 8;
    }
  }
  return Buffer.from(out);
}

export function totpAt (secret, step) {
  const msg = Buffer.alloc(8);
  msg.writeBigUInt64BE(BigInt(step));
  const h = crypto.createHmac('sha1', secret).update(msg).digest();
  const off = h[h.length - 1] & 15;
  const code = ((h.readUInt32BE(off) & 0x7fffffff) % 1_000_000).toString();
  return code.padStart(6, '0');
}

/** Returns the matched time step, or -1. Accepts one step of clock drift either way. */
export function matchTotp (secret, code, nowMs = Date.now()) {
  if (!/^\d{6}$/.test(code || '')) return -1;
  const step = Math.floor(nowMs / 30_000);
  for (const s of [step, step - 1, step + 1]) {
    const expected = Buffer.from(totpAt(secret, s));
    if (crypto.timingSafeEqual(expected, Buffer.from(code))) return s;
  }
  return -1;
}

export function newTotpSecret () {
  return crypto.randomBytes(20);
}

export function otpauthUri (secret, account = 'owner', issuer = 'Suslik') {
  return `otpauth://totp/${encodeURIComponent(issuer)}:${encodeURIComponent(account)}?secret=${base32Encode(secret)}&issuer=${encodeURIComponent(issuer)}&algorithm=SHA1&digits=6&period=30`;
}

// --- secret at rest ---

export function parseKey (key) {
  if (!key) throw new Error('SUSLIK_SECRET_KEY is not set');
  const buf = /^[0-9a-f]{64}$/i.test(key) ? Buffer.from(key, 'hex') : Buffer.from(key, 'base64');
  if (buf.length !== 32) throw new Error('SUSLIK_SECRET_KEY must be 32 bytes (hex or base64)');
  return buf;
}

export function seal (key, plain) {
  const iv = crypto.randomBytes(12);
  const c = crypto.createCipheriv('aes-256-gcm', key, iv);
  const enc = Buffer.concat([c.update(plain), c.final()]);
  return `v1.${iv.toString('base64')}.${enc.toString('base64')}.${c.getAuthTag().toString('base64')}`;
}

export function unseal (key, sealed) {
  const [v, iv, enc, tag] = sealed.split('.');
  if (v !== 'v1') throw new Error('unknown secret format');
  const d = crypto.createDecipheriv('aes-256-gcm', key, Buffer.from(iv, 'base64'));
  d.setAuthTag(Buffer.from(tag, 'base64'));
  return Buffer.concat([d.update(Buffer.from(enc, 'base64')), d.final()]);
}

// --- tokens ---

export function newToken () {
  return crypto.randomBytes(32).toString('base64url');
}

export function tokenHash (token) {
  return crypto.createHash('sha256').update(token).digest('hex');
}

// --- service ---

export const OWNER_ID = 1;

export class Auth {
  constructor ({ db, config, clock = () => Date.now() }) {
    this.db = db;
    this.config = config;
    this.clock = clock;
    this.ipHits = new Map();
    this.challenges = new Map();
  }

  user (id = OWNER_ID) {
    return this.db.prepare('SELECT * FROM users WHERE id = ?').get(id);
  }

  users () {
    return this.db.prepare('SELECT id, name, role, created_at, (password_hash IS NOT NULL AND totp_secret_enc IS NOT NULL) AS enrolled FROM users ORDER BY id').all();
  }

  /** Whether the owner can sign in yet. */
  isEnrolled (userId = OWNER_ID) {
    const u = this.user(userId);
    return !!(u && u.password_hash && u.totp_secret_enc);
  }

  setPassword (password, userId = OWNER_ID) {
    if (typeof password !== 'string' || password.length < 12) {
      throw new Error('password must be at least 12 characters');
    }
    // Sign-in finds the account by its password, so two accounts must never share one.
    for (const u of this.db.prepare('SELECT id, password_hash FROM users WHERE id != ? AND password_hash IS NOT NULL').all(userId)) {
      if (verifyPassword(password, u.password_hash)) throw new Error('another account already uses this password');
    }
    this.db.prepare('UPDATE users SET password_hash = ? WHERE id = ?').run(hashPassword(password), userId);
  }

  setTotpSecret (secret, userId = OWNER_ID) {
    const key = parseKey(this.config.secretKey);
    this.db.prepare('UPDATE users SET totp_secret_enc = ?, totp_last_step = 0 WHERE id = ?').run(seal(key, secret), userId);
  }

  /**
   * The owner's current authenticator code, accepted once (the step it matched is used up, as at sign-in). Setting a
   * device up for secret changes on a server without the web panel (connect.js LocalPanel) asks for it.
   */
  checkOwnerCode (code, userId = OWNER_ID) {
    const u = this.user(userId);
    const secret = this.totpSecret(userId);
    if (!u || !secret) return false;
    const step = matchTotp(secret, String(code ?? '').replace(/\s/g, ''), this.clock());
    if (step < 0 || step <= u.totp_last_step) return false;
    this.db.prepare('UPDATE users SET totp_last_step = ? WHERE id = ?').run(step, userId);
    return true;
  }

  totpSecret (userId = OWNER_ID) {
    const u = this.user(userId);
    if (!u?.totp_secret_enc) return null;
    return unseal(parseKey(this.config.secretKey), u.totp_secret_enc);
  }

  /**
   * First-run setup without a terminal: gives the owner a random password and authenticator, returned once.
   * Only while nobody is enrolled; a second call is a 409 and changes nothing.
   */
  bootstrapOwner () {
    if (this.isEnrolled()) throw new AuthError(409, 'The owner is already set up');
    const password = crypto.randomBytes(24).toString('base64url');
    const secret = newTotpSecret();
    this.setPassword(password);
    this.setTotpSecret(secret);
    return { username: 'owner', password, totpUri: otpauthUri(secret, this.config.ownerName) };
  }

  /** Creates an enrolled test account with random credentials; returns them once. */
  createTestUser (name = 'test') {
    const r = this.db.prepare("INSERT INTO users (name, role, created_at) VALUES (?, 'test', ?)").run(String(name).slice(0, 40), nowSec());
    const id = Number(r.lastInsertRowid);
    const password = crypto.randomBytes(18).toString('base64url');
    const secret = newTotpSecret();
    this.setPassword(password, id);
    this.setTotpSecret(secret, id);
    return { id, password, totpSecret: base32Encode(secret) };
  }

  /** Removes a test account and signs out its devices. Its chats are the caller's to clean up. */
  deleteUser (id) {
    if (Number(id) === OWNER_ID) throw new Error('the owner cannot be deleted');
    this.db.prepare('DELETE FROM devices WHERE user_id = ?').run(id);
    this.db.prepare('DELETE FROM passkeys WHERE user_id = ?').run(id);
    return this.db.prepare('DELETE FROM users WHERE id = ?').run(id).changes > 0;
  }

  /** Sliding one-minute window per client address. */
  checkRate (ip) {
    const now = this.clock();
    const hits = (this.ipHits.get(ip) || []).filter((t) => now - t < 60_000);
    hits.push(now);
    this.ipHits.set(ip, hits);
    if (hits.length > this.config.login.perIpPerMinute) {
      throw new AuthError(429, 'Too many attempts, try again in a minute');
    }
  }

  /**
   * The scopes one sign-in attempt counts against: its client address, the local account it names (if any) and,
   * for guessable secrets (password + code), everyone. A passkey has nothing to guess, so it never meets the global
   * ceiling: an attacker spraying wrong passwords from many addresses cannot lock the owner out of his passkey,
   * and one address or one account name filling up locks only itself.
   */
  scopes ({ ip, username = '', kind = 'password' } = {}) {
    const l = this.config.login;
    const out = [{ scope: `ip:${ip || '?'}`, max: l.maxFailures }];
    const name = String(username || '').trim();
    if (name) out.push({ scope: `user:${name}`, max: l.userMaxFailures });
    if (kind === 'password') out.push({ scope: 'global', max: l.globalMaxFailures });
    return out;
  }

  checkLock (attempt = {}) {
    const now = this.clock();
    const get = this.db.prepare('SELECT locked_until FROM login_failures WHERE scope = ?');
    for (const { scope } of this.scopes(attempt)) {
      const until = get.get(scope)?.locked_until || 0;
      if (until > now) {
        throw new AuthError(423, 'Sign-in is locked after too many failures', { retryAfterMs: until - now });
      }
    }
  }

  recordFailure (attempt = {}) {
    const now = this.clock();
    const window = this.config.login.lockoutMs;
    const get = this.db.prepare('SELECT * FROM login_failures WHERE scope = ?');
    const put = this.db.prepare('INSERT OR REPLACE INTO login_failures (scope, failures, window_start, locked_until) VALUES (?, ?, ?, ?)');
    for (const { scope, max } of this.scopes(attempt)) {
      const row = get.get(scope);
      const fresh = !row || now - row.window_start >= window;
      const failures = (fresh ? 0 : row.failures) + 1;
      const start = fresh ? now : row.window_start;
      if (failures >= max) put.run(scope, 0, now, now + window);
      else put.run(scope, failures, start, row?.locked_until || 0);
    }
    // Old scopes (addresses seen once) are dropped once both their window and their lock are over.
    this.db.prepare('DELETE FROM login_failures WHERE window_start < ? AND locked_until < ?').run(now - window, now);
  }

  /** A good sign-in clears its address and account name (not the global count: that is the attack's, not his). */
  recordSuccess ({ ip, username = '' } = {}) {
    const del = this.db.prepare('DELETE FROM login_failures WHERE scope = ? AND locked_until <= ?');
    del.run(`ip:${ip || '?'}`, this.clock());
    if (username) del.run(`user:${String(username).trim()}`, this.clock());
  }

  /**
   * Owner sign-in with the Authelia account: only allow-listed users, verified by Authelia
   * itself (which also applies its own ban rules). Returns a new owner device token.
   */
  async loginWithAuthelia ({ username, password, totp, deviceName, ip }, authelia) {
    this.checkRate(ip);
    const name = String(username || '').trim();
    if (!this.config.authelia.allowedUsers.includes(name)) {
      throw new AuthError(401, 'Wrong username, password or code');
    }
    let verified;
    try {
      verified = await authelia.verify({ username: name, password: String(password ?? ''), totp: String(totp ?? '').replace(/\s/g, ''), clientIp: ip });
    } catch (e) {
      throw new AuthError(e.status || 502, e.message || 'Sign-in failed');
    }
    if (!this.config.authelia.allowedUsers.includes(verified)) {
      throw new AuthError(401, 'Wrong username, password or code');
    }
    return this.issueToken(deviceName || 'Android', OWNER_ID, { account: verified, method: 'authelia' });
  }

  /** Password + TOTP. The password picks the account. Returns a new device token. */
  loginWithPassword ({ username, password, totp, deviceName, ip }) {
    this.checkRate(ip);
    const name = String(username || '').trim();
    const attempt = { ip, username: name, kind: 'password' };
    this.checkLock(attempt);
    const pw = String(password ?? '');
    const enrolled = this.db.prepare('SELECT * FROM users WHERE password_hash IS NOT NULL AND totp_secret_enc IS NOT NULL ORDER BY id').all();
    // With a user name, only that local account is tried (test accounts, emergency owner login).
    const candidates = name ? enrolled.filter((u) => u.name === name) : enrolled;
    if (!enrolled.length && !name) {
      throw new AuthError(503, 'The owner has not set a password and authenticator yet');
    }
    // Every hash is checked, so timing does not tell which account exists.
    let user = null;
    for (const u of candidates) {
      if (verifyPassword(pw, u.password_hash) && !user) user = u;
    }
    const secret = user ? this.totpSecret(user.id) : crypto.randomBytes(20);
    const step = matchTotp(secret, String(totp ?? '').replace(/\s/g, ''), this.clock());
    // A code is single-use: reject replays of the last accepted step (and older ones).
    if (!user || step < 0 || step <= user.totp_last_step) {
      this.recordFailure(attempt);
      throw new AuthError(401, 'Wrong password or code');
    }
    this.db.prepare('UPDATE users SET totp_last_step = ? WHERE id = ?').run(step, user.id);
    this.recordSuccess(attempt);
    return this.issueToken(deviceName, user.id, { account: user.name, method: 'password' });
  }

  issueToken (deviceName, userId = OWNER_ID, { account = '', method = 'password' } = {}) {
    const token = newToken();
    const now = nowSec();
    const name = String(deviceName || 'Android').slice(0, 80);
    const r = this.db.prepare('INSERT INTO devices (user_id, name, token_hash, created_at, last_seen_at, account, method) VALUES (?, ?, ?, ?, ?, ?, ?)')
      .run(userId, name, tokenHash(token), now, now, String(account).slice(0, 80), method);
    return { token, deviceId: Number(r.lastInsertRowid), userId };
  }

  /** Bearer token -> device row (with user_id), or null. */
  authenticate (token) {
    if (!token) return null;
    const d = this.db.prepare('SELECT * FROM devices WHERE token_hash = ? AND revoked_at IS NULL').get(tokenHash(token));
    if (!d) return null;
    const now = nowSec();
    if (now - d.last_seen_at > 60) {
      this.db.prepare('UPDATE devices SET last_seen_at = ? WHERE id = ?').run(now, d.id);
    }
    return d;
  }

  revokeDevice (id) {
    this.db.prepare('UPDATE devices SET revoked_at = ? WHERE id = ? AND revoked_at IS NULL').run(nowSec(), id);
  }

  devices () {
    return this.db.prepare('SELECT id, user_id, name, account, method, created_at, last_seen_at, revoked_at FROM devices ORDER BY id').all();
  }

  // --- WebAuthn challenges (single use, 5 minutes) ---

  putChallenge (kind, challenge) {
    const id = crypto.randomUUID();
    this.challenges.set(id, { kind, challenge, expires: this.clock() + 5 * 60_000 });
    return id;
  }

  takeChallenge (kind, id) {
    const c = this.challenges.get(id);
    this.challenges.delete(id);
    if (!c || c.kind !== kind || c.expires < this.clock()) {
      throw new AuthError(400, 'Passkey request expired, try again');
    }
    return c.challenge;
  }
}
