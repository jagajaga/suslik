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
import { chooseEncoding, registerCompression } from '../src/compress.js';
import { openDb, Store } from '../src/db.js';
import { Auth } from '../src/auth.js';
import { Bridge } from '../src/bridge.js';
import { buildServer } from '../src/server.js';
import { loadConfig } from './test-config.js';
import { FakeOpenClaw } from './fake-openclaw.js';

// Something shaped like the circles answer: many similar people, ~50 KB.
const BIG = {
  view: 'network',
  nodes: Array.from({ length: 300 }, (_, i) => ({ id: `p_${i}`, kind: 'person', label: `Person ${i}`, name: `Person number ${i}`, group: i % 8, weight: (i % 10) / 10, meta: { circle: i % 8, ties: i % 7 } })),
  note: 'Привет — UTF-8 survives',
};
const SMALL = { ok: true, openclaw: 'ready' };

function app () {
  const a = Fastify();
  registerCompression(a);
  a.get('/big', async () => BIG);
  a.head('/big-head', async (req, reply) => reply.type('application/json; charset=utf-8').send(JSON.stringify(BIG)));
  a.get('/small', async () => SMALL);
  a.get('/text', async (req, reply) => reply.type('text/plain; charset=utf-8').send(JSON.stringify(BIG)));
  a.get('/html', async (req, reply) => reply.type('text/html; charset=utf-8').send('<p>' + 'x'.repeat(5000)));
  a.get('/stream', async (req, reply) => reply.type('application/json').send(Readable.from([Buffer.from(JSON.stringify(BIG))])));
  a.get('/apk', async (req, reply) => reply.type('application/vnd.android.package-archive').send(Buffer.alloc(8000, 7)));
  a.get('/encoded', async (req, reply) => reply.type('application/json').header('content-encoding', 'gzip').send(zlib.gzipSync(JSON.stringify(BIG))));
  a.get('/error', async (req, reply) => reply.code(404).send({ error: 'x'.repeat(2000) }));
  return a;
}

const get = (a, url, ae, method = 'GET') => a.inject({ method, url, headers: ae == null ? {} : { 'accept-encoding': ae } });
const original = Buffer.from(JSON.stringify(BIG));

test('chooseEncoding: brotli by name, gzip fallback, q=0 refuses', () => {
  assert.equal(chooseEncoding('br, gzip'), 'br');
  assert.equal(chooseEncoding('gzip, deflate, br, zstd'), 'br'); // browsers
  assert.equal(chooseEncoding('gzip'), 'gzip'); // OkHttp (the Android app)
  assert.equal(chooseEncoding('gzip;q=1.0, br;q=0.5'), 'gzip');
  assert.equal(chooseEncoding('br;q=0, gzip'), 'gzip');
  assert.equal(chooseEncoding('br;q=0, gzip;q=0'), null);
  assert.equal(chooseEncoding('gzip; q=0'), null);
  assert.equal(chooseEncoding('BR'), 'br');
  assert.equal(chooseEncoding('*'), 'gzip'); // a wildcard never means brotli
  assert.equal(chooseEncoding('*;q=0'), null);
  assert.equal(chooseEncoding('identity'), null);
  assert.equal(chooseEncoding('deflate'), null);
  assert.equal(chooseEncoding(''), null);
  assert.equal(chooseEncoding(undefined), null);
});

test('a big JSON answer is brotli when the client takes it, gzip otherwise, and decodes to the same bytes', async () => {
  const a = app();
  const br = await get(a, '/big', 'gzip, deflate, br');
  assert.equal(br.statusCode, 200);
  assert.equal(br.headers['content-encoding'], 'br');
  assert.match(br.headers.vary, /accept-encoding/i);
  assert.match(br.headers['content-type'], /^application\/json/);
  assert.equal(Number(br.headers['content-length']), br.rawPayload.length);
  assert.ok(br.rawPayload.length < original.length / 5, `br ${br.rawPayload.length} of ${original.length}`);
  assert.deepEqual(zlib.brotliDecompressSync(br.rawPayload), original);

  const gz = await get(a, '/big', 'gzip');
  assert.equal(gz.headers['content-encoding'], 'gzip');
  assert.equal(Number(gz.headers['content-length']), gz.rawPayload.length);
  assert.deepEqual(JSON.parse(zlib.gunzipSync(gz.rawPayload)), BIG);

  const refused = await get(a, '/big', 'br;q=0, gzip');
  assert.equal(refused.headers['content-encoding'], 'gzip');
});

