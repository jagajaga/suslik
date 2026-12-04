// SPDX-License-Identifier: AGPL-3.0-only
import { test } from 'node:test';
import assert from 'node:assert/strict';
import crypto from 'node:crypto';
import fs from 'node:fs';
import os from 'node:os';
import path from 'node:path';
import { openDb, Store } from '../src/db.js';
import { Auth } from '../src/auth.js';
import { Bridge } from '../src/bridge.js';
import { buildServer } from '../src/server.js';
import { loadConfig } from './test-config.js';
import { storeMac } from '../src/app-releases.js';
import { FakeOpenClaw } from './fake-openclaw.js';

const SIG = 'A'.repeat(86) + '==';
const BASE = 'https://suslik.example.com/secure/suslik-app';

async function setup (env = {}, requestLog = null) {
  const appDir = fs.mkdtempSync(path.join(os.tmpdir(), 'suslik-mac-'));
  const config = loadConfig({ SUSLIK_PACE_MS: '0', SUSLIK_SECRET_KEY: crypto.randomBytes(32).toString('hex'), SUSLIK_APP_DIR: appDir, ...env });
  const db = openDb(':memory:');
  const store = new Store(db);
  const auth = new Auth({ db, config });
  const oc = new FakeOpenClaw();
  const bridge = new Bridge({ store, oc, config });
  const app = buildServer({ config, auth, bridge, store, requestLog });
  return { app, appDir };
}

const zip = (n = 4000) => Buffer.concat([Buffer.from('PK\x03\x04'), crypto.randomBytes(n)]);
/** A checked build as app-releases.js stores it (the checks themselves: app-releases.test.js). */
function publish (appDir, { body = zip(), version = '0.1', build = 7, sig = SIG, notes = [] } = {}) {
  const tmp = path.join(appDir, `.t-${build}-${crypto.randomBytes(3).toString('hex')}`);
  fs.mkdirSync(appDir, { recursive: true });
  fs.writeFileSync(tmp, body);
  return storeMac(appDir, [{ version, build, length: body.length, edSignature: sig, minimumSystemVersion: '26.0',
    sha256: crypto.createHash('sha256').update(body).digest('hex'), pubDate: new Date().toUTCString(), notes, tmp }], BASE);
}

test('there is no way to push a Mac build to the server', async () => {
  const { app, appDir } = await setup();
  assert.equal((await app.inject({ url: '/app/mac/appcast.xml' })).statusCode, 404);
  const r = await app.inject({ method: 'POST', url: `/api/v1/app/publish-mac?version=1&build=1&length=6&edSignature=${SIG}`, payload: zip(2), headers: { 'content-type': 'application/zip', authorization: 'Bearer x' } });
  assert.equal(r.statusCode, 404);
  assert.equal(fs.existsSync(path.join(appDir, 'mac')), false);
  await app.close();
});

test('the appcast lists the newest five builds with signature, length and minimum macOS; older zips are removed', async () => {
  const { app, appDir } = await setup();
  const bodies = {};
  for (const build of [3, 1, 2, 4, 5, 6, 7]) {
    bodies[build] = zip(1000 + build);
    publish(appDir, { body: bodies[build], build, version: `0.${build}`, sig: `${'B'.repeat(85)}${build}==` });
  }
  const feed = await app.inject({ url: '/app/mac/appcast.xml' });
  assert.equal(feed.statusCode, 200);
  assert.equal(feed.headers['cache-control'], 'no-store');
  assert.match(feed.headers['content-type'], /^application\/xml/);
  const x = feed.body;
  assert.match(x, /^<\?xml version="1.0" encoding="utf-8"\?>\n<rss version="2.0" xmlns:sparkle="http:\/\/www.andymatuschak.org\/xml-namespaces\/sparkle">/);
  const versions = [...x.matchAll(/<sparkle:version>(\d+)<\/sparkle:version>/g)].map((m) => Number(m[1]));
  assert.deepEqual(versions, [7, 6, 5, 4, 3], 'newest five, newest first');
  const items = x.split('<item>').slice(1);
  assert.match(items[0], /<sparkle:shortVersionString>0\.7<\/sparkle:shortVersionString>/);
  assert.match(items[0], /<sparkle:minimumSystemVersion>26\.0<\/sparkle:minimumSystemVersion>/);
  assert.match(items[0], /<pubDate>\w{3}, \d\d \w{3} \d{4} \d\d:\d\d:\d\d GMT<\/pubDate>/);
  assert.ok(items[0].includes(`<enclosure url="https://suslik.example.com/secure/suslik-app/app/mac/Suslik-0.7_7.zip" length="${bodies[7].length}" type="application/octet-stream" sparkle:edSignature="${'B'.repeat(85)}7=="/>`), items[0]);
  const zips = fs.readdirSync(path.join(appDir, 'mac')).filter((n) => n.endsWith('.zip')).sort();
  assert.deepEqual(zips, [3, 4, 5, 6, 7].map((b) => `Suslik-0.${b}_${b}.zip`), 'at most five zips kept');
  assert.equal((await app.inject({ url: '/app/mac/Suslik-0.1_1.zip' })).statusCode, 404);

  // The same build again replaces it rather than listing it twice.
  const again = zip(3000);
  publish(appDir, { body: again, build: 7, version: '0.7' });
  const x2 = (await app.inject({ url: '/app/mac/appcast.xml' })).body;
  assert.equal([...x2.matchAll(/<sparkle:version>7</g)].length, 1);
  assert.ok(x2.includes(`length="${again.length}"`));
  await app.close();
});

