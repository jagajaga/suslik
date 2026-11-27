// SPDX-License-Identifier: AGPL-3.0-only

// Pairing an app with a one-time code (contract §4): the code, its limits, the public route and the owner's mint route.
import { test } from 'node:test';
import assert from 'node:assert/strict';
import crypto from 'node:crypto';
import { openDb, Store } from '../src/db.js';
import { Auth, OWNER_ID } from '../src/auth.js';
import { Bridge } from '../src/bridge.js';
import { PAIR_ALPHABET, PairError, Pairing } from '../src/pairing.js';
import { buildServer, buildInternalServer } from '../src/server.js';
import { loadConfig } from './test-config.js';
import { FakeOpenClaw } from './fake-openclaw.js';

const T0 = 1_800_000_000_000;
const dev = (n) => `device-${String(n).padStart(16, '0')}`;

function setup () {
  const state = { now: T0 };
  const clock = () => state.now;
  const calls = [];
  const config = loadConfig({ SUSLIK_SECRET_KEY: crypto.randomBytes(32).toString('hex') });
  const db = openDb(':memory:');
  const auth = new Auth({ db, config, clock });
  const pairing = new Pairing({ db, auth, clock, onPaired: () => calls.push(1) });
  return { state, calls, config, db, auth, pairing };
}

const redeem = (p, code, over = {}) => p.redeem({ code, deviceName: 'Phone', platform: 'android', deviceId: dev(1), ip: '203.0.113.1', ...over });
const fails = (fn, status, code) => assert.throws(fn, (e) => e instanceof PairError && e.status === status && e.code === code);

test('codes are 8 characters of the alphabet and expire after 15 minutes', () => {
  const { state, pairing } = setup();
  assert.equal(PAIR_ALPHABET, 'ABCDEFGHJKMNPQRSTUVWXYZ23456789');
  const { code, expires } = pairing.mint();
  assert.match(code, /^[ABCDEFGHJKMNPQRSTUVWXYZ23456789]{8}$/);
  assert.equal(expires, T0 / 1000 + 900);
  state.now = T0 + 899_000;
  assert.ok(redeem(pairing, code).token);
  const b = pairing.mint();
  state.now = T0 + 899_000 + 901_000;
  fails(() => redeem(pairing, b.code, { deviceId: dev(2) }), 401, 'pair_invalid');
});

test('a redeemed code returns an ordinary owner device token', () => {
  const { auth, pairing } = setup();
  const { token } = redeem(pairing, pairing.mint().code, { deviceName: 'My phone' });
  const d = auth.authenticate(token);
  assert.equal(d.user_id, OWNER_ID);
  assert.equal(d.method, 'pair');
  assert.equal(d.name, 'My phone');
});

test('one code pairs five devices, the sixth is refused', () => {
  const { pairing } = setup();
  const { code } = pairing.mint();
  for (let i = 1; i <= 5; i++) assert.ok(redeem(pairing, code, { deviceId: dev(i) }).token);
  fails(() => redeem(pairing, code, { deviceId: dev(6) }), 401, 'pair_invalid');
});

test('the same device cannot use a code twice', () => {
  const { pairing } = setup();
  const { code } = pairing.mint();
  redeem(pairing, code);
  fails(() => redeem(pairing, code, { deviceName: 'Other name' }), 401, 'pair_invalid');
  for (const deviceId of [undefined, '', 'short', 'x'.repeat(65), 'has space in it 123456', 42]) {
    fails(() => redeem(pairing, code, { deviceId }), 401, 'pair_invalid');
  }
});

test('codes are stored hashed', () => {
  const { db, pairing } = setup();
  const { code } = pairing.mint();
  redeem(pairing, code);
  const rows = db.prepare('SELECT * FROM pair_codes').all();
  assert.equal(rows.length, 1);
  assert.ok(!JSON.stringify(rows).includes(code));
  assert.ok(!JSON.stringify(db.prepare('SELECT * FROM pair_failures').all()).includes(code));
});

test('ten failures from one address lock it for ten minutes, another address still pairs', () => {
  const { state, pairing } = setup();
  const { code } = pairing.mint();
  const wrong = (n) => redeem(pairing, 'ZZZZZZZZ', { ip: 'A', deviceId: dev(n) });
  for (let i = 0; i < 10; i++) {
    fails(() => wrong(i + 1), 401, 'pair_invalid');
    state.now += 1000;
  }
  // oldest failure was at T0, now is T0 + 10 s
  let err;
  try { redeem(pairing, code, { ip: 'A', deviceId: dev(50) }); } catch (e) { err = e; }
  assert.ok(err instanceof PairError);
  assert.equal(err.status, 429);
  assert.equal(err.code, 'pair_rate_limited');
  assert.equal(err.retryAfter, 590);
  assert.ok(redeem(pairing, code, { ip: 'B', deviceId: dev(51) }).token);
  state.now = T0 + 601_000;
  assert.ok(redeem(pairing, code, { ip: 'A', deviceId: dev(52) }).token);
});

test('case, spaces and dashes are forgiven', () => {
  const { pairing } = setup();
  pairing.db.prepare('INSERT INTO pair_codes (code_hash, created_at, expires_at) VALUES (?, ?, ?)')
    .run(crypto.createHash('sha256').update('ABCDEFGH').digest('hex'), T0 / 1000, T0 / 1000 + 900);
  assert.ok(redeem(pairing, ' abcd-efgh ').token);
});

test('the first pairing calls onPaired', () => {
  const { calls, pairing } = setup();
  const { code } = pairing.mint();
  fails(() => redeem(pairing, 'ZZZZZZZZ'), 401, 'pair_invalid');
  assert.equal(calls.length, 0);
  redeem(pairing, code);
  assert.equal(calls.length, 1);
  redeem(pairing, code, { deviceId: dev(2) });
  assert.equal(calls.length, 2);
  fails(() => redeem(pairing, code, { deviceId: dev(2) }), 401, 'pair_invalid');
  assert.equal(calls.length, 2);
});

