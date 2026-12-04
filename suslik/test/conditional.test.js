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
import { etagOf, ifNoneMatch, isSecretRoute, registerConditionalGet } from '../src/conditional.js';
import { registerCompression } from '../src/compress.js';
import { openDb, Store } from '../src/db.js';
import { Auth, totpAt } from '../src/auth.js';
import { Bridge } from '../src/bridge.js';
import { Files } from '../src/files.js';
import { buildServer } from '../src/server.js';
import { loadConfig } from './test-config.js';
import { FakeOpenClaw } from './fake-openclaw.js';
import { storeAndroid } from '../src/app-releases.js';

const LIST = { chats: Array.from({ length: 80 }, (_, i) => ({ id: i, title: `Invented chat ${i}`, unread: i % 3 })) };

/** The two hooks as buildServer registers them, over routes shaped like the gateway's. */
function app () {
  const a = Fastify();
  registerConditionalGet(a);
  registerCompression(a);
  let n = 0;
  a.get('/api/v1/list', async () => LIST);
  a.get('/api/v1/counter', async () => ({ n }));
  a.post('/api/v1/counter', async () => ({ n: ++n }));
  a.get('/api/v1/was-no-store', async (req, reply) => { reply.header('cache-control', 'no-store'); return { progress: 3 }; });
  a.get('/api/v1/own-etag', async (req, reply) => { reply.header('etag', '"v7"'); return { v: 7 }; });
  a.get('/api/v1/text', async (req, reply) => reply.type('text/plain').send('plain'));
  a.get('/api/v1/stream', async (req, reply) => reply.type('application/json').send(Readable.from([Buffer.from('{"a":1}')])));
  a.get('/api/v1/part', async (req, reply) => reply.code(206).header('content-range', 'bytes 0-6/20').type('application/json').send('{"a":1}'));
  a.get('/api/v1/missing', async (req, reply) => reply.code(404).send({ error: 'No such thing' }));
  a.get('/app/version.json', async (req, reply) => { reply.header('cache-control', 'no-store'); return { versionCode: 1 }; });
  for (const p of ['/api/v1/secrets', '/api/v1/secrets/changes/:id', '/api/v1/secure', '/api/v1/secure/ops/:id', '/api/v1/connect/:id/login', '/api/v1/meetings/*']) {
    a.get(p, async () => ({ token: 'invented-secret' }));
  }
  a.get('/api/v1/connect', async () => ({ connections: [] }));
  return a;
}

const get = (a, url, headers = {}) => a.inject({ method: 'GET', url, headers });

test('etagOf is a weak validator of the bytes; ifNoneMatch compares weakly, in lists and with *', () => {
  const e = etagOf('{"a":1}');
  assert.match(e, /^W\/"[A-Za-z0-9_-]{22}"$/);
  assert.equal(etagOf(Buffer.from('{"a":1}')), e, 'string and Buffer of the same bytes');
  assert.notEqual(etagOf('{"a":2}'), e);
  assert.equal(ifNoneMatch(e, e), true);
  assert.equal(ifNoneMatch(e.slice(2), e), true, 'a client that dropped W/ still matches (weak comparison)');
  assert.equal(ifNoneMatch(`"x", ${e}`, e), true);
  assert.equal(ifNoneMatch('*', e), true);
  assert.equal(ifNoneMatch('W/"other"', e), false);
  assert.equal(ifNoneMatch('', e), false);
  assert.equal(ifNoneMatch(undefined, e), false);
});

test('a JSON read gets an ETag and private, no-cache; If-None-Match with it is a 304 with no body', async () => {
  const a = app();
  const first = await get(a, '/api/v1/list');
  assert.equal(first.statusCode, 200);
  assert.equal(first.headers['cache-control'], 'private, no-cache');
  assert.equal(first.headers.etag, etagOf(JSON.stringify(LIST)));
  assert.deepEqual(first.json(), LIST);

  const again = await get(a, '/api/v1/list', { 'if-none-match': first.headers.etag });
  assert.equal(again.statusCode, 304);
  assert.equal(again.rawPayload.length, 0);
  assert.equal(again.headers.etag, first.headers.etag, 'the 304 names the validator');
  assert.equal(again.headers['cache-control'], 'private, no-cache');
  assert.equal(again.headers['content-length'], undefined);
  assert.equal(again.headers['content-type'], undefined);
  assert.equal(again.headers['content-encoding'], undefined);

  const stale = await get(a, '/api/v1/list', { 'if-none-match': 'W/"something-older"' });
  assert.equal(stale.statusCode, 200);
  assert.deepEqual(stale.json(), LIST);
  await a.close();
});

test('the ETag follows the body: a change gives a new one and the old one no longer matches', async () => {
  const a = app();
  const before = await get(a, '/api/v1/counter');
  await a.inject({ method: 'POST', url: '/api/v1/counter' });
  const after = await get(a, '/api/v1/counter', { 'if-none-match': before.headers.etag });
  assert.equal(after.statusCode, 200);
  assert.deepEqual(after.json(), { n: 1 });
  assert.notEqual(after.headers.etag, before.headers.etag);
  assert.equal((await get(a, '/api/v1/counter', { 'if-none-match': after.headers.etag })).statusCode, 304);
  await a.close();
});