test('a Mac build downloads whole or by range, and only zips by their published name', async () => {
  const { app, appDir } = await setup();
  const body = zip(5000);
  publish(appDir, { body, build: 12, version: '0.2' });
  const url = '/app/mac/Suslik-0.2_12.zip';
  const whole = await app.inject({ url });
  assert.equal(whole.statusCode, 200);
  assert.deepEqual(whole.rawPayload, body);
  assert.equal(whole.headers['content-type'], 'application/zip');
  assert.equal(whole.headers['accept-ranges'], 'bytes');
  const etag = `"${crypto.createHash('sha256').update(body).digest('hex')}"`;
  assert.equal(whole.headers.etag, etag);
  const part = await app.inject({ url, headers: { range: 'bytes=1000-1999', 'if-range': etag } });
  assert.equal(part.statusCode, 206);
  assert.equal(part.headers['content-range'], `bytes 1000-1999/${body.length}`);
  assert.deepEqual(part.rawPayload, body.subarray(1000, 2000));
  const stale = await app.inject({ url, headers: { range: 'bytes=1000-', 'if-range': '"0000"' } });
  assert.equal(stale.statusCode, 200);
  assert.equal((await app.inject({ url, headers: { range: `bytes=${body.length}-` } })).statusCode, 416);
  for (const bad of ['/app/mac/builds.json', '/app/mac/Suslik-0.2-12.zip', '/app/mac/..%2Fversion.json', '/app/mac/Other-1.zip']) {
    assert.equal((await app.inject({ url: bad })).statusCode, 404, bad);
  }
  await app.close();
});

test('every feed read and zip download is logged with its status and Sparkle\'s User-Agent, never the address', async () => {
  const lines = [];
  const { app, appDir } = await setup({}, (l) => lines.push(l));
  const ua = 'Suslik/20300105101500 Sparkle/2.10.1';
  assert.equal((await app.inject({ url: '/app/mac/appcast.xml', headers: { 'user-agent': ua } })).statusCode, 404);
  publish(appDir, { build: 20300112093000, version: '1.4.3' });
  assert.equal((await app.inject({ url: '/app/mac/appcast.xml?x=1', headers: { 'user-agent': ua } })).statusCode, 200);
  const zipName = 'Suslik-1.4.3_20300112093000.zip';
  assert.equal((await app.inject({ url: `/app/mac/${zipName}`, headers: { 'user-agent': ua, range: 'bytes=0-9' } })).statusCode, 206);
  await app.inject({ url: '/app/mac/Suslik-9_9.zip', headers: { 'user-agent': 'x\u0007y' } });
  const mac = lines.filter((l) => l.startsWith('mac update'));
  assert.deepEqual(mac, [
    `mac update GET /app/mac/appcast.xml status=404 ua="${ua}"`,
    `mac update GET /app/mac/appcast.xml status=200 ua="${ua}"`,
    `mac update GET /app/mac/${zipName} status=206 range ua="${ua}"`,
    'mac update GET /app/mac/Suslik-9_9.zip status=404 ua="x?y"',
  ]);
  assert.ok(!lines.some((l) => /127\.0\.0\.1|remote/.test(l)), 'no address in the log');
  await app.close();
});

test('a Mac build stored with its notes shows them in Settings ▸ Updates; notes that are not text are dropped', async () => {
  const { app, appDir } = await setup();
  publish(appDir, { version: '1.5.0', build: 11, notes: ['You can open a note in another app', 'Окна запоминают размер'] });
  publish(appDir, { version: '1.5.1', build: 12, notes: [{ broken: true }] });
  const kept = JSON.parse(fs.readFileSync(path.join(appDir, 'notes.json'), 'utf8')).mac;
  assert.deepEqual(kept.map((r) => [r.version, r.build, r.notes]), [
    ['1.5.1', 12, []], ['1.5.0', 11, ['You can open a note in another app', 'Окна запоминают размер']]]);
  await app.close();
});
