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
import { readFileSync } from 'node:fs';
import { ANDROID_PACKAGE, ANDROID_CERT_SHA256, APK_URL, MAC_URL, TESTFLIGHT_URL, IPHONE_INVITE_TEXT, LOOK, pairPage, peerPage, PEER_CODE_RE, isIos, assetLinks } from '../src/pair-page.js';
import { buildServer } from '../src/server.js';
import { loadConfig } from './test-config.js';
import { FakeOpenClaw } from './fake-openclaw.js';

const ORIGIN = 'https://203-0-113-7.sslip.io';
const CERT = 'AA:BB:CC:DD';
const unescapeHtml = (s) => s.replace(/&quot;/g, '"').replace(/&#39;/g, "'").replace(/&lt;/g, '<').replace(/&gt;/g, '>').replace(/&amp;/g, '&');
const hrefs = (html) => [...html.matchAll(/href="([^"]*)"/g)].map((m) => unescapeHtml(m[1]));

test('the page hands off to every app', () => {
  const { html } = pairPage({ origin: ORIGIN, code: 'k7m2-qx9p' });
  const enc = encodeURIComponent(ORIGIN);
  const intent = `intent://pair?server=${enc}&code=K7M2QX9P#Intent;scheme=suslik;package=me.jagajaga.suslik;S.browser_fallback_url=${encodeURIComponent(APK_URL)};end`;
  const links = hrefs(html);
  assert.ok(links.includes(intent));
  assert.ok(links.includes(`suslik://pair?server=${enc}&code=K7M2QX9P`));
  assert.ok(links.includes(APK_URL));
  assert.ok(links.includes(MAC_URL));
  // The iPhone app registers suslik:// as the Mac app does (suslik-mac iOS/Info.plist): the same button opens either.
  assert.match(html, /href="suslik:\/\/pair\?[^"]*">Open on iPhone or Mac<\/a>/);
  if (TESTFLIGHT_URL) assert.ok(links.includes(TESTFLIGHT_URL) && html.includes('>Get the iPhone app</a>'));
  else assert.ok(html.includes(`<p class="note">${IPHONE_INVITE_TEXT}</p>`));
  assert.ok(html.includes('Just installed the app? Come back here and tap Open in Suslik again.'));
  assert.equal(ANDROID_PACKAGE, 'me.jagajaga.suslik');
});

const IPHONE_UA = 'Mozilla/5.0 (iPhone; CPU iPhone OS 26_1 like Mac OS X) AppleWebKit/605.1.15 (KHTML, like Gecko) Version/26.1 Mobile/15E148 Safari/604.1';
const ANDROID_UA = 'Mozilla/5.0 (Linux; Android 16; Pixel 9) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/141.0.0.0 Mobile Safari/537.36';

// Safari cannot open Android's intent:// link: on an iPhone, Open in Suslik is the app link the iPhone app registers.
test('on an iPhone, Open in Suslik opens the iPhone app', () => {
  const { html } = pairPage({ origin: ORIGIN, code: 'K7M2QX9P', userAgent: IPHONE_UA });
  const enc = encodeURIComponent(ORIGIN);
  assert.match(html, new RegExp(`<a class="button" href="suslik://pair\\?server=${enc.replace(/[.%]/g, '\\$&')}&amp;code=K7M2QX9P">Open in Suslik</a>`));
  assert.ok(!html.includes('intent://'));
  assert.ok(!hrefs(html).includes(APK_URL) && !hrefs(html).includes(MAC_URL), 'no download this phone cannot use');
  if (TESTFLIGHT_URL) assert.deepEqual(hrefs(html).slice(1), [TESTFLIGHT_URL]);
  else assert.ok(html.includes(`<p class="note">${IPHONE_INVITE_TEXT}</p>`));
  assert.ok(html.includes('tap Open in Suslik again'));
  for (const ua of [IPHONE_UA, 'Mozilla/5.0 (iPad; CPU OS 18_0 like Mac OS X)', 'Mozilla/5.0 (iPod touch; CPU iPhone OS 15_0 like Mac OS X)']) assert.ok(isIos(ua), ua);
  for (const ua of [ANDROID_UA, 'Mozilla/5.0 (Macintosh; Intel Mac OS X 15_0) AppleWebKit/605.1.15 Safari/605.1.15', '', undefined]) assert.ok(!isIos(ua), String(ua));
  assert.equal(pairPage({ origin: ORIGIN, code: 'K7M2QX9P', userAgent: ANDROID_UA }).html, pairPage({ origin: ORIGIN, code: 'K7M2QX9P' }).html);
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
  for (const [code, userAgent] of [['K7M2QX9P', ''], ['bad', ''], ['K7M2QX9P', IPHONE_UA]]) {
    const { html } = pairPage({ origin: ORIGIN, code, userAgent });
    // the one image is the mascot, inline; the one url() is the look's grain, inline
    const inline = html.replace(/ src="data:image\/webp;base64,[A-Za-z0-9+/=]+"/g, '').replace(/url\(data:image\/png;base64,[A-Za-z0-9+/=]+\)/g, '');
    for (const bad of ['<script', 'src=', '<link', 'url(', '@import', 'http://']) assert.ok(!inline.includes(bad), bad);
    assert.equal((html.match(/<img /g) || []).length, 1);
    const allowed = [(h) => h.startsWith('intent://pair?'), (h) => h.startsWith('suslik://pair?'), (h) => h === APK_URL, (h) => h === MAC_URL,
      (h) => Boolean(TESTFLIGHT_URL) && h === TESTFLIGHT_URL];
    for (const h of hrefs(html)) assert.ok(allowed.some((f) => f(h)), h);
    assert.equal((html.match(/<style>/g) || []).length, 1);
  }
});

// It looks like the setup page that sent the user here (setup/test/look.test.mjs holds both pages to it): the same
// stylesheet, THE card, THE buttons, the mascot.
test('the page wears the look the setup page is built with', () => {
  assert.equal(LOOK, readFileSync(new URL('../assets/look.css', import.meta.url), 'utf8'));
  for (const code of ['K7M2QX9P', 'bad']) {
    const { html } = pairPage({ origin: ORIGIN, code });
    assert.ok(html.match(/<style>([\s\S]*?)<\/style>/)[1].startsWith(LOOK));
    assert.match(html, /<main class="card">/);
    assert.match(html, /<img class="mascot" src="data:image\/webp;base64,[^"]+" alt="" aria-hidden="true"/);
    assert.ok(!/\sstyle="/.test(html), 'no inline style attribute: the policy pins the one <style>');
  }
  const { html } = pairPage({ origin: ORIGIN, code: 'K7M2QX9P' });
  const classes = [...html.matchAll(/<a class="([^"]*)"/g)].map((m) => m[1]);
  const quiet = TESTFLIGHT_URL ? 4 : 3;
  assert.deepEqual(classes, ['button', ...Array(quiet).fill('button quiet')], 'one primary action, then quiet ones');
  const ios = [...pairPage({ origin: ORIGIN, code: 'K7M2QX9P', userAgent: IPHONE_UA }).html.matchAll(/<a class="([^"]*)"/g)].map((m) => m[1]);
  assert.deepEqual(ios, TESTFLIGHT_URL ? ['button', 'button quiet'] : ['button'], 'on an iPhone too');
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
  assert.equal(r.headers['content-security-policy'], `default-src 'none'; style-src 'sha256-${hash}'; img-src data:; base-uri 'none'; form-action 'none'; frame-ancestors 'none'`);
  assert.equal(r.headers['referrer-policy'], 'no-referrer');
  assert.equal(r.headers['cache-control'], 'no-store');
  assert.equal(r.headers['x-content-type-options'], 'nosniff');
  assert.equal(r.headers.vary, 'User-Agent');
  assert.ok(r.body.includes('intent://pair?'));
  const fromIphone = await app.inject({ url: `/pair?code=${code}`, headers: { 'user-agent': IPHONE_UA } });
  assert.ok(!fromIphone.body.includes('intent://') && fromIphone.body.includes('>Open in Suslik</a>'));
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

test('an experimental instance pairs the Suslik Exp apps: their package, their scheme, its own APK', () => {
  const { html } = pairPage({ origin: ORIGIN, code: 'K7M2QX9P', experimental: true });
  const server = encodeURIComponent(ORIGIN);
  assert.ok(html.includes(`package=${ANDROID_PACKAGE}.exp;`), 'the intent opens the Exp app');
  assert.ok(html.includes(`href="suslik-exp://pair?server=${server}&amp;code=K7M2QX9P"`), 'Mac and iPhone: the Exp scheme');
  assert.ok(html.includes(`href="${ORIGIN}/app/suslik.apk"`) && !html.includes(APK_URL), 'its own exp build, never the normal APK');
  assert.ok(!html.includes(`package=${ANDROID_PACKAGE};`) && !html.includes('"suslik://pair'));
  assert.equal(assetLinks('AA:BB', { experimental: true })[0].target.package_name, `${ANDROID_PACKAGE}.exp`);
  assert.equal(assetLinks('AA:BB')[0].target.package_name, ANDROID_PACKAGE);
});

// ---- /peer: a Suslik-to-Suslik invite (docs/CIRCLES.md §10.4)

const PEER_CODE = 'pGF2AWVncm91cFggAAECAwQFBgcICQoLDA0ODxAREhMUFRYXGBkaGxwdHh8';
const datas = (html) => [...html.matchAll(/data-peer="([^"]*)"/g)].map((m) => unescapeHtml(m[1]));

test('the peer page carries no invite: its buttons are templates the hashed script fills from the fragment', () => {
  const { html, scriptHash } = peerPage({});
  assert.deepEqual(datas(html), ['intent://peer?c={c}#Intent;scheme=suslik;package=me.jagajaga.suslik;end', 'suslik://peer#{c}']);
  const scripts = [...html.matchAll(/<script>([\s\S]*?)<\/script>/g)].map((m) => m[1]);
  assert.equal(scripts.length, 1);
  assert.equal(crypto.createHash('sha256').update(scripts[0]).digest('base64'), scriptHash);
  assert.ok(scripts[0].includes('location.hash'));
  assert.ok(!/https?:\/\//.test(scripts[0]) && !/fetch|XMLHttpRequest|sendBeacon|src=/.test(scripts[0]));
  assert.match(html, /<section id="ok" hidden>/);
  assert.match(html, /<section id="bad">/);
  assert.ok(PEER_CODE_RE.test(PEER_CODE) && !PEER_CODE_RE.test('short') && !PEER_CODE_RE.test(`${PEER_CODE}"><x`));
});

test('the peer page on an iPhone and on an experimental instance', () => {
  assert.deepEqual(datas(peerPage({ userAgent: IPHONE_UA }).html), ['suslik://peer#{c}']);
  assert.deepEqual(datas(peerPage({ experimental: true }).html),
    ['intent://peer?c={c}#Intent;scheme=suslik-exp;package=me.jagajaga.suslik.exp;end', 'suslik-exp://peer#{c}']);
});

test('GET /peer allows only its own script and style, and keeps no referrer', async () => {
  const { app } = setup({ SUSLIK_DESK_URL: 'http://127.0.0.1:9' });
  const r = await app.inject({ url: '/peer' });
  assert.equal(r.statusCode, 200);
  const { scriptHash, styleHash } = peerPage({});
  const csp = r.headers['content-security-policy'];
  assert.ok(csp.includes(`script-src 'sha256-${scriptHash}'`) && csp.includes(`style-src 'sha256-${styleHash}'`));
  assert.ok(csp.startsWith("default-src 'none'"));
  assert.equal(r.headers['referrer-policy'], 'no-referrer');
  assert.equal(r.headers['cache-control'], 'no-store');
});

test('GET /peer is not there while the front desk is off: the same answer as an unknown path', async () => {
  const { app } = setup();
  const r = await app.inject({ url: '/peer' });
  const unknown = await app.inject({ url: '/no-such-page' });
  assert.equal(r.statusCode, 404);
  assert.equal(r.body, unknown.body.replace('/no-such-page', '/peer'));
  assert.ok(!r.body.includes('suslik://peer'));
});
