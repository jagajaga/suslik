// SPDX-License-Identifier: AGPL-3.0-only
import { test } from 'node:test';
import assert from 'node:assert/strict';
import crypto from 'node:crypto';
import fs from 'node:fs';
import os from 'node:os';
import path from 'node:path';
import { Readable } from 'node:stream';
import zlib from 'node:zlib';
import Fastify from 'fastify';
import { Idempotency, registerIdempotency } from '../src/idempotency.js';

const DAY = 24 * 3600 * 1000;
const TEN_MIN = 10 * 60 * 1000;
import { registerCompression } from '../src/compress.js';
import { openDb, Store } from '../src/db.js';
import { Auth, totpAt } from '../src/auth.js';
import { Bridge } from '../src/bridge.js';
import { Connect, ConnectError, registerConnect } from '../src/connect.js';
import { Connectors, registerConnectors } from '../src/connectors.js';
import { Extensions, registerExtensions } from '../src/extensions.js';
import { buildServer } from '../src/server.js';
import { loadConfig } from './test-config.js';
import { FakeOpenClaw } from './fake-openclaw.js';
import { until } from './wait.js';

const key = () => crypto.randomUUID();

/** The hooks as buildServer registers them, over a few writes that count how often they really ran. */
function app ({ clock } = {}) {
  const db = openDb(':memory:');
  db.prepare("INSERT INTO users (id, name, role) VALUES (2, 'tester', 'test')").run();
  const idem = new Idempotency({ db, clock });
  const a = Fastify();
  const claim = registerIdempotency(a, idem, { sweepEveryMs: 0 });
  registerCompression(a);
  const ran = { add: 0, slow: 0, flaky: 0, missing: 0 };
  let release = null;
  a.register(async (api) => {
    api.addHook('preHandler', async (req) => { req.device = { id: 1, user_id: Number(req.headers['x-user'] || 1) }; });
    api.addHook('preHandler', claim);
    api.post('/api/v1/items', async (req, reply) => { ran.add += 1; reply.code(201).header('location', `/api/v1/items/${ran.add}`); return { id: ran.add, body: req.body }; });
    api.put('/api/v1/items/:id', async (req) => { ran.add += 1; return { id: Number(req.params.id) }; });
    api.delete('/api/v1/items', async () => { ran.add += 1; return { all: true }; });
    api.delete('/api/v1/items/:id', async (req, reply) => { ran.add += 1; return reply.code(204).send(); });
    api.patch('/api/v1/big', async () => { ran.add += 1; return { rows: Array.from({ length: 200 }, (_, i) => ({ i, text: `invented row ${i}` })) }; });
    api.post('/api/v1/stream', async (req, reply) => { ran.add += 1; return reply.type('application/json').send(Readable.from([Buffer.from('{"streamed":'), Buffer.from(`${ran.add}}`)])); });
    api.post('/api/v1/pre-encoded', async (req, reply) => { ran.add += 1; return reply.type('application/json').header('content-encoding', 'gzip').send(zlib.gzipSync(JSON.stringify({ pre: ran.add }))); });
    api.post('/api/v1/slow', async () => { ran.slow += 1; await new Promise((r) => { release = r; }); return { slow: ran.slow }; });
    api.post('/api/v1/flaky', async (req, reply) => { ran.flaky += 1; return ran.flaky === 1 ? reply.code(503).send({ error: 'try later' }) : { ok: ran.flaky }; });
    api.post('/api/v1/limited', async (req, reply) => { ran.flaky += 1; return reply.code(429).send({ error: 'slow down' }); });
    api.post('/api/v1/missing', async (req, reply) => { ran.missing += 1; return reply.code(404).send({ error: 'No such thing' }); });
    api.post('/api/v1/throws', async () => { ran.missing += 1; throw new Error('boom'); });
    api.get('/api/v1/items', async () => ({ ran: ran.add }));
  });
  return { a, db, idem, ran, release: () => release() };
}

const send = (a, method, url, k, extra = {}) => a.inject({ method, url, headers: { ...(k ? { 'idempotency-key': k } : {}), ...(extra.headers || {}) }, ...(extra.payload ? { payload: extra.payload } : {}) });

test('a retry with the same key gets the first answer again, replayed, and the write runs once', async () => {
  const { a, ran } = app();
  const k = key();
  const first = await send(a, 'POST', '/api/v1/items', k, { payload: { name: 'invented' } });
  assert.equal(first.statusCode, 201);
  assert.equal(first.headers['idempotent-replayed'], undefined);
  const again = await send(a, 'POST', '/api/v1/items', k, { payload: { name: 'invented' } });
  assert.equal(again.statusCode, 201);
  assert.equal(again.headers['idempotent-replayed'], 'true');
  assert.equal(again.headers.location, '/api/v1/items/1', 'headers that matter come back too');
  assert.match(again.headers['content-type'], /^application\/json/);
  assert.deepEqual(again.json(), first.json());
  assert.equal(ran.add, 1);

  // PUT and DELETE (an empty 204) the same way; the query does not count, the path does.
  const kp = key();
  await send(a, 'PUT', '/api/v1/items/7?at=1', kp);
  const put = await send(a, 'PUT', '/api/v1/items/7?at=2', kp);
  assert.equal(put.headers['idempotent-replayed'], 'true');
  assert.deepEqual(put.json(), { id: 7 });
  const kd = key();
  assert.equal((await send(a, 'DELETE', '/api/v1/items/7', kd)).statusCode, 204);
  const del = await send(a, 'DELETE', '/api/v1/items/7', kd);
  assert.equal(del.statusCode, 204);
  assert.equal(del.headers['idempotent-replayed'], 'true');
  assert.equal(del.rawPayload.length, 0);
  assert.equal(ran.add, 3);
  await a.close();
});