function serverSetup () {
  const s = setup();
  const store = new Store(s.db);
  const bridge = new Bridge({ store, oc: new FakeOpenClaw(), config: s.config });
  const app = buildServer({ config: s.config, auth: s.auth, bridge, store, pairing: s.pairing });
  const internal = buildInternalServer({ auth: s.auth, bridge, db: s.db, pairing: s.pairing });
  return { ...s, app, internal };
}
const post = (app, url, payload, headers = {}) => app.inject({ method: 'POST', url, payload, headers });

test('POST /api/v1/pair answers with the login objects', async () => {
  const { app, pairing, config, auth } = serverSetup();
  const { code } = pairing.mint();
  const r = await post(app, '/api/v1/pair', { code, device_name: 'Pixel', platform: 'android', device_id: dev(1) });
  assert.equal(r.statusCode, 200);
  const b = r.json();
  assert.equal(b.server_url, config.publicOrigin);
  assert.deepEqual(b.owner, { name: config.ownerName });
  assert.deepEqual(b.bot, { name: config.botName });
  assert.equal(auth.authenticate(b.token).name, 'Pixel');
  await app.close();
});

test('POST /api/v1/pair: wrong code and malformed bodies are 401 pair_invalid, never 400', async () => {
  const serverCtx = serverSetup();
  const { app } = serverCtx;
  for (const payload of [{ code: 'ZZZZZZZZ', device_name: 'x', platform: 'android', device_id: dev(1) }, {}, { code: 5 }, 'text', undefined]) {
    const r = await post(app, '/api/v1/pair', payload);
    assert.equal(r.statusCode, 401, JSON.stringify(payload));
    assert.deepEqual(r.json(), { code: 'pair_invalid' });
  }
  const { pairing } = serverCtx;
  const good = pairing.mint().code;
  for (const platform of [undefined, 'windows', 'IOS', 'ANDROID', 5]) {
    const r = await post(app, '/api/v1/pair', { code: good, device_name: 'x', platform, device_id: dev(9) });
    assert.equal(r.statusCode, 401, `platform ${platform}`);
    assert.deepEqual(r.json(), { code: 'pair_invalid' });
  }
  // Over the body limit: still 401 pair_invalid (not 413, not a 5xx). Such a request never reaches redeem, so it records no failure.
  const big = await app.inject({ method: 'POST', url: '/api/v1/pair', headers: { 'content-type': 'application/json' }, payload: JSON.stringify({ code: good, pad: 'x'.repeat(3 * 1024 * 1024) }) });
  assert.equal(big.statusCode, 401);
  assert.deepEqual(big.json(), { code: 'pair_invalid' });
  const bad = await app.inject({ method: 'POST', url: '/api/v1/pair', headers: { 'content-type': 'application/json' }, payload: '{not json' });
  assert.equal(bad.statusCode, 401);
  assert.deepEqual(bad.json(), { code: 'pair_invalid' });
  await app.close();
});

test('POST /api/v1/pair: the 429 carries Retry-After', async () => {
  const { app } = serverSetup();
  for (let i = 0; i < 10; i++) await post(app, '/api/v1/pair', { code: 'ZZZZZZZZ', device_name: 'x', platform: 'mac', device_id: dev(i + 1) });
  const r = await post(app, '/api/v1/pair', { code: 'ZZZZZZZZ', device_name: 'x', platform: 'mac', device_id: dev(30) });
  assert.equal(r.statusCode, 429);
  assert.deepEqual(r.json(), { code: 'pair_rate_limited' });
  assert.ok(Number(r.headers['retry-after']) > 0);
  await app.close();
});

test('POST /api/v1/pair/codes: 401 without a token, 403 for a test account, 200 for the owner', async () => {
  const { app, auth } = serverSetup();
  assert.equal((await post(app, '/api/v1/pair/codes', {})).statusCode, 401);
  const tester = auth.createTestUser('t');
  const testerToken = auth.issueToken('t', tester.id, { account: 't' }).token;
  assert.equal((await post(app, '/api/v1/pair/codes', {}, { authorization: `Bearer ${testerToken}` })).statusCode, 403);
  const owner = auth.issueToken('Mac', OWNER_ID, { account: 'owner' }).token;
  const r = await post(app, '/api/v1/pair/codes', {}, { authorization: `Bearer ${owner}` });
  assert.equal(r.statusCode, 200);
  assert.match(r.json().pair_code, /^[ABCDEFGHJKMNPQRSTUVWXYZ23456789]{8}$/);
  assert.equal(typeof r.json().pair_expires, 'number');
  await app.close();
});

test('POST /internal/pair/codes mints a code', async () => {
  const { internal } = serverSetup();
  const r = await post(internal, '/internal/pair/codes', {});
  assert.equal(r.statusCode, 200);
  assert.match(r.json().pair_code, /^[ABCDEFGHJKMNPQRSTUVWXYZ23456789]{8}$/);
  await internal.close();
});

test('POST /api/v1/pair: each app pairs with its own platform', async () => {
  const { app, pairing, auth } = serverSetup();
  const { code } = pairing.mint();
  for (const [i, platform] of ['android', 'mac', 'ios'].entries()) {
    const r = await post(app, '/api/v1/pair', { code, device_name: `Device ${platform}`, platform, device_id: dev(40 + i) });
    assert.equal(r.statusCode, 200, platform);
    assert.equal(auth.authenticate(r.json().token).name, `Device ${platform}`);
  }
  await app.close();
});
