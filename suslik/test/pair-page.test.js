// SPDX-License-Identifier: AGPL-3.0-only

// The /pair landing page and assetlinks.json (contract §5).
import { test } from 'node:test';
import assert from 'node:assert/strict';
import crypto from 'node:crypto';
import { Writable } from 'node:stream';
import { openDb, Store } from '../src/db.js';
import { Auth } from '../src/auth.js';
import { Bridge } from '../src/bridge.js';
import { Pairing } from '../src/pairing.js';
import { ANDROID_PACKAGE, ANDROID_CERT_SHA256, APK_URL, MAC_URL, pairPage, assetLinks } from '../src/pair-page.js';
import { buildServer } from '../src/server.js';
import { loadConfig } from './test-config.js';
import { FakeOpenClaw } from './fake-openclaw.js';

const ORIGIN = 'https://203-0-113-7.sslip.io';
const CERT = 'AA:BB:CC:DD';
const unescapeHtml = (s) => s.replace(/&quot;/g, '"').replace(/&#39;/g, "'").replace(/&lt;/g, '<').replace(/&gt;/g, '>').replace(/&amp;/g, '&');
const hrefs = (html) => [...html.matchAll(/href="([^"]*)"/g)].map((m) => unescapeHtml(m[1]));

test('the page hands off to both apps', () => {
  const { html } = pairPage({ origin: ORIGIN, code: 'k7m2-qx9p' });
  const enc = encodeURIComponent(ORIGIN);
  const intent = `intent://pair?server=${enc}&code=K7M2QX9P#Intent;scheme=suslik;package=me.jagajaga.suslik;S.browser_fallback_url=${encodeURIComponent(APK_URL)};end`;
  const links = hrefs(html);
  assert.ok(links.includes(intent));
  assert.ok(links.includes(`suslik://pair?server=${enc}&code=K7M2QX9P`));
  assert.ok(links.includes(APK_URL));
  assert.ok(links.includes(MAC_URL));
  assert.ok(html.includes('Just installed the app? Come back here and tap Open in Suslik again. This link works for 15&nbsp;minutes.'));
  assert.equal(ANDROID_PACKAGE, 'me.jagajaga.suslik');
});

// Neither app has a field to type a pairing code into, so the page must not offer the code as text: only the links carry it.
const visibleText = (html) => unescapeHtml(html.replace(/<style>[\s\S]*?<\/style>/g, '').replace(/<[^>]*>/g, ' '));

test('the page never shows the pairing code as text', () => {
  for (const code of ['K7M2QX9P', 'k7m2-qx9p', 'ABCDEFGH']) {
    const { html } = pairPage({ origin: ORIGIN, code });
    const shown = visibleText(html).toUpperCase().replace(/[\s-]/g, '');
    const c = code.toUpperCase().replace(/-/g, '');
    assert.ok(html.includes(`code=${c}`), 'the links still carry the code');
    assert.ok(!shown.includes(c), `the code ${c} is on the page as text`);
    assert.ok(!/type the code|enter the code/i.test(html), code);
  }
});

test('the page has no script and no third-party load', () => {
  for (const code of ['K7M2QX9P', 'bad']) {
    const { html } = pairPage({ origin: ORIGIN, code });
    for (const bad of ['<script', 'src=', '<link', 'url(', '@import', 'http://']) assert.ok(!html.includes(bad), bad);
    const allowed = [(h) => h.startsWith('intent://pair?'), (h) => h.startsWith('suslik://pair?'), (h) => h === APK_URL, (h) => h === MAC_URL];
    for (const h of hrefs(html)) assert.ok(allowed.some((f) => f(h)), h);
    assert.equal((html.match(/<style>/g) || []).length, 1);
  }
});

test('a bad code gets the incomplete-link page', () => {
  for (const code of ['K7M2QX0P', 'K7M2QX9', 'K7M2QX9PP', '', undefined, ['K7M2QX9P']]) {
    const { html } = pairPage({ origin: ORIGIN, code });
    assert.ok(!html.includes('intent://'), String(code));
    assert.ok(!html.includes('suslik://'));
    assert.ok(html.includes('incomplete'));
  }
});

test('the code is escaped', () => {
  const { html } = pairPage({ origin: ORIGIN, code: '<b>' });
  assert.ok(!html.includes('<b>'));
  const o = pairPage({ origin: 'https://x"><i>.example', code: 'K7M2QX9P' }).html;
  assert.ok(!o.includes('<i>'));
});

// The release certificate the APK is signed with: jagajaga/suslik-android `.github/release-cert.sha256`, in AA:BB form.
const RELEASE = [{
  relation: ['delegate_permission/common.handle_all_urls'],
  target: {
    namespace: 'android_app',
    package_name: 'me.jagajaga.suslik',
    sha256_cert_fingerprints: ['91:D0:30:23:2D:27:CF:CB:7F:C0:9A:59:CF:5A:2A:6E:9C:5C:5D:77:17:52:79:C7:1E:D5:F0:4E:C2:10:BD:E6'],
  },
}];

test('assetLinks names the app with the release certificate by default, another one on request', () => {
  assert.deepEqual(assetLinks(), RELEASE);
  assert.match(ANDROID_CERT_SHA256, /^([0-9A-F]{2}:){31}[0-9A-F]{2}$/);
  assert.deepEqual(assetLinks(''), []);
  assert.deepEqual(assetLinks(CERT), [{
    relation: ['delegate_permission/common.handle_all_urls'],
    target: { namespace: 'android_app', package_name: 'me.jagajaga.suslik', sha256_cert_fingerprints: [CERT] },
  }]);
});

function setup (env = {}, log = false) {
  const config = loadConfig({ SUSLIK_PACE_MS: '0', SUSLIK_SECRET_KEY: crypto.randomBytes(32).toString('hex'), SUSLIK_PUBLIC_ORIGIN: ORIGIN, ...env });
  const db = openDb(':memory:');
  const store = new Store(db);
  const auth = new Auth({ db, config });
  const pairing = new Pairing({ db, auth });
  const bridge = new Bridge({ store, oc: new FakeOpenClaw(), config });
  const app = buildServer({ config, auth, bridge, store, pairing, log });
  return { app, pairing, db };
}

test('GET /pair serves the page with the locked-down headers and leaves the code redeemable', async () => {
  const { app, pairing, db } = setup();
  const { code } = pairing.mint();
  const before = JSON.stringify(db.prepare('SELECT * FROM pair_codes').all());
  const r = await app.inject({ url: `/pair?code=${code}` });
  assert.equal(r.statusCode, 200);
  assert.match(r.headers['content-type'], /^text\/html/);
  const styles = [...r.body.matchAll(/<style>([\s\S]*?)<\/style>/g)];
  assert.equal(styles.length, 1);
  const hash = crypto.createHash('sha256').update(styles[0][1]).digest('base64');
  assert.equal(r.headers['content-security-policy'], `default-src 'none'; style-src 'sha256-${hash}'; base-uri 'none'; form-action 'none'; frame-ancestors 'none'`);
  assert.equal(r.headers['referrer-policy'], 'no-referrer');
  assert.equal(r.headers['cache-control'], 'no-store');
  assert.equal(r.headers['x-content-type-options'], 'nosniff');
  assert.ok(r.body.includes(`code=${code}`));
  assert.ok(!visibleText(r.body).includes(code));
  assert.ok(r.body.includes(encodeURIComponent(ORIGIN)));
  // a link preview did not spend it
  assert.equal(JSON.stringify(db.prepare('SELECT * FROM pair_codes').all()), before);
  const paired = await app.inject({ method: 'POST', url: '/api/v1/pair', payload: { code, device_name: 'Phone', platform: 'android', device_id: 'device-0000000000000001' } });
  assert.equal(paired.statusCode, 200);
  await app.close();
});

test('GET /pair without a code says the link is incomplete', async () => {
  const { app } = setup();
  const r = await app.inject({ url: '/pair' });
  assert.equal(r.statusCode, 200);
  assert.ok(r.body.includes('incomplete'));
  assert.ok(r.headers['content-security-policy']);
  await app.close();
});

test('assetlinks.json names the app with the release certificate; SUSLIK_ANDROID_CERT_SHA256 overrides it', async () => {
  const off = setup({ SUSLIK_APP_CERT_SHA256: '' });
  const a = await off.app.inject({ url: '/.well-known/assetlinks.json' });
  assert.equal(a.statusCode, 200);
  assert.match(a.headers['content-type'], /^application\/json/);
  assert.deepEqual(a.json(), RELEASE);
  await off.app.close();
  const on = setup({ SUSLIK_ANDROID_CERT_SHA256: CERT, SUSLIK_APP_CERT_SHA256: '' });
  assert.deepEqual((await on.app.inject({ url: '/.well-known/assetlinks.json' })).json(), assetLinks(CERT));
  await on.app.close();
});

test('the request log never holds the query of /pair', async () => {
  const lines = [];
  const stream = new Writable({ write (chunk, _e, cb) { lines.push(chunk.toString()); cb(); } });
  const { app, pairing } = setup({}, { stream });
  const { code } = pairing.mint();
  await app.inject({ url: `/pair?code=${code}` });
  await app.inject({ url: `/pair/x?code=${code}&x=1` });
  await app.close();
  const log = lines.join('');
  assert.ok(log.includes('/pair?') === false && log.includes('"url":"/pair"'), 'the request is still logged');
  assert.ok(!log.includes(code), log);
  assert.ok(!log.includes('code='), log);
});

// WCAG non-text contrast: a border that is the only outline of a control needs 3:1 against what is behind it.
const lum = (hex) => {
  const c = [1, 3, 5].map((i) => parseInt(hex.slice(i, i + 2), 16) / 255).map((x) => (x <= 0.03928 ? x / 12.92 : ((x + 0.055) / 1.055) ** 2.4));
  return 0.2126 * c[0] + 0.7152 * c[1] + 0.0722 * c[2];
};
const contrast = (a, b) => { const [x, y] = [lum(a), lum(b)].sort((p, q) => q - p); return (x + 0.05) / (y + 0.05); };

test('the outlined buttons keep a visible border in light and dark', () => {
  const style = pairPage({ origin: ORIGIN, code: 'K7M2QX9P' }).html.match(/<style>([\s\S]*?)<\/style>/)[1];
  const vars = (block) => Object.fromEntries([...block.matchAll(/--([a-z]+):(#[0-9a-f]{6})/g)].map((m) => [m[1], m[2]]));
  const light = vars(style.match(/:root\{[^}]*\}/)[0]);
  const dark = { ...light, ...vars(style.match(/prefers-color-scheme:dark\)\{:root\{[^}]*\}/)[0]) };
  for (const [scheme, v] of [['light', light], ['dark', dark]]) {
    assert.ok(contrast(v.edge, v.card) >= 3, `${scheme}: --edge ${v.edge} on --card ${v.card}`);
  }
  assert.match(style.match(/a\.alt\{[^}]*\}/)[0], /border:1px solid var\(--edge\)/);
});
