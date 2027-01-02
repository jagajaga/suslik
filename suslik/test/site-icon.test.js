// SPDX-License-Identifier: AGPL-3.0-only
// The icon of a site an answer links to (src/site-icon.js): its guards (site-icon-guards.js), which icon is taken, the
// .ico reader and the route.
import { test } from 'node:test';
import assert from 'node:assert/strict';
import fs from 'node:fs';
import sharp from 'sharp';
import * as mod from '../src/site-icon.js';
import { openDb, Store } from '../src/db.js';
import { Auth, totpAt } from '../src/auth.js';
import { Bridge } from '../src/bridge.js';
import { buildServer } from '../src/server.js';
import { loadConfig } from './test-config.js';
import { FakeOpenClaw } from './fake-openclaw.js';
import { guards, image, internet, page, picture } from './site-icon-guards.js';

for (const [name, guard] of Object.entries(guards)) test(name, () => guard(mod));

test('the smallest icon that is big enough comes first, then the biggest; SVG never', () => {
  const html = `<html><head><LINK REL="shortcut icon" href="/old.ico"><link href='/16.png' rel=icon sizes=16x16>
    <link rel="icon" type="image/png" sizes="192x192" href="/192.png"><link rel="icon" sizes="96x96" href="//cdn.example/96.png?a=1&amp;b=2">
    <link rel="apple-touch-icon" href="touch.png"><link rel="icon" type="image/svg+xml" href="/v"><link rel="icon" href="/v.svg">
    <link rel="stylesheet" href="/s.css"><link rel="icon" data-href="/no.png"><link rel="icon" sizes="96x96" href="https://cdn.example/96.png?a=1&b=2">`;
  assert.deepEqual(mod.iconLinks(html, 'https://a.example/en/').map((u) => u.href),
    ['https://cdn.example/96.png?a=1&b=2', 'https://a.example/en/touch.png', 'https://a.example/192.png', 'https://a.example/old.ico', 'https://a.example/16.png']);
  const at = performance.now();
  for (const bad of ['<link ', '<link rel=icon ', '<link a=', '<link rel="icon" href="', `<link ${'a'.repeat(900)}>`]) mod.iconLinks(bad.repeat(Math.ceil(524_288 / bad.length)), 'https://a.example/');
  assert.ok(performance.now() - at < 1000, `${Math.round(performance.now() - at)} ms for pages made to be slow`);
});

/** An .ico of one bitmap: `colour(x, y)` → [r, g, b, a]. */
function ico (size, bits, colour) {
  const row = Math.ceil(size * bits / 32) * 4;
  const maskRow = Math.ceil(size / 32) * 4;
  const palette = bits <= 8 ? 2 ** bits : 0;
  const b = Buffer.alloc(22 + 40 + palette * 4 + (row + maskRow) * size);
  b.writeUInt16LE(1, 2); b.writeUInt16LE(1, 4); b[6] = size; b[7] = size; b.writeUInt16LE(bits, 12); b.writeUInt32LE(b.length - 22, 14); b.writeUInt32LE(22, 18);
  b.writeUInt32LE(40, 22); b.writeInt32LE(size, 26); b.writeInt32LE(size * 2, 30); b.writeUInt16LE(1, 34); b.writeUInt16LE(bits, 36);
  if (palette) b.writeUInt32LE(0x1a7f37, 62 + 4); // colour 1, the rest black
  const pixels = 62 + palette * 4;
  for (let y = 0; y < size; y++) {
    for (let x = 0; x < size; x++) {
      const [r, g, bl, a] = colour(x, y);
      const line = pixels + row * (size - 1 - y);
      if (bits === 32) b.set([bl, g, r, a], line + x * 4);
      else if (bits === 24) b.set([bl, g, r], line + x * 3);
      else if (g) b[line + Math.floor(x * bits / 8)] |= 1 << (8 - bits - (x * bits) % 8);
      if (!a) b[pixels + row * size + maskRow * (size - 1 - y) + (x >> 3)] |= 0x80 >> (x % 8);
    }
  }
  return b;
}

