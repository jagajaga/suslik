// SPDX-License-Identifier: AGPL-3.0-only
import { test } from 'node:test';
import assert from 'node:assert/strict';
import crypto from 'node:crypto';
import { openDb } from '../src/db.js';
import { Auth, AuthError, base32Decode, base32Encode, hashPassword, matchTotp, totpAt, verifyPassword, seal, unseal, parseKey } from '../src/auth.js';
import { loadConfig } from './test-config.js';

const KEY = crypto.randomBytes(32).toString('hex');

function setup (clock) {
  const db = openDb(':memory:');
  const config = loadConfig({ SUSLIK_SECRET_KEY: KEY });
  const auth = new Auth({ db, config, clock });
  return { db, auth, config };
}

test('TOTP matches the RFC 6238 SHA-1 vectors', () => {
  const secret = Buffer.from('12345678901234567890');
  assert.equal(totpAt(secret, Math.floor(59 / 30)), '287082');
  assert.equal(totpAt(secret, Math.floor(1111111109 / 30)), '081804');
  assert.equal(totpAt(secret, Math.floor(20000000000 / 30)), '353130');
  assert.equal(matchTotp(secret, '287082', 59_000), 1);
  assert.equal(matchTotp(secret, '287082', 89_000), 1, 'one step of drift is accepted');
  assert.equal(matchTotp(secret, '287082', 150_000), -1);
  assert.equal(matchTotp(secret, 'abcdef', 59_000), -1);
});

test('base32 round-trips', () => {
  const b = crypto.randomBytes(20);
  assert.deepEqual(base32Decode(base32Encode(b)), b);
});

test('passwords are salted scrypt hashes', () => {
  const h1 = hashPassword('correct horse battery');
  const h2 = hashPassword('correct horse battery');
  assert.notEqual(h1, h2);
  assert.ok(!h1.includes('correct'));
  assert.ok(verifyPassword('correct horse battery', h1));
  assert.ok(!verifyPassword('correct horse batterz', h1));
});

test('TOTP secret is sealed at rest', () => {
  const key = parseKey(KEY);
  const s = seal(key, Buffer.from('secret-bytes'));
  assert.ok(!s.includes('secret'));
  assert.equal(unseal(key, s).toString(), 'secret-bytes');
  assert.throws(() => unseal(crypto.randomBytes(32), s));
});

test('login needs password and a fresh code; tokens authenticate; codes cannot be replayed', () => {
  let now = 1_800_000_000_000;
  const { auth } = setup(() => now);
  assert.throws(() => auth.loginWithPassword({ password: 'x', totp: '1', ip: 'a' }), (e) => e.status === 503);
  const secret = Buffer.from('12345678901234567890');
  auth.setPassword('a long enough password');
  auth.setTotpSecret(secret);
  const code = () => totpAt(secret, Math.floor(now / 30_000));
  assert.throws(() => auth.loginWithPassword({ password: 'wrong password!!', totp: code(), ip: 'a' }), (e) => e.status === 401);
  assert.throws(() => auth.loginWithPassword({ password: 'a long enough password', totp: '000000', ip: 'a' }), (e) => e.status === 401);
  const { token } = auth.loginWithPassword({ password: 'a long enough password', totp: code(), deviceName: 'Pixel', ip: 'a' });
  assert.ok(token.length >= 40);
  const device = auth.authenticate(token);
  assert.equal(device.name, 'Pixel');
  assert.equal(auth.authenticate(token + 'x'), null);
  // same code again (same step): replay
  assert.throws(() => auth.loginWithPassword({ password: 'a long enough password', totp: code(), ip: 'a' }), (e) => e.status === 401);
  now += 30_000;
  assert.ok(auth.loginWithPassword({ password: 'a long enough password', totp: code(), ip: 'a' }).token);
  auth.revokeDevice(device.id);
  assert.equal(auth.authenticate(token), null);
});

function enrolled (clock) {
  const s = setup(clock);
  const secret = Buffer.from('12345678901234567890');
  s.auth.setPassword('a long enough password');
  s.auth.setTotpSecret(secret);
  s.code = () => totpAt(secret, Math.floor(clock() / 30_000));
  return s;
}
const locked = (e) => e instanceof AuthError && e.status === 423;
const wrong = (e) => e instanceof AuthError && e.status === 401;

test('five failures lock that address only: the owner still signs in from his own', () => {
  let now = 1_800_000_000_000;
  const { auth, code } = enrolled(() => now);
  for (let i = 0; i < 5; i++) {
    assert.throws(() => auth.loginWithPassword({ password: 'nope nope nope', totp: '123456', ip: 'evil' }), wrong);
    now += 30_000; // a fresh code each time, and under the per-minute rate
  }
  const good = (ip) => auth.loginWithPassword({ password: 'a long enough password', totp: code(), ip });
  assert.throws(() => good('evil'), locked, 'the attacking address is locked, even with the right password');
  assert.ok(good('home').token, 'the owner from his own address is not');
  now += 16 * 60_000;
  assert.ok(good('evil').token, 'the lock ends');
});