test('the ETag is of the JSON, not of its encoding: brotli, gzip and identity share it and all revalidate', async () => {
  const a = app();
  const br = await get(a, '/api/v1/list', { 'accept-encoding': 'br' });
  const gz = await get(a, '/api/v1/list', { 'accept-encoding': 'gzip' });
  const id = await get(a, '/api/v1/list');
  assert.equal(br.headers['content-encoding'], 'br');
  assert.deepEqual(JSON.parse(zlib.brotliDecompressSync(br.rawPayload)), LIST);
  assert.equal(gz.headers['content-encoding'], 'gzip');
  assert.equal(br.headers.etag, id.headers.etag);
  assert.equal(gz.headers.etag, id.headers.etag);
  const cond = await get(a, '/api/v1/list', { 'accept-encoding': 'br', 'if-none-match': id.headers.etag });
  assert.equal(cond.statusCode, 304);
  assert.equal(cond.headers['content-encoding'], undefined, 'nothing to encode');
  assert.equal(cond.rawPayload.length, 0);
  await a.close();
});

test('a route that said no-store is cacheable now unless it is secret-bearing; a route\'s own ETag is kept', async () => {
  const a = app();
  const r = await get(a, '/api/v1/was-no-store');
  assert.equal(r.headers['cache-control'], 'private, no-cache');
  assert.ok(r.headers.etag);
  const own = await get(a, '/api/v1/own-etag');
  assert.equal(own.headers.etag, '"v7"');
  assert.equal((await get(a, '/api/v1/own-etag', { 'if-none-match': '"v7"' })).statusCode, 304);
  await a.close();
});

test('secret-bearing routes keep no-store and get no validator, If-None-Match or not', async () => {
  const a = app();
  for (const url of ['/api/v1/secrets', '/api/v1/secrets/changes/c1', '/api/v1/secure', '/api/v1/secure/ops/o1', '/api/v1/connect/google/login',
    '/api/v1/meetings/v1/speedtest/link', '/api/v1/meetings/v1/%73peedtest/link', '/api/v1/%73ecrets', '/api/v1/secure?x=1']) {
    const r = await get(a, url, { 'if-none-match': '*' });
    assert.equal(r.statusCode, 200, url);
    assert.equal(r.headers['cache-control'], 'no-store', url);
    assert.equal(r.headers.etag, undefined, url);
    assert.equal(r.json().token, 'invented-secret', url);
  }
  const overview = await get(a, '/api/v1/connect');
  assert.equal(overview.headers['cache-control'], 'private, no-cache', 'the connections overview is no secret');
  const meetings = await get(a, '/api/v1/meetings/v1/recordings');
  assert.ok(meetings.headers.etag, 'only the speed test link under the meetings proxy is secret');
  assert.equal(isSecretRoute('/api/v1/secretsauce'), false);
  assert.equal(isSecretRoute('/api/v1/connect/google'), false);
  assert.equal(isSecretRoute('/api/v1/x', '/api/v1/secrets/changes/:id'), true, 'by the route that answered');
  await a.close();
});

test('writes, other paths, non-JSON, streams, partial answers, errors and HEAD go out untouched', async () => {
  const a = app();
  const post = await a.inject({ method: 'POST', url: '/api/v1/counter', headers: { 'if-none-match': '*' } });
  assert.equal(post.statusCode, 200);
  assert.equal(post.headers.etag, undefined);
  const version = await get(a, '/app/version.json', { 'if-none-match': '*' });
  assert.equal(version.statusCode, 200);
  assert.equal(version.headers['cache-control'], 'no-store', 'the update manifest outside /api/v1');
  assert.equal(version.headers.etag, undefined);
  for (const url of ['/api/v1/text', '/api/v1/stream', '/api/v1/part', '/api/v1/missing']) {
    const r = await get(a, url, { 'if-none-match': '*' });
    assert.notEqual(r.statusCode, 304, url);
    assert.equal(r.headers.etag, undefined, url);
    assert.equal(r.headers['cache-control'], undefined, url);
  }
  const head = await a.inject({ method: 'HEAD', url: '/api/v1/list', headers: { 'if-none-match': '*' } });
  assert.equal(head.statusCode, 200);
  await a.close();
});

const SECRET = Buffer.from('12345678901234567890');