test('the bitmaps and the PNG inside an .ico are read, a broken one is not', async () => {
  const corner = (x, y) => (x < 8 && y < 8 ? [0, 0, 0, 0] : [0x1a, 0x7f, 0x37, 255]); // the top left is clear
  for (const bits of [1, 4, 8, 24, 32]) {
    const out = await mod.smallPng(ico(16, bits, corner));
    const { data, info } = await sharp(out).ensureAlpha().raw().toBuffer({ resolveWithObject: true });
    const at = (x, y) => [...data.subarray((y * info.width + x) * 4, (y * info.width + x) * 4 + 4)];
    assert.deepEqual([info.width, info.height], [16, 16]);
    assert.equal(at(2, 2)[3], 0, `${bits} bits: clear where the mask says so`);
    assert.deepEqual(at(2, 12), [0x1a, 0x7f, 0x37, 255], `${bits} bits: the colour, the right way up`);
  }
  const png = await picture(48);
  const head = Buffer.alloc(22);
  head.writeUInt16LE(1, 2); head.writeUInt16LE(1, 4); head[6] = 48; head[7] = 48; head.writeUInt32LE(png.length, 14); head.writeUInt32LE(22, 18);
  assert.equal((await sharp(await mod.smallPng(Buffer.concat([head, png]))).metadata()).width, 48);
  const good = ico(16, 32, corner);
  for (const cut of [20, 30, 62, 100, good.length - 70]) assert.equal(await mod.smallPng(good.subarray(0, cut)), null, `cut at ${cut}`);
  const huge = Buffer.from(good);
  huge.writeInt32LE(100_000, 26);
  assert.equal(await mod.smallPng(huge), null);
});

test('a tracking pixel is no icon; each format a site uses is', async () => {
  assert.equal(await mod.smallPng(await picture(1)), null);
  for (const format of ['png', 'jpeg', 'gif', 'webp']) assert.equal((await sharp(await mod.smallPng(await picture(128, format))).metadata()).width, 64, format);
});

test('the file work never holds up the gateway', () => {
  assert.doesNotMatch(fs.readFileSync(new URL('../src/site-icon.js', import.meta.url), 'utf8'), /Sync\b/);
});

test('GET /api/v1/site-icon: a PNG or 404, for a signed-in app only', async () => {
  const SECRET = Buffer.from('12345678901234567890');
  const png = await picture();
  const config = loadConfig({ SUSLIK_SECRET_KEY: '00'.repeat(32) });
  const db = openDb(':memory:');
  const store = new Store(db);
  const auth = new Auth({ db, config });
  auth.setPassword('owner password 123');
  auth.setTotpSecret(SECRET);
  const bridge = new Bridge({ store, oc: new FakeOpenClaw(), config });
  const net = await internet(mod, { 'a.example': (req, res) => (req.url === '/' ? page(res, '<link rel="icon" href="/i.png">') : image(res, png)) });
  const app = buildServer({ config, auth, bridge, store, siteIcons: net.icons, heartbeatMs: 0 });
  const without = buildServer({ config, auth, bridge, store, heartbeatMs: 0 });
  try {
    assert.equal((await app.inject({ url: '/api/v1/site-icon?host=a.example' })).statusCode, 401);
    assert.deepEqual(net.asked, [], 'nobody is asked for a stranger');
    const login = await app.inject({ method: 'POST', url: '/api/v1/auth/login', payload: { password: 'owner password 123', totp: totpAt(SECRET, Math.floor(Date.now() / 30_000)), deviceName: 'x' } });
    const headers = { authorization: `Bearer ${login.json().token}` };
    const r = await app.inject({ url: '/api/v1/site-icon?host=a.example', headers });
    assert.equal(r.statusCode, 200);
    assert.equal(r.headers['content-type'], 'image/png');
    assert.equal(r.headers['x-content-type-options'], 'nosniff');
    assert.match(r.headers['cache-control'], /^private, max-age=\d+$/);
    assert.equal((await sharp(r.rawPayload).metadata()).format, 'png');
    for (const q of ['?host=b.example', '?host=127.0.0.1', '?host=', '', '?host=a.example&host=b.example']) assert.equal((await app.inject({ url: `/api/v1/site-icon${q}`, headers })).statusCode, 404, q);
    assert.equal((await without.inject({ url: '/api/v1/site-icon?host=a.example', headers })).statusCode, 404);
  } finally {
    await app.close();
    await without.close();
    await net.close();
  }
});
