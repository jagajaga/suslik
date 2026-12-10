// SPDX-License-Identifier: AGPL-3.0-only
import test from 'node:test';
import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import { pairLink, landingLink, doneModel, doneCountdown, DONE_GRAPH_OFF_TEXT, DONE_GRAPH_SMALL_TEXT } from '../src/done.js';

const result = (over = {}) => ({
  server_url: 'https://203-0-113-7.sslip.io',
  pair_code: 'ABCD2345',
  pair_expires: 1795000900,
  owner: { username: 'owner', password: 'pw-example', totp_uri: 'otpauth://totp/Suslik:owner?secret=JBSWY3DPEHPK3PXP&issuer=Suslik' },
  graph: 'on',
  ...over,
});

test('pair link and landing link are exactly contract §5', () => {
  assert.equal(pairLink('https://203-0-113-7.sslip.io', 'ABCD2345'), 'suslik://pair?server=https%3A%2F%2F203-0-113-7.sslip.io&code=ABCD2345');
  assert.equal(landingLink('https://203-0-113-7.sslip.io', 'ABCD2345'), 'https://203-0-113-7.sslip.io/pair?code=ABCD2345');
});

test('model counts down to pair_expires as mm:ss', () => {
  const m = doneModel(result(), (1795000900 - 754) * 1000);
  assert.equal(m.countdown, '12:34');
  assert.equal(m.expired, false);
  assert.equal(m.landingLink, 'https://203-0-113-7.sslip.io/pair?code=ABCD2345');
  assert.equal(m.owner.totpSecret, 'JBSWY3DPEHPK3PXP');
  assert.equal(doneCountdown(5), '00:05');
});

test('expired pair code replaces the QR with sign-in advice', () => {
  const m = doneModel(result(), 1795000900 * 1000);
  assert.equal(m.expired, true);
  assert.equal(m.countdown, '00:00');
  assert.equal(doneModel(result(), (1795000900 + 60) * 1000).secondsLeft, 0);
});

test('graph off is stated', () => {
  assert.equal(doneModel(result({ graph: 'off-no-openai-key' }), 0).graphOff, true);
  assert.equal(doneModel(result(), 0).graphOff, false);
  assert.equal(DONE_GRAPH_OFF_TEXT, 'Memory graph stays off without an Anthropic or OpenAI API key or a Claude subscription.');
  assert.equal(doneModel(result({ graph: 'off-no-openai-key' }), 0).graphOffText, DONE_GRAPH_OFF_TEXT);
});

test('graph off on a small machine says why, and any state but on is off', () => {
  const m = doneModel(result({ graph: 'off-small-machine' }), 0);
  assert.equal(m.graphOff, true);
  assert.equal(m.graphOffText, DONE_GRAPH_SMALL_TEXT);
  assert.equal(DONE_GRAPH_SMALL_TEXT, 'Memory graph stays off: it needs a server with 4 GB of memory or more.');
  assert.equal(doneModel(result({ graph: 'off-something-new' }), 0).graphOff, true);
});

test('cloud token console link only for cloud providers', () => {
  assert.match(doneModel(result(), 0, 'hetzner').tokenConsole, /^https:\/\/console\.hetzner\.cloud/);
  assert.equal(doneModel(result(), 0).tokenConsole, null);
});

import { renderDone, doneForgetSaved, DONE_IPHONE_URL, DONE_IPHONE_INVITE_TEXT, DONE_IPHONE_STEPS, DONE_SCAN_TEXT, DONE_MAC_URL, DONE_ANDROID_URL, DONE_TESTFLIGHT_APP_URL, DONE_TOTP_IPHONE_URL, DONE_TOTP_ANDROID_URL, DONE_TOTP_TEXT, DONE_TOKEN_CONSOLES, DONE_TOKEN_STEPS, DONE_TOKEN_TEXT } from '../src/done.js';
import { MAC_DOWNLOAD_URL } from '../src/mac.js';
import { safeLink } from '../src/links.js';
import { readFileSync as readPairPage } from 'node:fs';

// The pair page's iPhone values, read from its source: importing it would need the gateway's packages, which this
// job does not install.
const pairSource = readPairPage(new URL('../../suslik/src/pair-page.js', import.meta.url), 'utf8');
const pairConst = (name) => pairSource.match(new RegExp(`export const ${name} = '([^']*)';`))?.[1];

function fakeEl(tag) {
  const el = {
    tag, attrs: {}, children: [], textContent: '',
    setAttribute(k, v) { this.attrs[k] = v; },
    appendChild(c) { this.children.push(c); return c; },
    replaceChildren() { this.children = []; },
    querySelector() { return null; },
    onClick: null,
  };
  return el;
}