test('the kept answer is the JSON itself: a big one replays compressed per this request, a stream replays whole', async () => {
  const { a, ran } = app();
  const k = key();
  const first = await send(a, 'PATCH', '/api/v1/big', k, { headers: { 'accept-encoding': 'br' } });
  assert.equal(first.headers['content-encoding'], 'br');
  const plain = await send(a, 'PATCH', '/api/v1/big', k);
  assert.equal(plain.headers['idempotent-replayed'], 'true');
  assert.equal(plain.headers['content-encoding'], undefined, 'not the first answer\'s encoding');
  assert.deepEqual(plain.json(), JSON.parse(zlib.brotliDecompressSync(first.rawPayload)));
  const gz = await send(a, 'PATCH', '/api/v1/big', k, { headers: { 'accept-encoding': 'gzip' } });
  assert.equal(gz.headers['content-encoding'], 'gzip');
  assert.deepEqual(JSON.parse(zlib.gunzipSync(gz.rawPayload)), plain.json());

  const ks = key();
  const s1 = await send(a, 'POST', '/api/v1/stream', ks);
  assert.deepEqual(s1.json(), { streamed: 2 });
  const s2 = await send(a, 'POST', '/api/v1/stream', ks);
  assert.equal(s2.headers['idempotent-replayed'], 'true');
  assert.deepEqual(s2.json(), { streamed: 2 });
  assert.equal(ran.add, 2);

  // A route's own encoding is true of the kept bytes: replayed with them.
  const ke = key();
  await send(a, 'POST', '/api/v1/pre-encoded', ke);
  const pre = await send(a, 'POST', '/api/v1/pre-encoded', ke);
  assert.equal(pre.headers['idempotent-replayed'], 'true');
  assert.equal(pre.headers['content-encoding'], 'gzip');
  assert.deepEqual(JSON.parse(zlib.gunzipSync(pre.rawPayload)), { pre: 3 });
  await a.close();
});

test('the same key on another path or method is 422 idempotency_key_reused, and runs nothing', async () => {
  const { a, ran } = app();
  const k = key();
  await send(a, 'POST', '/api/v1/items', k);
  for (const [method, url] of [['POST', '/api/v1/slow'], ['DELETE', '/api/v1/items'], ['PUT', '/api/v1/items/1']]) {
    const r = await send(a, method, url, k);
    assert.equal(r.statusCode, 422, `${method} ${url}`);
    assert.deepEqual(r.json(), { error: 'idempotency_key_reused' });
  }
  assert.equal(ran.add, 1);
  assert.equal(ran.slow, 0);
  assert.equal((await send(a, 'POST', '/api/v1/items', k)).headers['idempotent-replayed'], 'true', 'still the first answer');
  await a.close();
});

test('a retry while the first is still running is 409 idempotency_in_progress with Retry-After: 1, then the answer', async () => {
  const { a, ran, release } = app();
  const k = key();
  const first = send(a, 'POST', '/api/v1/slow', k);
  await until(() => ran.slow === 1, { what: 'the first request to be running' });
  const dup = await send(a, 'POST', '/api/v1/slow', k);
  assert.equal(dup.statusCode, 409);
  assert.deepEqual(dup.json(), { error: 'idempotency_in_progress' });
  assert.equal(dup.headers['retry-after'], '1');
  release();
  assert.deepEqual((await first).json(), { slow: 1 });
  const after = await send(a, 'POST', '/api/v1/slow', k);
  assert.equal(after.headers['idempotent-replayed'], 'true');
  assert.deepEqual(after.json(), { slow: 1 });
  assert.equal(ran.slow, 1);
  await a.close();
});

test('5xx and 429 are not kept (the retry runs); a refusal (4xx) is kept like any answer', async () => {
  const { a, ran } = app();
  const k = key();
  assert.equal((await send(a, 'POST', '/api/v1/flaky', k)).statusCode, 503);
  const retry = await send(a, 'POST', '/api/v1/flaky', k);
  assert.equal(retry.statusCode, 200);
  assert.equal(retry.headers['idempotent-replayed'], undefined, 'ran again');
  assert.equal((await send(a, 'POST', '/api/v1/flaky', k)).headers['idempotent-replayed'], 'true');
  assert.equal(ran.flaky, 2);

  const kl = key();
  await send(a, 'POST', '/api/v1/limited', kl);
  await send(a, 'POST', '/api/v1/limited', kl);
  assert.equal(ran.flaky, 4, 'a 429 is retried for real');

  const kt = key();
  assert.equal((await send(a, 'POST', '/api/v1/throws', kt)).statusCode, 500);
  assert.equal((await send(a, 'POST', '/api/v1/throws', kt)).headers['idempotent-replayed'], undefined);
  assert.equal(ran.missing, 2);

  const km = key();
  assert.equal((await send(a, 'POST', '/api/v1/missing', km)).statusCode, 404);
  const again = await send(a, 'POST', '/api/v1/missing', km);
  assert.equal(again.statusCode, 404);
  assert.equal(again.headers['idempotent-replayed'], 'true');
  assert.equal(ran.missing, 3);
  await a.close();
});