test('identity without Accept-Encoding, with q=0 or with codings it does not do', async () => {
  const a = app();
  for (const ae of [null, '', 'identity', 'gzip;q=0', 'br;q=0, gzip;q=0', 'deflate']) {
    const r = await get(a, '/big', ae);
    assert.equal(r.headers['content-encoding'], undefined, `accept-encoding ${ae}`);
    assert.equal(Number(r.headers['content-length']), original.length);
    assert.deepEqual(r.json(), BIG);
    assert.match(r.headers.vary, /accept-encoding/i, 'a cache must not hand this to a client that takes br');
  }
});

test('small bodies, non-JSON, streams, downloads, HEAD and already-encoded answers go out untouched', async () => {
  const a = app();
  const small = await get(a, '/small', 'br, gzip');
  assert.equal(small.headers['content-encoding'], undefined);
  assert.deepEqual(small.json(), SMALL);

  for (const url of ['/text', '/html', '/apk']) {
    const r = await get(a, url, 'br, gzip');
    assert.equal(r.headers['content-encoding'], undefined, url);
    assert.equal(r.headers.vary, undefined, url);
  }

  const stream = await get(a, '/stream', 'br, gzip');
  assert.equal(stream.headers['content-encoding'], undefined);
  assert.deepEqual(stream.rawPayload, original);

  const head = await get(a, '/big-head', 'br, gzip', 'HEAD');
  assert.equal(head.headers['content-encoding'], undefined);

  const encoded = await get(a, '/encoded', 'br, gzip');
  assert.equal(encoded.headers['content-encoding'], 'gzip');
  assert.deepEqual(zlib.gunzipSync(encoded.rawPayload), original); // not encoded twice
});

test('error JSON is encoded like any other answer', async () => {
  const r = await get(app(), '/error', 'br');
  assert.equal(r.statusCode, 404);
  assert.equal(r.headers['content-encoding'], 'br');
  assert.equal(JSON.parse(zlib.brotliDecompressSync(r.rawPayload)).error.length, 2000);
});

test('the gateway server compresses its JSON (buildServer has the hook)', async () => {
  const config = loadConfig({ SUSLIK_PACE_MS: '0', SUSLIK_SECRET_KEY: crypto.randomBytes(32).toString('hex'), SUSLIK_APP_DIR: fs.mkdtempSync(path.join(os.tmpdir(), 'suslik-app-')), SUSLIK_APP_CERT_SHA256: 'AA:BB:CC' });
  const db = openDb(':memory:');
  const store = new Store(db);
  const gw = buildServer({ config, auth: new Auth({ db, config }), bridge: new Bridge({ store, oc: new FakeOpenClaw(), config }), store, heartbeatMs: 0 });
  try {
    // Unauthenticated: the not-found answer echoes the path, so a long one is over the threshold.
    const url = `/no-such-${'x'.repeat(1200)}`;
    const br = await gw.inject({ url, headers: { 'accept-encoding': 'br, gzip' } });
    assert.equal(br.statusCode, 404);
    assert.equal(br.headers['content-encoding'], 'br');
    assert.match(JSON.parse(zlib.brotliDecompressSync(br.rawPayload)).message, /not found/);
    const plain = await gw.inject({ url });
    assert.equal(plain.headers['content-encoding'], undefined);
    assert.match(plain.json().message, /not found/);
  } finally {
    await gw.close();
    db.close();
  }
});