function harness() {
  globalThis.document = {
    createElement: fakeEl,
    createElementNS: (_ns, tag) => fakeEl(tag),
    createTextNode: (t) => ({ text: t }),
  };
  const listeners = new Set();
  const intervals = new Set();
  let nextId = 1;
  let cleared = 0;
  const deps = {
    window: {
      addEventListener: (_t, f) => listeners.add(f),
      removeEventListener: (_t, f) => listeners.delete(f),
    },
    setInterval: () => { const id = nextId++; intervals.add(id); return id; },
    clearInterval: (id) => intervals.delete(id),
    now: () => 0,
    anchor: (text) => Object.assign(fakeEl('a'), { textContent: text }),
    card: (_t, body) => Object.assign(fakeEl('section'), { children: [body] }),
    button: (label, onClick) => Object.assign(fakeEl('button'), { textContent: label, onClick }),
    clearResume: () => { cleared++; },
  };
  return { deps, listeners, intervals, cleared: () => cleared };
}

function findButton(node) {
  if (node.tag === 'button') return node;
  for (const c of node.children || []) { const f = findButton(c); if (f) return f; }
  return null;
}

test('render twice then save leaves no listener and no interval', () => {
  doneForgetSaved();
  const h = harness();
  const model = doneModel(result(), 1795000000 * 1000);
  const first = renderDone(model, h.deps);
  const second = renderDone(model, h.deps);
  assert.equal(h.listeners.size, 2);
  assert.equal(h.intervals.size, 2);
  first.dispose();
  assert.equal(h.listeners.size, 1);
  findButton(second.element).onClick();
  assert.equal(h.listeners.size, 0);
  assert.equal(h.intervals.size, 0);
  assert.equal(h.cleared(), 1);
  // a re-render after saving does not warn again
  const third = renderDone(model, h.deps);
  assert.equal(h.listeners.size, 0);
  third.dispose();
  assert.equal(h.intervals.size, 0);
  doneForgetSaved();
});

test('an overlong totp uri skips its qr but keeps the text', () => {
  doneForgetSaved();
  const h = harness();
  const long = 'otpauth://totp/Suslik:owner?secret=JBSWY3DPEHPK3PXP&issuer=' + 'x'.repeat(300);
  const { element, dispose } = renderDone(doneModel(result({ owner: { username: 'o', password: 'p', totp_uri: long } }), 0), h.deps);
  const flat = JSON.stringify(element);
  assert.ok(!flat.includes('done-totp-qr'));
  assert.ok(flat.includes('JBSWY3DPEHPK3PXP'));
  dispose();
});

// Every app is offered: the iPhone's TestFlight link once there is a public one, the invite line until then. The pair
// page says the same (suslik/src/pair-page.js), and the suslik:// link opens the iPhone app as it does the Mac's.
test('the done screen offers the iPhone app, as the pair page does', () => {
  doneForgetSaved();
  const h = harness();
  const { element, dispose } = renderDone(doneModel(result(), 0), h.deps);
  const flat = JSON.stringify(element);
  for (const app of ['Suslik for Android', 'Suslik for Mac']) assert.ok(flat.includes(app), app);
  if (DONE_IPHONE_URL) assert.ok(flat.includes('Suslik for iPhone'));
  else assert.ok(flat.includes(DONE_IPHONE_INVITE_TEXT) && flat.includes('done-iphone'));
  assert.ok(flat.includes('Suslik already installed on this Mac or iPhone? ') && flat.includes('"Open in Suslik"'));
  assert.equal(DONE_IPHONE_URL, pairConst('TESTFLIGHT_URL'));
  // "ask for an invite" named nobody to ask: the beta is public, the landing page links it
  assert.ok(DONE_IPHONE_URL.startsWith('https://testflight.apple.com/join/'));
  assert.ok(readFileSync(new URL('../../site/build.mjs', import.meta.url), 'utf8').includes(`href="${DONE_IPHONE_URL}"`));
  assert.equal(DONE_IPHONE_INVITE_TEXT, pairConst('IPHONE_INVITE_TEXT'));
  dispose();
  doneForgetSaved();
});

// The order a first-time user does it in: the app first (a QR scanned before the app exists opens nothing),
// then the code that connects it, then the sign-in to keep.
function sectionsOf(element) {
  const out = [];
  const walk = (n) => {
    if (n && n.attrs && n.attrs.class === 'done-section' && n.children[0] && n.children[0].tag === 'h3') out.push(n.children[0].textContent);
    for (const c of (n && n.children) || []) walk(c);
  };
  walk(element);
  return out;
}

test('the done screen goes: get the app, connect your phone, save your sign-in', () => {
  doneForgetSaved();
  const h = harness();
  const { element, dispose } = renderDone(doneModel(result(), 0, 'hetzner'), h.deps);
  assert.deepEqual(sectionsOf(element), ['1. Get the app', '2. Connect your phone', '3. Save your sign-in']);
  const flat = JSON.stringify(element);
  assert.ok(flat.indexOf('Suslik for iPhone') < flat.indexOf('done-qr'));
  assert.ok(flat.includes(DONE_IPHONE_STEPS) && flat.includes('TestFlight in the App Store'));
  assert.ok(flat.includes(DONE_SCAN_TEXT));
  dispose();
  doneForgetSaved();
});