test('keys are per user; no key, a read or a malformed key changes nothing', async () => {
  const { a, ran } = app();
  const k = key();
  await send(a, 'POST', '/api/v1/items', k);
  const other = await send(a, 'POST', '/api/v1/items', k, { headers: { 'x-user': '2' } });
  assert.equal(other.statusCode, 201);
  assert.equal(other.headers['idempotent-replayed'], undefined, 'another account\'s key of the same value is its own');
  assert.equal(ran.add, 2);
  await send(a, 'POST', '/api/v1/items');
  await send(a, 'POST', '/api/v1/items');
  assert.equal(ran.add, 4, 'without the header every request runs');
  const g = await send(a, 'GET', '/api/v1/items', k);
  assert.equal(g.headers['idempotent-replayed'], undefined);
  assert.deepEqual(g.json(), { ran: 4 });
  for (const bad of ['', 'has space', 'x'.repeat(256), 'ключ']) {
    const r = await a.inject({ method: 'POST', url: '/api/v1/items', headers: { 'idempotency-key': bad } });
    assert.equal(r.statusCode, 400, JSON.stringify(bad));
    assert.deepEqual(r.json(), { error: 'bad_idempotency_key' });
  }
  assert.equal(ran.add, 4);
  await a.close();
});

test('answers are kept 24 hours: after that the key runs again; the sweep drops old answers and abandoned keys', async () => {
  let now = 1_800_000_000_000;
  const { a, db, idem, ran } = app({ clock: () => now });
  const k = key();
  await send(a, 'POST', '/api/v1/items', k);
  now += DAY - 1;
  assert.equal((await send(a, 'POST', '/api/v1/items', k)).headers['idempotent-replayed'], 'true', 'within 24 h');
  now += 2;
  const late = await send(a, 'POST', '/api/v1/items', k);
  assert.equal(late.headers['idempotent-replayed'], undefined, 'after 24 h the key is new again');
  assert.equal(ran.add, 2);

  const count = () => db.prepare('SELECT COUNT(*) AS n FROM idempotency_keys').get().n;
  await send(a, 'POST', '/api/v1/items', key());
  assert.equal(count(), 2);
  assert.equal(idem.sweep(), 0, 'nothing old yet');
  now += DAY;
  assert.equal(idem.sweep(), 2);
  assert.equal(count(), 0);

  // A key left running (its request never answered) is free again after a while, and swept.
  idem.begin(1, 'abandoned', 'POST', '/api/v1/items');
  assert.equal(idem.begin(1, 'abandoned', 'POST', '/api/v1/items').kind, 'running');
  now += TEN_MIN + 1;
  assert.equal(idem.begin(1, 'abandoned', 'POST', '/api/v1/items').kind, 'run');
  now += TEN_MIN + 1;
  assert.equal(idem.sweep(), 1);
  await a.close();
});

test('a restart frees keys whose requests were cut off, and keeps finished answers', () => {
  const db = openDb(':memory:');
  const idem = new Idempotency({ db });
  assert.equal(idem.begin(1, 'cut-off', 'POST', '/api/v1/x').kind, 'run');
  assert.equal(idem.begin(1, 'finished', 'POST', '/api/v1/x').kind, 'run');
  idem.finish(1, 'finished', 200, { 'content-type': 'application/json' }, Buffer.from('{"ok":true}'));
  const again = new Idempotency({ db });
  assert.equal(again.begin(1, 'cut-off', 'POST', '/api/v1/x').kind, 'run');
  const r = again.begin(1, 'finished', 'POST', '/api/v1/x');
  assert.equal(r.kind, 'replay');
  assert.equal(r.body.toString(), '{"ok":true}');
});

test('the hourly sweep runs by itself and stops with the server', async () => {
  const db = openDb(':memory:');
  let swept = 0;
  const idem = { sweep: () => { swept += 1; } };
  const a = Fastify();
  registerIdempotency(a, idem, { sweepEveryMs: 10 });
  await a.ready();
  // until two sweeps, not a fixed 45 ms: a loaded CI box ran only one in that time
  while (swept < 2) await new Promise((r) => setTimeout(r, 5));
  await a.close();
  const after = swept;
  await new Promise((r) => setTimeout(r, 30));
  assert.equal(swept, after);
  db.close();
});

const SECRET = Buffer.from('12345678901234567890');
/** Writes without a signed-in user: no account to keep a key for. */
const PUBLIC_WRITES = new Set(['POST /api/v1/auth/login', 'POST /api/v1/pair', 'POST /api/v1/auth/passkey/options', 'POST /api/v1/auth/passkey/verify',
  'POST /api/v1/meetings/speedtest/up']);

async function gateway () {
  const tmp = fs.mkdtempSync(path.join(os.tmpdir(), 'suslik-idem-'));
  const config = loadConfig({ SUSLIK_PACE_MS: '0', SUSLIK_SECRET_KEY: crypto.randomBytes(32).toString('hex'), SUSLIK_DATA_DIR: tmp,
    SUSLIK_MEETINGS_URL: 'http://127.0.0.1:9', SUSLIK_MEETINGS_TOKEN: 'ms-secret' });
  const db = openDb(':memory:');
  const store = new Store(db);
  const auth = new Auth({ db, config });
  auth.setPassword('owner password 123');
  auth.setTotpSecret(SECRET);
  const oc = new FakeOpenClaw();
  const bridge = new Bridge({ store, oc, config });
  oc.connect();
  const gw = buildServer({ config, auth, bridge, store, heartbeatMs: 0 });
  const routes = [];
  gw.addHook('onRoute', (r) => { for (const m of [r.method].flat()) routes.push({ method: m, url: r.url }); });
  await gw.ready();
  const r = await gw.inject({ method: 'POST', url: '/api/v1/auth/login', payload: { password: 'owner password 123', totp: totpAt(SECRET, Math.floor(Date.now() / 30_000)) } });
  return { gw, db, oc, auth, routes, h: { authorization: `Bearer ${r.json().token}` } };
}

