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

import { renderDone, doneForgetSaved, DONE_IPHONE_URL, DONE_IPHONE_INVITE_TEXT, DONE_SCAN_TEXT, DONE_WAITS_TEXT, DONE_SIGNIN_TITLE, DONE_MAC_URL, DONE_ANDROID_URL, DONE_TESTFLIGHT_APP_URL, DONE_TOTP_IPHONE_URL, DONE_TOTP_ANDROID_URL, DONE_TOTP_TEXT, DONE_TOKEN_CONSOLES, DONE_TOKEN_STEPS, DONE_TOKEN_TEXT } from '../src/done.js';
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
    replaceChildren(...nodes) { this.children = nodes; },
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
  const timers = new Map();
  let nextId = 1;
  let cleared = 0;
  const deps = {
    window: {
      setTimeout: (callback, delay) => { const id = nextId++; timers.set(id, { callback, delay }); return id; },
      clearTimeout: (id) => timers.delete(id),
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
    disclosure: (title, note, body, opts) => ({ element: Object.assign(fakeEl('details'), { attrs: { 'data-testid': opts?.testid, open: Boolean(opts?.expanded) }, title, children: body }) }),
  };
  return { deps, listeners, intervals, timers, cleared: () => cleared };
}

function findButton(node) {
  if (node.tag === 'button') return node;
  for (const c of node.children || []) { const f = findButton(c); if (f) return f; }
  return null;
}

test('nothing counts down, and leaving warns only while a backup key shown here is not ticked as saved', () => {
  doneForgetSaved();
  const h = harness();
  // no backup key: nothing to lose by leaving (the QR's code waits a day for its first device)
  const plain = renderDone(doneModel(result(), 1795000000 * 1000), h.deps);
  assert.equal(h.listeners.size, 0);
  assert.equal(h.intervals.size, 0);
  assert.ok(!JSON.stringify(plain.element).includes('Code valid for'));
  plain.dispose();
  // a backup key: the warning stays until "I saved it"
  const model = doneModel(result({ backup_key: 'abcd efgh ijkl' }), 1795000000 * 1000);
  const first = renderDone(model, h.deps);
  assert.equal(h.listeners.size, 1);
  const saved = findSaved(first.element);
  assert.equal(saved.attrs['aria-checked'], 'false');
  saved.onClick();
  assert.equal(saved.attrs['aria-checked'], 'true');
  assert.equal(saved.textContent, 'Saved');
  assert.equal(h.listeners.size, 0);
  // a re-render after saving does not warn again, and nothing clears the resume record: a reload comes back here
  const again = renderDone(model, h.deps);
  assert.equal(h.listeners.size, 0);
  again.dispose();
  assert.equal(h.cleared(), 0);
  doneForgetSaved();
});

function findSaved(node) {
  if (node && node.attrs && node.attrs['data-testid'] === 'done-saved') return node;
  for (const c of (node && node.children) || []) { const f = findSaved(c); if (f) return f; }
  return null;
}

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
  assert.ok(flat.includes('Suslik already on this Mac or iPhone? ') && flat.includes('"Open in Suslik"'));
  assert.equal(DONE_IPHONE_URL, pairConst('TESTFLIGHT_URL'));
  // "ask for an invite" named nobody to ask: the beta is public, the landing page links it
  assert.ok(DONE_IPHONE_URL.startsWith('https://testflight.apple.com/join/'));
  assert.ok(readFileSync(new URL('../../site/build.mjs', import.meta.url), 'utf8').includes(`href="${DONE_IPHONE_URL}"`));
  assert.equal(DONE_IPHONE_INVITE_TEXT, pairConst('IPHONE_INVITE_TEXT'));
  dispose();
  doneForgetSaved();
});

function sectionsOf(element) {
  const out = [];
  const walk = (n) => {
    if (n && n.attrs && n.attrs.class === 'done-section' && n.children[0] && n.children[0].tag === 'h3') out.push(n.children[0].textContent);
    for (const c of (n && n.children) || []) walk(c);
  };
  walk(element);
  return out;
}

test('save the backup key before pairing and keep manual sign-in with the device instructions', () => {
  doneForgetSaved();
  const h = harness();
  const { element, dispose } = renderDone(doneModel(result({ backup_key: 'abcd efgh' }), 0, 'hetzner'), h.deps);
  assert.deepEqual(sectionsOf(element), ['Save your backup key', 'Connect your device', 'Delete the Hetzner token']);
  const flat = JSON.stringify(element);
  assert.ok(flat.indexOf('done-qr') < flat.indexOf('Suslik for iPhone'), 'the QR comes first, the apps under it');
  assert.ok(flat.includes(DONE_SCAN_TEXT) && flat.includes(DONE_WAITS_TEXT));
  // the password and the authenticator: under one closed section beside pairing
  const details = (function find(n) { if (n && n.tag === 'details') return n; for (const c of (n && n.children) || []) { const f = find(c); if (f) return f; } return null; })(element);
  assert.equal(details.title, DONE_SIGNIN_TITLE);
  assert.equal(details.attrs.open, false);
  assert.ok(JSON.stringify(details).includes('done-owner-password') && JSON.stringify(details).includes('done-totp-text'));
  assert.ok(flat.indexOf('done-owner-password') < flat.indexOf('done-apps'));
  assert.ok(flat.indexOf('done-apps') < flat.indexOf('done-revoke'));
  dispose();
  // no backups: no key section
  const none = renderDone(doneModel(result(), 0, 'digitalocean'), h.deps);
  assert.deepEqual(sectionsOf(none.element), ['Connect your device', 'Your DigitalOcean token expires by itself']);
  none.dispose();
  doneForgetSaved();
});

