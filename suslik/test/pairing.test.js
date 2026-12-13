// SPDX-License-Identifier: AGPL-3.0-only

// Pairing an app with a one-time code (contract §4): the code, its limits, the public route and the owner's mint route.
import { test } from 'node:test';
import assert from 'node:assert/strict';
import crypto from 'node:crypto';
import { openDb, Store } from '../src/db.js';
import { Auth, OWNER_ID } from '../src/auth.js';
import { Bridge } from '../src/bridge.js';
import { Connect } from '../src/connect.js';
import { Idempotency } from '../src/idempotency.js';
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

test('the setup page\'s code lasts a day until its first device pairs, then 15 minutes for the others', () => {
  const { state, pairing } = setup();
  const { code, expires } = pairing.mint({ setup: true });
  assert.equal(expires, T0 / 1000 + 86400);
  // two hours later (the app was still installing), the first device pairs
  state.now = T0 + 2 * 3600_000;
  assert.ok(redeem(pairing, code).token);
  // a second device within its 15 minutes, a third after them: refused
  state.now += 14 * 60_000;
  assert.ok(redeem(pairing, code, { deviceId: dev(2) }).token);
  state.now += 2 * 60_000;
  fails(() => redeem(pairing, code, { deviceId: dev(3) }), 401, 'pair_invalid');
});

test('a setup code nobody used is refused after its day', () => {
  const { state, pairing } = setup();
  const { code } = pairing.mint({ setup: true });
  state.now = T0 + 86400_000;
  fails(() => redeem(pairing, code), 401, 'pair_invalid');
});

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

// ── a pairing code's answer and Idempotency-Key (src/idempotency.js); every value is invented ──
const replayed = (r) => r.headers['idempotent-replayed'] === 'true';
const codes = (db) => db.prepare('SELECT COUNT(*) AS n FROM pair_codes').get().n;
const keyed = (app, token, k, url = '/api/v1/pair/codes') =>
  post(app, url, {}, { authorization: `Bearer ${token}`, 'idempotency-key': k });
const notKept = (r) => {
  assert.equal(r.statusCode, 409);
  assert.equal(r.json().code, 'answer_not_kept');
  assert.equal(replayed(r), true);
  assert.equal(r.body.includes('pair_code'), false);
};

test('a kept pairing code goes only to the device that asked, and is never in the database', async () => {
  const { app, auth, db } = serverSetup();
  const [a, b] = ['Phone', 'Mac'].map((n) => auth.issueToken(n, OWNER_ID, { account: 'owner' }));
  const k = crypto.randomUUID();
  const first = await keyed(app, a.token, k, '/api/v1/pair/codes?try=1');       // the route decides, not the request's own address
  const code = first.json().pair_code;
  assert.equal(first.statusCode, 200);
  const again = await keyed(app, a.token, k);
  assert.deepEqual([again.statusCode, again.body, replayed(again)], [200, first.body, true]);
  notKept(await keyed(app, b.token, k));
  const saved = db.prepare('SELECT status, headers, body FROM idempotency_keys').get();
  assert.equal(saved.status, 409);
  assert.equal(`${saved.headers}${Buffer.from(saved.body)}`.includes(code), false);
  assert.equal(codes(db), 1);
  assert.equal((await keyed(app, a.token, k, '/api/v1/devices/diagnostics')).statusCode, 422);
  auth.revokeDevice(a.deviceId);
  assert.equal((await keyed(app, a.token, k)).statusCode, 401);
  const signedInAgain = auth.issueToken('Phone', OWNER_ID, { account: 'owner' });
  notKept(await keyed(app, signedInAgain.token, k));
  assert.equal(codes(db), 1);
  await app.close();
});

test('after a restart, no device gets a kept pairing code and none is made', async () => {
  const s = serverSetup();
  const [a, b] = ['Phone', 'Mac'].map((n) => s.auth.issueToken(n, OWNER_ID, { account: 'owner' }).token);
  const k = crypto.randomUUID();
  assert.equal((await keyed(s.app, a, k)).statusCode, 200);
  const store = new Store(s.db);
  const bridge = new Bridge({ store, oc: new FakeOpenClaw(), config: s.config });
  const restarted = buildServer({ config: s.config, auth: s.auth, bridge, store, pairing: s.pairing });
  for (const t of [a, b]) notKept(await keyed(restarted, t, k));
  assert.equal(codes(s.db), 1);
  await restarted.close();
  await s.app.close();
});

const OLD = '{"pair_code":"ABCDEFGH","pair_expires":1}';
const rowsOf = (db) => db.prepare('SELECT * FROM idempotency_keys ORDER BY key').all();