test('every signed-in write of the gateway takes Idempotency-Key (a malformed one is refused before the route runs)', async () => {
  const { gw, db, routes, h } = await gateway();
  try {
    const writes = routes.filter((r) => ['POST', 'PUT', 'PATCH', 'DELETE'].includes(r.method) && r.url.startsWith('/api/v1/') && !PUBLIC_WRITES.has(`${r.method} ${r.url}`));
    assert.ok(writes.length > 50, `found ${writes.length} write routes`);
    assert.ok(writes.some((r) => r.url === '/api/v1/meetings/*'), 'the meetings proxy too');
    for (const r of writes) {
      const url = r.url.replace(/:[A-Za-z]+/g, '1').replace('*', 'v1/people/p_1/rename');
      const res = await gw.inject({ method: r.method, url, headers: { ...h, 'idempotency-key': 'not a key' } });
      assert.equal(res.statusCode, 400, `${r.method} ${r.url}: ${res.body}`);
      assert.deepEqual(res.json(), { error: 'bad_idempotency_key' }, `${r.method} ${r.url}`);
    }
    for (const w of PUBLIC_WRITES) {
      const [method, url] = w.split(' ');
      assert.ok(gw.hasRoute({ method, url }), `${w} is still a route`);
    }
  } finally {
    await gw.close();
    db.close();
  }
});

test('the gateway: a chat made twice is one chat; a message keeps its clientId path with or without a key', async () => {
  const { gw, db, oc, auth, h } = await gateway();
  try {
    const k = key();
    const a = await gw.inject({ method: 'POST', url: '/api/v1/chats', headers: { ...h, 'idempotency-key': k }, payload: { title: 'Invented' } });
    const b = await gw.inject({ method: 'POST', url: '/api/v1/chats', headers: { ...h, 'idempotency-key': k }, payload: { title: 'Invented' } });
    assert.equal(b.headers['idempotent-replayed'], 'true');
    assert.equal(b.json().id, a.json().id);
    assert.equal(db.prepare('SELECT COUNT(*) AS n FROM chats').get().n, 1);

    // A big answer (a long draft) asked for brotli, retried without: the kept answer is the JSON, not its encoding.
    const chat = a.json().id;
    const kd = key();
    const draft = { text: 'An invented draft, long enough to be compressed. '.repeat(40), at: Date.now() };
    const d1 = await gw.inject({ method: 'PUT', url: `/api/v1/drafts/${chat}`, headers: { ...h, 'idempotency-key': kd, 'accept-encoding': 'br' }, payload: draft });
    assert.equal(d1.headers['content-encoding'], 'br');
    const d2 = await gw.inject({ method: 'PUT', url: `/api/v1/drafts/${chat}`, headers: { ...h, 'idempotency-key': kd }, payload: draft });
    assert.equal(d2.headers['idempotent-replayed'], 'true');
    assert.equal(d2.headers['content-encoding'], undefined);
    assert.deepEqual(d2.json(), JSON.parse(zlib.brotliDecompressSync(d1.rawPayload)));

    const msg = (headers) => gw.inject({ method: 'POST', url: `/api/v1/chats/${chat}/messages`, headers: { ...h, ...headers }, payload: { clientId: 'c-invented-1', text: 'hello' } });
    const m1 = await msg({ 'idempotency-key': 'm-key' });
    assert.equal(m1.statusCode, 200, m1.body);
    const m2 = await msg({ 'idempotency-key': 'm-key' });
    assert.equal(m2.headers['idempotent-replayed'], 'true');
    const m3 = await msg({});
    assert.equal(m3.statusCode, 200);
    assert.equal(m3.json().id, m1.json().id, 'the clientId alone still finds the same message');
    assert.equal(oc.calls.filter((c) => c.method === 'chat.send').length, 1, 'sent to the bot once');

    // A test account's keys go with it.
    const t = auth.createTestUser('t');
    const tt = auth.issueToken('probe', t.id, { account: 't', method: 'password' }).token;
    await gw.inject({ method: 'POST', url: '/api/v1/chats', headers: { authorization: `Bearer ${tt}`, 'idempotency-key': k }, payload: {} });
    assert.equal(db.prepare('SELECT COUNT(*) AS n FROM idempotency_keys WHERE user_id = ?').get(t.id).n, 1);
    auth.deleteUser(t.id);
    assert.equal(db.prepare('SELECT COUNT(*) AS n FROM idempotency_keys WHERE user_id = ?').get(t.id).n, 0);
  } finally {
    await gw.close();
    db.close();
  }
});

// ── answers with a sign-in's link or code to scan: never in the database. Every link and answer here is invented. ──
const MARK = 'invented-sign-in-state';
const LINK = `https://accounts.example.com/auth?client_id=invented-client&state=${MARK}`;
const TG = 'tg://login?token=invented_sign_in_state';
const QR = { rows: ['10', '01'] };
const opens = (id) => ({ id, state: 'open_url', url: LINK, message: '', at: 1 });
const GOOGLE = opens('google');
const TELEGRAM = { id: 'telegram', state: 'qr', link: TG, qr: QR, expires: 5, message: '', at: 1 };
const STARTING = { id: 'telegram', state: 'starting', message: 'Starting…', at: 1 };
const EXT = { id: 'oura', title: 'Oura', state: 'off', signin: { ways: [], login: { kind: 'oauth2', state: 'open_url', detail: '', fields: [], url: LINK } } };