test('many addresses meet the global ceiling: password sign-in pauses, passkeys stay open', () => {
  let now = 1_800_000_000_000;
  const { auth, code, config } = enrolled(() => now);
  assert.equal(config.login.globalMaxFailures, 50);
  // 4 failures from each of 12 addresses: no address is locked, 48 in all is under the ceiling.
  for (let a = 0; a < 12; a++) {
    for (let i = 0; i < 4; i++) assert.throws(() => auth.loginWithPassword({ password: 'spray spray spray', totp: '1', ip: `bot${a}` }), wrong);
  }
  now += 30_000;
  assert.ok(auth.loginWithPassword({ password: 'a long enough password', totp: code(), ip: 'home' }).token, 'under the ceiling: the owner gets in');
  for (let a = 12; a < 14; a++) {
    for (let i = 0; i < 4; i++) {
      try { auth.loginWithPassword({ password: 'spray spray spray', totp: '1', ip: `bot${a}` }); } catch { /* counted */ }
    }
  }
  now += 30_000;
  assert.throws(() => auth.loginWithPassword({ password: 'a long enough password', totp: code(), ip: 'home' }), locked, 'over it: password + code pause for everyone');
  assert.doesNotThrow(() => auth.checkLock({ ip: 'home', kind: 'passkey' }), 'a passkey is still accepted');
  now += 16 * 60_000;
  assert.ok(auth.loginWithPassword({ password: 'a long enough password', totp: code(), ip: 'home' }).token);
});

test('failures naming an account lock that name, not sign-in without one', () => {
  let now = 1_800_000_000_000;
  const { auth, code } = enrolled(() => now);
  const t = auth.createTestUser('tester');
  for (let i = 0; i < 10; i++) {
    assert.throws(() => auth.loginWithPassword({ username: 'tester', password: 'guess guess guess', totp: '1', ip: `ip${i}` }), wrong);
  }
  const testerCode = totpAt(base32Decode(t.totpSecret), Math.floor(now / 30_000));
  assert.throws(() => auth.loginWithPassword({ username: 'tester', password: t.password, totp: testerCode, ip: 'lab' }), locked);
  assert.ok(auth.loginWithPassword({ password: 'a long enough password', totp: code(), ip: 'home' }).token, 'the owner (no name) is not');
});

test('a good sign-in clears its address; the old global lock row is ignored', () => {
  let now = 1_800_000_000_000;
  const { auth, code, db } = enrolled(() => now);
  db.prepare('UPDATE auth_state SET failures = 4, locked_until = ? WHERE id = 1').run(now + 3600_000);
  for (let i = 0; i < 4; i++) assert.throws(() => auth.loginWithPassword({ password: 'typo typo typo', totp: '1', ip: 'home' }), wrong);
  assert.ok(auth.loginWithPassword({ password: 'a long enough password', totp: code(), ip: 'home' }).token);
  now += 30_000;
  for (let i = 0; i < 4; i++) assert.throws(() => auth.loginWithPassword({ password: 'typo typo typo', totp: '1', ip: 'home' }), wrong);
  assert.ok(auth.loginWithPassword({ password: 'a long enough password', totp: code(), ip: 'home' }).token, 'four more typos do not lock him');
});

test('rate limit per address', () => {
  let now = 1_800_000_000_000;
  const { auth } = enrolled(() => now);
  for (let i = 0; i < 10; i++) {
    try { auth.loginWithPassword({ password: 'x', totp: '1', ip: 'flood' }); } catch { /* counted */ }
    now += 1; // stay in the window
  }
  assert.throws(() => auth.loginWithPassword({ password: 'x', totp: '1', ip: 'flood' }), (e) => e.status === 429);
});

test('short passwords are refused', () => {
  const { auth } = setup();
  assert.throws(() => auth.setPassword('short'));
});

test('bootstrapOwner sets a password and authenticator once', () => {
  const { auth } = setup();
  const r = auth.bootstrapOwner();
  assert.equal(r.username, 'owner');
  assert.ok(r.password.length >= 24);
  assert.ok(r.totpUri.startsWith('otpauth://totp/Suslik:'));
  const secret = base32Decode(new URL(r.totpUri).searchParams.get('secret'));
  const step = Math.floor(Date.now() / 30_000);
  const ok = auth.loginWithPassword({ username: 'owner', password: r.password, totp: totpAt(secret, step), deviceName: 'Test', ip: '203.0.113.9' });
  assert.ok(ok.token);
  assert.throws(() => auth.bootstrapOwner(), (e) => e instanceof AuthError && e.status === 409 && e.message === 'The owner is already set up');
  assert.ok(auth.loginWithPassword({ username: 'owner', password: r.password, totp: totpAt(secret, step + 1), deviceName: 'Test', ip: '203.0.113.9' }).token);
});