/** A row as a version before this one saved it; its key. */
function older (db, { path = '/api/v1/pair/codes', status = 200, body = OLD } = {}) {
  const k = crypto.randomUUID();
  db.prepare(`INSERT INTO idempotency_keys (user_id, key, method, path, state, status, headers, body, created_at)
    VALUES (1, ?, 'POST', ?, 'done', ?, '{"content-type":"application/json; charset=utf-8"}', ?, ?)`).run(k, path, status, Buffer.from(body), Date.now());
  return k;
}

/** `db`, where reads whose SQL matches `fails` throw. */
const unreadable = (db, fails) => new Proxy(db, { get: (d, name) => (name === 'prepare'
  ? (sql) => { if (fails.test(sql)) throw new Error('invented read error'); return d.prepare(sql); }
  : typeof d[name] === 'function' ? d[name].bind(d) : d[name]) });

/** A gateway started on the same database; `db` is how the saved answers are read. */
function start (s, db = s.db) {
  const store = new Store(s.db);
  const bridge = new Bridge({ store, oc: new FakeOpenClaw(), config: s.config });
  return buildServer({ config: s.config, auth: s.auth, bridge, store, pairing: s.pairing, idempotency: new Idempotency({ db }) });
}
const owners = (s) => ['Phone', 'Mac'].map((n) => s.auth.issueToken(n, OWNER_ID, { account: 'owner' }).token);

test('a start does only its earlier database work, and an old pairing code is never given out, also after another restart', async () => {
  const s = setup();
  const tokens = owners(s);
  const k = older(s.db);
  older(s.db, { path: 'http://bot.example.net/api/v1/pair/%63odes' });
  older(s.db, { status: 403, body: 'not JSON' });
  older(s.db, { path: '/api/v1/chats' });
  const before = rowsOf(s.db);
  const sql = [];
  const watched = new Proxy(s.db, { get: (d, name) => (name === 'prepare'
    ? (q) => { sql.push(q); return d.prepare(q); }
    : typeof d[name] === 'function' ? d[name].bind(d) : d[name]) });
  new Idempotency({ db: watched });
  assert.deepEqual(sql, [
    "DELETE FROM idempotency_keys WHERE state = 'running'",
    "DELETE FROM idempotency_keys WHERE created_at <= ? OR (state = 'running' AND created_at <= ?)",
  ]);
  for (let i = 0; i < 2; i++) {
    const app = start(s);
    for (const t of tokens) notKept(await keyed(app, t, k, '/api/v1/pair/codes?try=1'));
    await app.close();
  }
  assert.deepEqual(rowsOf(s.db), before);
  assert.equal(codes(s.db), 0);
});

test('when the row itself cannot be read, a retry fails, gives no code and makes none', async () => {
  const s = setup();
  const k = older(s.db);
  const app = start(s, unreadable(s.db, /^SELECT (\*|user_id|body)/));
  for (const t of owners(s)) {
    const r = await keyed(app, t, k);
    assert.deepEqual([r.statusCode, r.body.includes('ABCDEFGH')], [500, false]);
  }
  assert.equal(codes(s.db), 0);
  await app.close();
});

test('an old answer that should have a code and cannot be read is not given out; refusals and other routes are as before', async () => {
  const s = setup();
  const bad = older(s.db, { body: 'not JSON ABCDEFGH' });
  const same = [older(s.db, { status: 403, body: '{"error":"Invented"}' }), older(s.db, { status: 403, body: 'not JSON' })];
  const diagnostics = '/api/v1/devices/diagnostics';
  const other = older(s.db, { path: diagnostics });
  const before = rowsOf(s.db);
  const app = start(s);
  for (const t of owners(s)) {
    notKept(await keyed(app, t, bad));
    for (const [i, k] of same.entries()) {
      const r = await keyed(app, t, k);
      assert.deepEqual([r.statusCode, r.body, replayed(r)], [403, ['{"error":"Invented"}', 'not JSON'][i], true]);
    }
    const r = await keyed(app, t, other, diagnostics);
    assert.deepEqual([r.statusCode, r.body, replayed(r)], [200, OLD, true]);
  }
  assert.deepEqual(rowsOf(s.db), before);
  assert.equal(codes(s.db), 0);
  await app.close();
});