/** The real connect routes over an invented connector; `answers` replaces what it gives. A new one on `db` is a restart. */
function signIns ({ db = openDb(':memory:'), clock, answers = {} } = {}) {
  const idem = new Idempotency({ db, clock });
  const a = Fastify();
  const claim = registerIdempotency(a, idem, { sweepEveryMs: 0 });
  registerCompression(a);
  const t = { a, db, idem, calls: [] };
  const all = {
    'POST /v1/logins/google': GOOGLE, 'POST /v1/logins/telegram': TELEGRAM, 'POST /v1/logins/google/input': GOOGLE,
    'POST /v1/logins/whatsapp': opens('whatsapp'), 'POST /v1/logins/whatsapp/input': opens('whatsapp'),
    'POST /v1/logins/bot': opens('bot'), 'POST /v1/logins/tailnet': opens('tailnet'),
    'GET /v1/state': { logins: { google: GOOGLE }, modules: [], keys: {}, catalog: [] }, 'PUT /v1/modules/google': {},
    'POST /v1/google/redirects': {}, 'POST /v1/google/check': {}, 'POST /v1/connectors/oura/oauth': { url: LINK },
    'POST /v1/ext/oura/signin': EXT, 'POST /v1/ext/oura/signin/input': EXT, 'PUT /v1/ext/oura': EXT,
    'DELETE /v1/ext/oura/signin': EXT.signin, 'DELETE /v1/ext/oura/accounts/work': EXT, ...answers,
  };
  const client = { enabled: true, call: async (method, path) => {
    t.calls.push(`${method} ${path}`);
    const got = all[`${method} ${path}`];
    const out = typeof got === 'function' ? await got() : got;
    if (out === undefined) assert.fail(`no invented answer for ${method} ${path}`);
    return out;
  } };
  const connect = new Connect({ client });
  const connectors = new Connectors({ client, callback: 'https://bot.example.net/api/v1/connect/oauth/callback' });
  a.register(async (api) => {
    api.addHook('preHandler', async (req) => { req.device = { id: Number(req.headers['x-device'] || 7), user_id: 1, name: 'Pixel' }; });
    api.addHook('preHandler', claim);
    registerConnect(api, connect);
    registerConnectors(api, connectors);
    registerExtensions(api, new Extensions({ connect, connectors, log: () => {} }));
  });
  t.send = ([method, url, payload], k, headers = {}) => a.inject({ method, url, payload, headers: { 'idempotency-key': k, ...headers } });
  return t;
}

const C = '/api/v1/connect';
const WITH_LINK = {
  'Google sign-in': ['POST', `${C}/google/login`, { label: 'work', redirectUri: 'http://127.0.0.1:8765/' }],
  'Telegram sign-in': ['POST', `${C}/telegram/login`, {}],
  'Tailscale sign-in': ['POST', `${C}/tailnet/login`, {}],
  'WhatsApp page': ['POST', `${C}/whatsapp/login`, {}],
  'bot page': ['POST', `${C}/bot/login`, {}],
  'Google code': ['POST', `${C}/google/code`, { state: 'x', code: 'y' }],
  'WhatsApp token': ['POST', `${C}/whatsapp/token`, { token: 'x' }],
  'module switch': ['PUT', `${C}/google/module`, { on: false }],
  redirects: ['POST', `${C}/google/redirects`, {}],
  check: ['POST', `${C}/google/check`, {}],
  'engine sign-in (Oura)': ['POST', `${C}/more/oura/oauth`, {}],
  'extension sign-in (Oura)': ['POST', `${C}/ext/oura/signin`, { way: 'oauth2' }],
  'extension input': ['POST', `${C}/ext/oura/signin/input`, { values: { code: 'x' } }],
  'extension change': ['PUT', `${C}/ext/oura`, { on: false }],
  'extension cancel': ['DELETE', `${C}/ext/oura/signin`],
  'extension account': ['DELETE', `${C}/ext/oura/accounts/work`],
};

const rowsOf = (db) => db.prepare('SELECT * FROM idempotency_keys ORDER BY key').all();

/** No part of an invented link is in any column of any saved row. */
function noLink (db) {
  const rows = rowsOf(db);
  const text = rows.map((r) => Object.values(r).map((v) => (v instanceof Uint8Array ? Buffer.from(v).toString('utf8') : String(v))).join('\n')).join('\n');
  for (const part of [MARK, LINK, TG, 'invented_sign_in', 'invented-client', 'accounts.example.com', '"rows"']) assert.equal(text.includes(part), false, part);
  return rows;
}

const notKept = (r) => {
  assert.equal(r.statusCode, 409);
  assert.equal(r.json().code, 'answer_not_kept');
  assert.match(r.json().error, /nothing ran again/);
  assert.match(r.json().error, /start a new sign-in/);
  assert.equal(r.headers['idempotent-replayed'], 'true');
  assert.equal(r.headers['cache-control'], 'no-store');
};

