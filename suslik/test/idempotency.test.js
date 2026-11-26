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
import { buildServer } from '../src/server.js';
import { loadConfig } from './test-config.js';
import { FakeOpenClaw } from './fake-openclaw.js';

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
  await new Promise((r) => setTimeout(r, 20));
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
  await new Promise((r) => setTimeout(r, 45));
  assert.ok(swept >= 2, `swept ${swept} times`);
  await a.close();
  const after = swept;
  await new Promise((r) => setTimeout(r, 30));
  assert.equal(swept, after);
  db.close();
});

const SECRET = Buffer.from('12345678901234567890');
/** Writes without a signed-in user: no account to keep a key for. */
const PUBLIC_WRITES = new Set(['POST /api/v1/auth/login', 'POST /api/v1/pair', 'POST /api/v1/auth/passkey/options', 'POST /api/v1/auth/passkey/verify',
  'POST /api/v1/app/publish', 'POST /api/v1/app/publish-mac', 'POST /api/v1/meetings/speedtest/up']);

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