async function gateway () {
  const tmp = fs.mkdtempSync(path.join(os.tmpdir(), 'suslik-cond-'));
  const config = loadConfig({ SUSLIK_PACE_MS: '0', SUSLIK_SECRET_KEY: crypto.randomBytes(32).toString('hex'), SUSLIK_DATA_DIR: tmp, SUSLIK_APP_DIR: path.join(tmp, 'app'),
    SUSLIK_AGENT_UPLOADS_DIR: '/agent/inbound/suslik', SUSLIK_MEDIA_DIR: path.join(tmp, 'media') });
  const db = openDb(':memory:');
  const store = new Store(db);
  const auth = new Auth({ db, config });
  auth.setPassword('owner password 123');
  auth.setTotpSecret(SECRET);
  const files = new Files({ db, uploadsDir: config.uploadsDir, agentUploadsDir: config.agentUploadsDir, mediaDir: config.mediaDir, maxUploadBytes: 2 ** 20 });
  const oc = new FakeOpenClaw();
  const bridge = new Bridge({ store, oc, config, files });
  oc.connect();
  const gw = buildServer({ config, auth, bridge, store, files, heartbeatMs: 0 });
  const r = await gw.inject({ method: 'POST', url: '/api/v1/auth/login', payload: { password: 'owner password 123', totp: totpAt(SECRET, Math.floor(Date.now() / 30_000)) } });
  return { gw, db, tmp, h: { authorization: `Bearer ${r.json().token}` } };
}

test('the gateway has the hook: its reads revalidate, file and update downloads still range', async () => {
  const { gw, db, tmp, h } = await gateway();
  try {
    for (const url of ['/api/v1/me', '/api/v1/chats', '/api/v1/settings']) {
      const r = await get(gw, url, h);
      assert.equal(r.statusCode, 200, url);
      assert.match(r.headers.etag, /^W\/"/, url);
      assert.equal(r.headers['cache-control'], 'private, no-cache', url);
      const again = await get(gw, url, { ...h, 'if-none-match': r.headers.etag });
      assert.equal(again.statusCode, 304, url);
      assert.equal(again.rawPayload.length, 0, url);
    }
    assert.equal((await get(gw, '/api/v1/chats', { 'if-none-match': '*' })).statusCode, 401, 'no 304 without a session');

    // A list big enough to be compressed: one ETag whatever the encoding, so a client revalidates across them.
    const chat = (await gw.inject({ method: 'POST', url: '/api/v1/chats', headers: h, payload: { title: 'Invented chat' } })).json();
    await gw.inject({ method: 'PUT', url: `/api/v1/drafts/${chat.id}`, headers: h, payload: { text: 'An invented draft that is long enough to be compressed. '.repeat(40), at: Date.now() } });
    const br = await get(gw, '/api/v1/drafts', { ...h, 'accept-encoding': 'br' });
    const plain = await get(gw, '/api/v1/drafts', h);
    assert.equal(br.headers['content-encoding'], 'br', `${plain.rawPayload.length} bytes`);
    assert.equal(br.headers.etag, plain.headers.etag);
    assert.equal(br.headers.etag, etagOf(plain.rawPayload));
    assert.equal((await get(gw, '/api/v1/drafts', { ...h, 'accept-encoding': 'gzip', 'if-none-match': br.headers.etag })).statusCode, 304);

    // An uploaded file: whole and ranged downloads are streams, never validated or cut short by If-None-Match.
    const bytes = crypto.randomBytes(5000);
    const up = (await gw.inject({ method: 'POST', url: '/api/v1/uploads', headers: h, payload: { name: 'invented.pdf', size: bytes.length } })).json();
    await gw.inject({ method: 'PATCH', url: `/api/v1/uploads/${up.fileId}`, headers: { ...h, 'upload-offset': '0', 'content-type': 'application/offset+octet-stream' }, payload: bytes });
    const part = await get(gw, `/api/v1/files/${up.fileId}`, { ...h, range: 'bytes=10-19', 'if-none-match': '*' });
    assert.equal(part.statusCode, 206);
    assert.equal(part.headers['content-range'], 'bytes 10-19/5000');
    assert.deepEqual(part.rawPayload, bytes.subarray(10, 20));
    const whole = await get(gw, `/api/v1/files/${up.fileId}`, { ...h, 'if-none-match': '*' });
    assert.equal(whole.statusCode, 200);
    assert.deepEqual(whole.rawPayload, bytes);

    // The APK: its own strong ETag (the SHA-256) and If-Range resume as before.
    const apk = Buffer.concat([Buffer.from('PK'), crypto.randomBytes(3000)]);
    const sha = crypto.createHash('sha256').update(apk).digest('hex');
    fs.mkdirSync(path.join(tmp, 'app'), { recursive: true });
    fs.writeFileSync(path.join(tmp, 'app', '.t.apk'), apk);
    storeAndroid(path.join(tmp, 'app'), { versionCode: 3, versionName: '0.3', size: apk.length, sha256: sha, notes: [] }, path.join(tmp, 'app', '.t.apk'));
    const resume = await get(gw, '/app/suslik.apk', { range: 'bytes=1000-', 'if-range': `"${sha}"`, 'if-none-match': `"${sha}"` });
    assert.equal(resume.statusCode, 206);
    assert.equal(resume.headers.etag, `"${sha}"`);
    assert.equal(resume.headers['cache-control'], 'no-store');
    assert.deepEqual(resume.rawPayload, apk.subarray(1000));
    const manifest = await get(gw, '/app/version.json', { 'if-none-match': '*' });
    assert.equal(manifest.statusCode, 200);
    assert.equal(manifest.headers['cache-control'], 'no-store');
  } finally {
    await gw.close();
    db.close();
  }
});