test('an answer with a sign-in link replays as before while this gateway runs, is never saved, and after a restart runs nothing', async () => {
  for (const [name, request] of Object.entries(WITH_LINK)) {
    const t = signIns();
    const k = key();
    const first = await t.send(request, k);
    assert.equal(first.statusCode, 200, `${name}: ${first.body}`);
    assert.ok(first.body.includes(MARK) || first.body.includes(TG), name);
    assert.equal(noLink(t.db).length, 1, name);
    const ran = t.calls.length;
    const otherBody = [request[0], request[1], ...(request[2] ? [{ other: 'body' }] : [])];
    for (const again of [await t.send(request, k), await t.send(request, k, { 'x-device': '8' }), await t.send(otherBody, k)]) {
      assert.deepEqual([again.statusCode, again.body, again.headers['content-type'], again.headers['cache-control']],
        [first.statusCode, first.body, first.headers['content-type'], first.headers['cache-control']], name);
      assert.equal(again.headers['idempotent-replayed'], 'true', name);
    }
    assert.equal(t.calls.length, ran, `${name}: no retry ran`);
    assert.equal((await t.send(['POST', `${C}/meetings/login`, {}], k)).statusCode, 422, name);
    const restarted = signIns({ db: t.db });
    for (const x of ['7', '8']) notKept(await restarted.send(request, k, { 'x-device': x }));
    notKept(await restarted.send(otherBody, k));
    assert.deepEqual(restarted.calls, [], `${name}: nothing ran after the restart`);
    noLink(t.db);
    await t.a.close();
    await restarted.a.close();
  }
});

test('a link that appears later in a sign-in is not saved; the earlier answer without one is, as before', async () => {
  let logins = {};
  const t = signIns({ answers: { 'POST /v1/logins/telegram': STARTING, 'PUT /v1/modules/telegram': {},
    'GET /v1/state': () => ({ logins, modules: [], keys: {}, catalog: [] }) } });
  const start = WITH_LINK['Telegram sign-in'];
  const change = ['PUT', `${C}/telegram/module`, { on: false }];
  const [k1, k2] = [key(), key()];
  const first = await t.send(start, k1);
  assert.deepEqual([first.json(), t.idem.memory.size], [STARTING, 0]);
  logins = { telegram: TELEGRAM };
  const later = await t.send(change, k2);
  assert.deepEqual([later.json().login.link, later.json().login.qr.rows], [TG, QR.rows]);
  assert.deepEqual([noLink(t.db).length, t.idem.memory.size], [2, 1]);
  assert.equal((await t.send(start, k1)).body, first.body);
  assert.equal((await t.send(change, k2)).body, later.body);
  const restarted = signIns({ db: t.db });
  assert.equal((await restarted.send(start, k1)).body, first.body);
  notKept(await restarted.send(change, k2));
  assert.deepEqual(restarted.calls, []);
  await t.a.close();
  await restarted.a.close();
});

test('a sign-in retry while the first runs is in progress; one cut off by a restart frees the key, as before', async () => {
  let go;
  const t = signIns({ answers: { 'POST /v1/logins/google': () => new Promise((r) => { go = () => r(GOOGLE); }) } });
  const k = key();
  const first = t.send(WITH_LINK['Google sign-in'], k).then((r) => r);
  while (!go) await new Promise((r) => setTimeout(r, 2));
  const busy = await t.send(WITH_LINK['Google sign-in'], k);
  assert.deepEqual([busy.statusCode, busy.json().error, busy.headers['retry-after']], [409, 'idempotency_in_progress', '1']);
  go();
  assert.equal((await first).json().url, LINK);
  noLink(t.db);
  await t.a.close();
  const cut = key();
  t.idem.begin(1, cut, 'POST', `${C}/google/login`);             // claimed, then the process stops
  const restarted = signIns({ db: t.db });
  assert.equal((await restarted.send(WITH_LINK['Google sign-in'], cut)).json().url, LINK);
  assert.deepEqual(restarted.calls, ['POST /v1/logins/google']);
  await restarted.a.close();
});

test('refusals of a sign-in are saved, or free the key, exactly as before', async () => {
  for (const [status, runsAgain] of [[400, false], [409, false], [429, true], [502, true]]) {
    const refused = () => { throw new ConnectError(status, 'invented', 'Refused'); };
    const t = signIns({ answers: { 'POST /v1/logins/google': refused } });
    const k = key();
    const first = await t.send(WITH_LINK['Google sign-in'], k);
    const again = await t.send(WITH_LINK['Google sign-in'], k);
    assert.deepEqual([first.statusCode, again.statusCode, again.body], [status, status, first.body]);
    assert.equal(t.calls.length, runsAgain ? 2 : 1, String(status));
    const restarted = signIns({ db: t.db });
    const later = await restarted.send(WITH_LINK['Google sign-in'], k);
    assert.equal(later.statusCode, runsAgain ? 200 : status);
    if (!runsAgain) assert.equal(later.body, first.body);
    assert.equal(restarted.calls.length, runsAgain ? 1 : 0);
    await t.a.close();
    await restarted.a.close();
  }
});