test('the Mac app is the disk image the landing page links, and every app link is one a link may go to', () => {
  const site = readFileSync(new URL('../../site/build.mjs', import.meta.url), 'utf8');
  assert.ok(site.includes(`href="${DONE_MAC_URL}"`), 'site/build.mjs links ' + DONE_MAC_URL);
  assert.ok(site.includes(`href="${DONE_ANDROID_URL}"`));
  assert.equal(MAC_DOWNLOAD_URL, DONE_MAC_URL);
  assert.equal(pairConst('MAC_URL'), DONE_MAC_URL, 'the pairing page offers the same Mac file');
  for (const url of [DONE_MAC_URL, DONE_ANDROID_URL, DONE_IPHONE_URL, DONE_TESTFLIGHT_APP_URL, DONE_TOTP_IPHONE_URL, DONE_TOTP_ANDROID_URL, ...Object.values(DONE_TOKEN_CONSOLES)]) {
    assert.equal(safeLink(url), url, url);
  }
});

test('the authenticator code is explained in one sentence, with apps to get', () => {
  doneForgetSaved();
  const h = harness();
  const { element, dispose } = renderDone(doneModel(result(), 0), h.deps);
  const flat = JSON.stringify(element);
  assert.equal(DONE_TOTP_TEXT.split('. ').length, 1);
  assert.ok(flat.includes(DONE_TOTP_TEXT) && flat.includes('done-totp-apps'));
  for (const label of ['Google Authenticator for iPhone', 'for Android']) assert.ok(flat.includes(JSON.stringify(label)), label);
  dispose();
  doneForgetSaved();
});

test('deleting the cloud token is spelled out click by click, for each provider', () => {
  for (const provider of ['hetzner', 'digitalocean']) {
    doneForgetSaved();
    const h = harness();
    const m = doneModel(result(), 0, provider);
    assert.equal(m.tokenSteps, DONE_TOKEN_STEPS[provider]);
    assert.ok(m.tokenSteps.length >= 3 && m.tokenSteps.some((s) => /Delete/.test(s)));
    const { element, dispose } = renderDone(m, h.deps);
    const flat = JSON.stringify(element);
    assert.ok(flat.includes('done-revoke') && flat.includes(DONE_TOKEN_TEXT));
    for (const step of m.tokenSteps) assert.ok(flat.includes(JSON.stringify(step)), step);
    dispose();
  }
  doneForgetSaved();
  assert.equal(doneModel(result(), 0).tokenSteps, null);
  assert.match(DONE_TOKEN_STEPS.hetzner.join(' '), /Security ▸ API tokens/);
  assert.match(DONE_TOKEN_STEPS.digitalocean.join(' '), /API ▸ Tokens/);
});

// ---- the rough edges of the 2026-12-10 end-to-end runs --------------------------------------------------------------
import { doneKeyUnchecked, DONE_TOKEN_CONSOLE_TEXT } from '../src/done.js';
import { featuresOff } from '../src/keys.js';

test('the console button names the console its steps name', () => {
  assert.equal(doneModel(result(), 0, 'hetzner').tokenConsoleText, 'Open the Hetzner Console');
  assert.equal(doneModel(result(), 0, 'digitalocean').tokenConsoleText, 'Open DigitalOcean');
  assert.ok(DONE_TOKEN_STEPS.hetzner[0].startsWith(DONE_TOKEN_CONSOLE_TEXT.hetzner));
});

test('a key the server could not check is said to be unchecked, with what to do', () => {
  assert.equal(doneModel(result(), 0).keyUnchecked, null);
  const m = doneModel(result({ key_unchecked: 'OpenAI' }), 0);
  assert.equal(m.keyUnchecked, doneKeyUnchecked('OpenAI'));
  assert.match(m.keyUnchecked, /^Your OpenAI API key is not checked yet: this server could not reach OpenAI during setup\..*Settings ▸ Secrets\.$/);
  // the terminal says the same words
  const py = readFileSync(new URL('../../scripts/setup_terminal.py', import.meta.url), 'utf8');
  const words = py.match(/UNCHECKED_TEXT = \(([\s\S]*?)\)\n/)[1].match(/"([^"]*)"/g).map((s) => s.slice(1, -1)).join('');
  assert.equal(words.replaceAll('{who}', 'OpenAI'), doneKeyUnchecked('OpenAI'));
});

test('chat imports are never listed as off: their keys only add to the imports', () => {
  const off = featuresOff(['ELEVENLABS_API_KEY', 'WHATSAPP_DECRYPTION_KEY', 'TG_API_ID', 'TG_API_HASH', 'DEEPSEEK_API_KEY']);
  assert.deepEqual(off.map((g) => g.title), ['Voice']);
});