test('the device copy goes with its row, and is not made when the row cannot be saved', () => {
  const { db, state } = setup();
  const idem = new Idempotency({ db, clock: () => state.now });
  const ask = (device) => idem.begin(1, 'k', 'POST', '/api/v1/pair/codes', device);
  assert.equal(ask(7).kind, 'run');
  assert.equal(ask(7).kind, 'running');
  idem.finishForDevice(1, 'k', 7, 200, {}, Buffer.from('{"pair_code":"ABCDEFGH"}'));
  assert.deepEqual([ask(7).status, ask(8).status, ask(null).status, idem.memory.size], [200, 409, 409, 1]);
  state.now += 24 * 3600_000;
  idem.sweep();
  assert.equal(idem.memory.size, 0);
  assert.equal(ask(8).kind, 'run');
  idem.finishForDevice(1, 'k', 8, 200, {}, Buffer.from('{}'));
  state.now += 24 * 3600_000;
  assert.equal(ask(7).kind, 'run');                       // the key is used again before any sweep
  assert.equal(idem.memory.size, 0);
  idem.finish = () => { throw new Error('full'); };
  assert.throws(() => idem.finishForDevice(1, 'k', 7, 200, {}, Buffer.from('{}')), /full/);
  assert.equal(idem.memory.size, 0);
});

test('without the header, every request makes its own pairing code and no answer is kept', async () => {
  const { app, auth, db } = serverSetup();
  const { token } = auth.issueToken('Phone', OWNER_ID, { account: 'owner' });
  const made = [];
  for (let i = 0; i < 2; i++) made.push(await post(app, '/api/v1/pair/codes', {}, { authorization: `Bearer ${token}` }));
  for (const r of made) assert.deepEqual([r.statusCode, replayed(r)], [200, false]);
  assert.notEqual(made[0].json().pair_code, made[1].json().pair_code);
  assert.equal(codes(db), 2);
  assert.equal(db.prepare('SELECT COUNT(*) AS n FROM idempotency_keys').get().n, 0);
  await app.close();
});

test('a test account\'s refusal is still saved and replayed as it was', async () => {
  const { app, auth, db } = serverSetup();
  const tester = auth.createTestUser('t');
  const { token } = auth.issueToken('t', tester.id, { account: 't' });
  const k = crypto.randomUUID();
  const first = await keyed(app, token, k);
  assert.deepEqual([first.statusCode, replayed(first)], [403, false]);
  const saved = db.prepare('SELECT status, body FROM idempotency_keys').get();
  assert.deepEqual([saved.status, Buffer.from(saved.body).toString()], [403, first.body]);
  const again = await keyed(app, token, k);
  assert.deepEqual([again.statusCode, again.body, replayed(again)], [403, first.body, true]);
  assert.equal(codes(db), 0);
  await app.close();
});

// ── pairing codes and sign-in links together: each route keeps its own rule and its own fixed answer ──
const CODES = '/api/v1/pair/codes';
const SIGN_IN = '/api/v1/connect/whatsapp/login';
const PAGE = 'https://accounts.example.com/invented-sign-in';
const OLD_LINK = JSON.stringify({ id: 'whatsapp', state: 'open_url', message: '', at: 1, url: PAGE });
const noSecret = (text, ...parts) => { for (const part of ['ABCDEFGH', PAGE, ...parts]) assert.equal(String(text).includes(part), false); };
const FIXED = { [CODES]: /Make a new code/, [SIGN_IN]: /start a new sign-in/ };

/** The route's own fixed answer, and nothing of either secret. */
const fixedFor = (r, url, ...parts) => {
  notKept(r);
  assert.match(r.json().error, FIXED[url]);
  for (const other of Object.keys(FIXED).filter((x) => x !== url)) assert.doesNotMatch(r.json().error, FIXED[other]);
  noSecret(r.body, ...parts);
};

/** As start, with the real connect routes over an invented connector. */
function startBoth (s) {
  const store = new Store(s.db);
  const bridge = new Bridge({ store, oc: new FakeOpenClaw(), config: s.config });
  const calls = [];
  const connect = new Connect({ client: { enabled: true, call: async (method, path) => { calls.push(`${method} ${path}`); return JSON.parse(OLD_LINK); } } });
  const idem = new Idempotency({ db: s.db });
  return { calls, idem, app: buildServer({ config: s.config, auth: s.auth, bridge, store, pairing: s.pairing, connect, idempotency: idem }) };
}