test('answers without a sign-in link are saved byte for byte as before, also over a restart', async () => {
  const server = { id: 'mine', name: 'Mine', url: 'https://mcp.example.com/x', host: 'mcp.example.com', header: '', state: 'connected', detail: '', tools: 1, at: 1 };
  const more = { id: 'oura', title: 'Oura', kind: 'form', state: 'connected', link: { title: 'Help', url: 'https://example.com/help' } };
  const ext = { ...EXT, link: more.link, signin: { ways: [], login: null } };
  for (const [request, answers] of [
    [WITH_LINK['Telegram sign-in'], { 'POST /v1/logins/telegram': STARTING }],
    [['DELETE', `${C}/google/login`], { 'DELETE /v1/logins/google': { id: 'google', state: 'cancelled', message: 'Cancelled', at: 1 } }],
    [WITH_LINK['module switch'], { 'GET /v1/state': { logins: {}, modules: [], keys: {}, catalog: [] } }],
    [WITH_LINK.check, { 'GET /v1/state': { logins: {}, modules: [], keys: {}, catalog: [] } }],
    [['POST', `${C}/custom?try=1`, { name: 'Mine', url: server.url }], { 'POST /v1/custom': server }],   // the route decides, not the request's own address
    [['POST', `${C}/more/oura`, { values: {} }], { 'POST /v1/more/oura': more }],
    [WITH_LINK['extension change'], { 'PUT /v1/ext/oura': ext }],
  ]) {
    const t = signIns({ answers });
    const k = key();
    const first = await t.send(request, k);
    assert.equal(first.statusCode, 200, first.body);
    const [row] = rowsOf(t.db);
    assert.deepEqual([row.status, row.state, JSON.parse(row.headers), Buffer.from(row.body).toString('utf8')],
      [200, 'done', { 'content-type': 'application/json; charset=utf-8', 'cache-control': 'no-store' }, first.body]);
    assert.equal(t.idem.memory.size, 0);
    const restarted = signIns({ db: t.db, answers });
    assert.deepEqual(rowsOf(t.db), [row], 'the start changes nothing');
    const again = await restarted.send(request, k);
    assert.deepEqual([again.statusCode, again.body, restarted.calls], [200, first.body, []]);
    await t.a.close();
    await restarted.a.close();
  }
});

/** Rows as a version before this one saved them: `save(path, body, method)` gives the row's key. */
function older () {
  const db = openDb(':memory:');
  const insert = db.prepare(`INSERT INTO idempotency_keys (user_id, key, method, path, state, status, headers, body, created_at)
    VALUES (1, ?, ?, ?, 'done', 200, '{"content-type":"application/json; charset=utf-8"}', ?, ?)`);
  return { db, save: (path, body, method = 'POST') => {
    const k = key();
    insert.run(k, method, path, body === null ? null : Buffer.from(body), Date.now());
    return k;
  } };
}

test('a start does only its earlier database work, and changes no old answer, with a link or without', () => {
  const { db, save } = older();
  for (const host of ['', 'http://bot.example.net', 'HTTPS://bot.example.net:8443']) {
    save(`${host}${C}/google/login`, JSON.stringify(GOOGLE));
    save(`${host}/api/v1/%63onnect/google/login`, JSON.stringify(GOOGLE));
    save(`${host}${C}/google/redirects`, `not JSON ${MARK}`);
    save(`${host}${C}/custom`, JSON.stringify({ id: 'mine', url: 'https://mcp.example.com/x' }));
    save(`${host}/api/v1/items`, JSON.stringify({ url: 'https://example.com/kept' }));
  }
  save(`${C}/google/module`, JSON.stringify({ id: 'google', login: GOOGLE }), 'PUT');
  save(`${C}/ext/oura/signin`, JSON.stringify(EXT.signin), 'DELETE');
  save(`${C}/more/oura`, null);
  const before = rowsOf(db);
  const sql = [];
  const watched = new Proxy(db, { get: (d, name) => (name === 'prepare'
    ? (q) => { sql.push(q); return d.prepare(q); }
    : typeof d[name] === 'function' ? d[name].bind(d) : d[name]) });
  new Idempotency({ db: watched });
  assert.deepEqual(sql, [
    "DELETE FROM idempotency_keys WHERE state = 'running'",
    "DELETE FROM idempotency_keys WHERE created_at <= ? OR (state = 'running' AND created_at <= ?)",
  ]);
  assert.deepEqual(rowsOf(db), before);
});

test('an old answer with a link, or that cannot be read, is not given out, also after another restart; nothing runs and no row changes', async () => {
  const { db, save } = older();
  const { link, qr, ...shown } = TELEGRAM;       // a link alone, and a code to scan alone, are each enough
  const old = [
    ['Google sign-in', GOOGLE], ['Telegram sign-in', TELEGRAM], ['Telegram sign-in', { ...shown, link }],
    ['Telegram sign-in', { ...shown, qr }], ['WhatsApp page', opens('whatsapp')], ['bot page', opens('bot')],
    ['engine sign-in (Oura)', { url: LINK }], ['check', { login: GOOGLE }], ['extension sign-in (Oura)', EXT],
  ].map(([name, body]) => [name, save(WITH_LINK[name][1], JSON.stringify(body))]);
  old.push(['redirects', save(`${C}/google/redirects`, `not JSON ${MARK}`)]);
  const before = rowsOf(db);
  for (let start = 0; start < 2; start++) {
    const t = signIns({ db });
    for (const [name, k] of old) for (const x of ['7', '8']) notKept(await t.send(WITH_LINK[name], k, { 'x-device': x }));
    assert.deepEqual([t.calls, t.idem.memory.size], [[], 0]);
    assert.deepEqual(rowsOf(db), before);
    await t.a.close();
  }
});