test('an expired code opens the sign-in section in its place', () => {
  doneForgetSaved();
  const h = harness();
  const { element, dispose } = renderDone(doneModel(result({ pair_expires: 1 }), 5000), h.deps);
  const flat = JSON.stringify(element);
  assert.ok(flat.includes('done-expired') && !flat.includes('done-qr'));
  assert.ok(!flat.includes('done-pair-link'));
  assert.ok(flat.includes('"open":true'));
  assert.equal(h.timers.size, 0);
  dispose();
});

test('an open setup page retires both pairing actions at expiry without exposing a password', () => {
  const h = harness();
  h.deps.now = () => 4550;
  const view = renderDone(doneModel(result({ pair_expires: 5 }), h.deps.now()), h.deps);
  const initial = JSON.stringify(view.element);
  assert.ok(initial.includes('done-qr') && initial.includes('done-pair-link'));
  assert.equal(h.timers.size, 1);
  const [timer] = h.timers.values();
  assert.equal(timer.delay, 450);
  timer.callback();
  const expired = JSON.stringify(view.element);
  assert.ok(expired.includes('done-expired') && expired.includes('done-signin-section'));
  assert.ok(!expired.includes('done-qr') && !expired.includes('done-pair-link'));
  assert.ok(!expired.includes('"open":true'));
  assert.ok(expired.includes('done-apps'));
  view.dispose();
  assert.equal(h.timers.size, 0);
});

test('optional setup tips are grouped separately from API key warnings', () => {
  const h = harness();
  const view = renderDone(doneModel(result({ features_off: ['ELEVENLABS_API_KEY'], key_unchecked: 'OpenAI' }), 0), h.deps);
  const flat = JSON.stringify(view.element);
  assert.ok(flat.includes('done-key-unchecked') && flat.includes('done-later'));
  assert.ok(flat.indexOf('done-key-unchecked') < flat.indexOf('done-later'));
  assert.ok(flat.indexOf('done-later') < flat.indexOf('done-add-later'));
  assert.ok(flat.indexOf('done-later') < flat.indexOf('done-history'));
  view.dispose();
  assert.equal(h.timers.size, 0);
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

test('the cloud token: Hetzner, one short step and why it cannot be done for you; DigitalOcean, it expires by itself', () => {
  for (const provider of ['hetzner', 'digitalocean']) {
    doneForgetSaved();
    const h = harness();
    const m = doneModel(result(), 0, provider);
    assert.equal(m.tokenSteps, DONE_TOKEN_STEPS[provider]);
    assert.ok(m.tokenSteps.length >= 3 && m.tokenSteps.some((s) => /Delete/.test(s)));
    const { element, dispose } = renderDone(m, h.deps);
    const flat = JSON.stringify(element);
    assert.ok(flat.includes('done-revoke') && flat.includes(JSON.stringify(DONE_TOKEN_TEXT[provider])));
    for (const step of m.tokenSteps) assert.ok(flat.includes(JSON.stringify(step)), step);
    dispose();
  }
  doneForgetSaved();
  assert.match(DONE_TOKEN_TEXT.hetzner, /gives pages no way to delete a token/);
  assert.match(DONE_TOKEN_TEXT.digitalocean, /30 days/);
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

import { DONE_SERVICES_MISSED, DONE_SERVICES_TITLE, DONE_SERVICES_UNDECIDED, doneServicesLeft } from '../src/done.js';

test('services that did not reach the server are listed, each with how to connect it after setup', () => {
  assert.equal(doneServicesLeft([], true), null);
  assert.equal(doneServicesLeft(['nope'], false), null);
  const left = doneServicesLeft(['elevenlabs', 'telegram', 'obsidian'], true);
  assert.equal(left.missed, true);
  assert.deepEqual(left.items.map((i) => [i.id, i.title, i.text]), [
    ['elevenlabs', 'ElevenLabs', 'In the app: Settings ▸ Secrets, ElevenLabs API key.'],
    ['telegram', 'Telegram account', 'In the app: Settings ▸ Connections ▸ Telegram account.'],
    ['obsidian', 'Obsidian sync', 'Added on your server, by its guide.'],
  ]);
  assert.equal(left.items[2].guide, 'https://github.com/jagajaga/suslik/blob/main/docs/modules/sync.md');
  // the server's word decides which sentence: it stopped waiting, or the rows were never decided
  assert.equal(doneModel(result({ late_keys: 'missed' }), 0, null, [], ['oura']).servicesLeft.missed, true);
  assert.equal(doneModel(result(), 0, null, [], ['oura']).servicesLeft.missed, false);
  assert.equal(doneModel(result(), 0, null, [], []).servicesLeft, null);
});

test('the done screen says which services are not connected yet, after the phone, with each one\'s way to finish', () => {
  doneForgetSaved();
  const h = harness();
  const { element, dispose } = renderDone(doneModel(result({ late_keys: 'missed' }), 0, null, [], ['flights', 'logins']), h.deps);
  assert.deepEqual(sectionsOf(element), ['Connect your device', DONE_SERVICES_TITLE]);
  const flat = JSON.stringify(element);
  assert.ok(flat.includes(DONE_SERVICES_MISSED) && !flat.includes(DONE_SERVICES_UNDECIDED));
  assert.ok(flat.includes('done-service-flights') && flat.includes('SerpApi key or Travelpayouts API token'));
  assert.ok(flat.includes('done-service-logins') && flat.includes('Open its guide'));
  dispose();
  const undecided = renderDone(doneModel(result(), 0, null, [], ['oura']), h.deps);
  assert.ok(JSON.stringify(undecided.element).includes(DONE_SERVICES_UNDECIDED));
  undecided.dispose();
});