test('a code goes only to its device and a link to any of the owner\'s; neither is given on the other route, saved, or given after a restart', async () => {
  const s = setup();
  const [a, b] = owners(s);
  const t = startBoth(s);
  const [codeKey, linkKey] = [crypto.randomUUID(), crypto.randomUUID()];
  const code = await keyed(t.app, a, codeKey);
  const link = await keyed(t.app, a, linkKey, SIGN_IN);
  assert.deepEqual([code.statusCode, link.statusCode, link.json().url], [200, 200, PAGE]);
  const secret = code.json().pair_code;

  const again = await keyed(t.app, a, codeKey);
  assert.deepEqual([again.statusCode, again.body, replayed(again)], [200, code.body, true]);
  fixedFor(await keyed(t.app, b, codeKey), CODES, secret);
  for (const token of [a, b]) {
    const r = await keyed(t.app, token, linkKey, SIGN_IN);
    assert.deepEqual([r.statusCode, r.body, replayed(r)], [200, link.body, true]);
    for (const [k, url] of [[codeKey, SIGN_IN], [linkKey, CODES]]) {      // the same key on the other route
      const other = await keyed(t.app, token, k, url);
      assert.equal(other.statusCode, 422);
      noSecret(other.body, secret);
    }
  }
  assert.deepEqual([...t.idem.memory.values()].map((x) => x.who).sort(), ['account', 'device']);
  for (const row of rowsOf(s.db)) {
    assert.equal(row.status, 409);
    noSecret(`${row.headers}${Buffer.from(row.body)}`, secret);
  }

  const restarted = startBoth(s);
  for (const token of [a, b]) {
    fixedFor(await keyed(restarted.app, token, codeKey), CODES, secret);
    fixedFor(await keyed(restarted.app, token, linkKey, SIGN_IN), SIGN_IN, secret);
  }
  assert.deepEqual([t.calls.length, restarted.calls.length, codes(s.db)], [1, 0, 1]);
  await restarted.app.close();
  await t.app.close();
});

test('old codes and links each get their own fixed answer, also after another restart; other answers are as before, and no row changes', async () => {
  const s = setup();
  const tokens = owners(s);
  const diagnostics = '/api/v1/devices/diagnostics';
  const plain = '{"id":"whatsapp","state":"starting"}';
  const secrets = [[CODES, older(s.db)], [CODES, older(s.db, { body: 'not JSON' })],
    [SIGN_IN, older(s.db, { path: SIGN_IN, body: OLD_LINK })], [SIGN_IN, older(s.db, { path: SIGN_IN, body: 'not JSON' })]];
  const same = [[SIGN_IN, plain], [diagnostics, OLD_LINK], [diagnostics, 'not JSON']]
    .map(([path, body]) => [path, body, older(s.db, { path, body })]);
  const before = rowsOf(s.db);
  for (let i = 0; i < 2; i++) {
    const t = startBoth(s);
    for (const token of tokens) {
      for (const [url, k] of secrets) fixedFor(await keyed(t.app, token, k, url), url);
      for (const [url, body, k] of same) {
        const r = await keyed(t.app, token, k, url);
        assert.deepEqual([r.statusCode, r.body, replayed(r)], [200, body, true]);
      }
    }
    assert.deepEqual([t.calls, codes(s.db)], [[], 0]);
    assert.deepEqual(rowsOf(s.db), before);
    await t.app.close();
  }
});

test('a copy in memory with no known rule is given to no one', () => {
  const { db } = setup();
  const idem = new Idempotency({ db });
  for (const [path, finish] of [[CODES, () => idem.finishForDevice(1, 'k', 7, 200, {}, Buffer.from(OLD))],
    [SIGN_IN, () => idem.finishInMemory(1, 'k', 200, {}, Buffer.from(OLD_LINK))]]) {
    db.exec('DELETE FROM idempotency_keys');
    const ask = (device) => idem.begin(1, 'k', 'POST', path, device);
    assert.equal(ask(7).kind, 'run');
    finish();
    assert.equal(ask(7).status, 200);
    for (const who of [undefined, null, '', 'other']) {
      idem.memory.set('1 k', { ...idem.memory.get('1 k'), who, deviceId: 7 });
      for (const device of [7, 8, null]) {
        const got = ask(device);
        assert.deepEqual([got.status, got.own], [409, undefined]);
        noSecret(got.body);
      }
    }
  }
});

test('when a slow sign-in and a pairing code finish one key, the last answer counts, and no other device gets the code', () => {
  for (const [last, finish] of [['{"state":"starting"}', 'finish'], [OLD_LINK, 'finishInMemory']]) {
    const { db, state } = setup();
    const idem = new Idempotency({ db, clock: () => state.now });
    assert.equal(idem.begin(1, 'slow', 'POST', SIGN_IN, 8).kind, 'run');
    state.now += 10 * 60_000 + 1;
    const ask = (device) => idem.begin(1, 'slow', 'POST', CODES, device);
    assert.equal(ask(7).kind, 'run');
    idem.finishForDevice(1, 'slow', 7, 200, {}, Buffer.from(OLD));
    assert.equal(ask(7).body.toString(), OLD);
    assert.equal(ask(8).status, 409);
    noSecret(ask(8).body);
    idem[finish](1, 'slow', 200, {}, Buffer.from(last));
    for (const device of [7, 8]) assert.equal(ask(device).body.toString(), last);
    assert.equal(idem.memory.size, finish === 'finish' ? 0 : 1);
    db.close();
  }
});