test('an old PUT or DELETE answer with a link is not given out, also after another restart', async () => {
  for (const [name, body] of [['module switch', { id: 'google', login: GOOGLE }], ['extension change', EXT], ['extension cancel', EXT.signin]]) {
    const { db, save } = older();
    const request = WITH_LINK[name];
    const k = save(request[1], JSON.stringify(body), request[0]);
    const before = rowsOf(db);
    for (let start = 0; start < 2; start++) {
      const t = signIns({ db });
      for (const x of ['7', '8']) notKept(await t.send(request, k, { 'x-device': x }));
      assert.deepEqual(t.calls, []);
      assert.deepEqual(rowsOf(db), before);
      await t.a.close();
    }
  }
});

test('old answers without a link, and of the owner\'s own servers, are given out as before', async () => {
  const { db, save } = older();
  const server = 'https://mcp.example.com/x';
  const old = [
    [WITH_LINK['Telegram sign-in'], JSON.stringify(STARTING)],
    [['POST', `${C}/custom`, { name: 'Mine', url: server }], JSON.stringify({ id: 'mine', url: server })],
    [['POST', `${C}/more/oura`, { values: {} }], null],
  ].map(([request, body]) => [request, body, save(request[1], body)]);
  const before = rowsOf(db);
  const t = signIns({ db });
  for (const [request, body, k] of old) {
    const r = await t.send(request, k);
    assert.deepEqual([r.statusCode, r.body, r.headers['idempotent-replayed']], [200, body ?? '', 'true']);
  }
  assert.deepEqual(t.calls, []);
  assert.deepEqual(rowsOf(db), before);
  await t.a.close();
});

test('when the row itself cannot be read, a retry fails, gives no link and runs nothing', async () => {
  const { db, save } = older();
  const k = save(`${C}/google/login`, JSON.stringify(GOOGLE));
  const broken = new Proxy(db, { get: (d, name) => (name === 'prepare'
    ? (sql) => { if (/^SELECT (\*|user_id|body)/.test(sql)) throw new Error('invented read error'); return d.prepare(sql); }
    : typeof d[name] === 'function' ? d[name].bind(d) : d[name]) });
  const t = signIns({ db: broken });
  const r = await t.send(WITH_LINK['Google sign-in'], k);
  assert.deepEqual([r.statusCode, r.body.includes(MARK), t.calls], [500, false, []]);
  await t.a.close();
});

test('when two requests finish one key, the last answer replays in every order, as before', () => {
  const PLAIN = '{"state":"starting"}';
  const link = (n) => JSON.stringify({ ...GOOGLE, at: n });
  for (const [first, second] of [[link(1), PLAIN], [PLAIN, link(1)], [link(1), link(2)], [PLAIN, PLAIN]]) {
    let now = 1_000_000_000_000;
    const db = openDb(':memory:');
    const idem = new Idempotency({ db, clock: () => now });
    const claim = () => idem.begin(1, 'slow', 'POST', `${C}/google/login`);
    claim();
    now += TEN_MIN + 1;
    assert.equal(claim().kind, 'run');
    for (const body of [first, second]) {
      idem[body === PLAIN ? 'finish' : 'finishInMemory'](1, 'slow', 200, {}, Buffer.from(body));
      assert.equal(claim().body.toString(), body);
    }
    idem.release(1, 'slow');                     // a 5xx after it changes nothing
    assert.equal(claim().body.toString(), second);
    assert.equal(idem.memory.size, second === PLAIN ? 0 : 1);
    noLink(db);
    db.close();
  }
});

test('an answer that finishes after its row is gone is not given out: the retry runs, as before', () => {
  const idem = new Idempotency({ db: openDb(':memory:') });
  const claim = () => idem.begin(1, 'gone', 'POST', `${C}/google/login`);
  claim();
  idem.release(1, 'gone');
  idem.finishInMemory(1, 'gone', 200, {}, Buffer.from(JSON.stringify(GOOGLE)));
  assert.equal(claim().kind, 'run');
  assert.equal(idem.memory.size, 0);
});

test('the memory copy goes with its row, and is not made when the row cannot be saved', async () => {
  let now = 1_000_000_000_000;
  const t = signIns({ clock: () => now });
  const k = key();
  await t.send(WITH_LINK['Google sign-in'], k);
  assert.equal(t.idem.memory.size, 1);
  now += DAY;
  await t.send(WITH_LINK['Google sign-in'], k);
  assert.equal(t.calls.length, 2, 'after 24 hours it runs, as before');
  now += DAY;
  t.idem.sweep();
  assert.equal(t.idem.memory.size, 0);
  t.db.exec("CREATE TRIGGER no_update BEFORE UPDATE ON idempotency_keys BEGIN SELECT RAISE(ABORT, 'full'); END");
  assert.equal((await t.send(WITH_LINK['Google sign-in'], key())).statusCode, 500);
  assert.equal(t.idem.memory.size, 0);
  noLink(t.db);
  await t.a.close();
});

test('when two requests finish one key (the first took over 10 minutes), the last answer replays, as before', () => {
  let now = 1_000_000_000_000;
  const idem = new Idempotency({ db: openDb(':memory:'), clock: () => now });
  const claim = () => idem.begin(1, 'slow', 'POST', `${C}/google/login`);
  assert.equal(claim().kind, 'run');
  now += TEN_MIN + 1;
  assert.equal(claim().kind, 'run');
  idem.finishInMemory(1, 'slow', 200, {}, Buffer.from(JSON.stringify(GOOGLE)));
  assert.equal(claim().body.toString(), JSON.stringify(GOOGLE));
  idem.finish(1, 'slow', 200, {}, Buffer.from('{"state":"starting"}'));
  assert.equal(claim().body.toString(), '{"state":"starting"}');
  assert.equal(idem.memory.size, 0);
});
