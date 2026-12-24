// SPDX-License-Identifier: AGPL-3.0-only
// "Connect your services" (services.js, services-step.js): every service has its own Connect and Skip and there is no
// "skip all"; Continue waits until each one is decided; what is connected goes to the server as keys, what is left for
// the app as CONNECT_IN_APP, which the server knows (suslik/src/setup-notices.js); every row is THE service row.
import assert from 'node:assert/strict';
import { existsSync, readFileSync, readdirSync } from 'node:fs';
import { join } from 'node:path';
import { test } from 'node:test';
import { CHECKED_KEYS, CONNECT_IN_APP_KEY, IN_APP, SERVICES, SERVICE_GROUPS, connectInAppValue, googleRedirectUri, googleSigninLink,
  serviceSpec, servicesEvents, servicesHint, servicesModel, servicesSummary } from '../src/services.js';
import { KEY_NAMES, KEYS_MADE, keyTestId } from '../src/keys.js';
import { safeLink } from '../src/links.js';
import { CONNECT_IN_APP } from '../../suslik/src/setup-notices.js';

const repo = join(import.meta.dirname, '../..');
const src = join(repo, 'setup/src');
const WA = 'ab'.repeat(32);
const all = (decision) => Object.fromEntries(SERVICES.map((s) => [s.id, decision]));

test('every service Suslik connects to is listed once, grouped, and every key the page asks for belongs to one', () => {
  const ids = SERVICES.map((s) => s.id);
  assert.deepEqual(ids, ['gmail', 'calendar', 'contacts', 'drive', 'maps', 'telegram', 'whatsapp', 'bot', 'slack', 'oura', 'garmin',
    'elevenlabs', 'flights', 'fireflies', 'obsidian', 'linkedin', 'logins', 'tailnet']);
  assert.equal(new Set(ids).size, ids.length);
  assert.deepEqual([...new Set(SERVICES.flatMap((s) => s.keys))].sort(), [...KEY_NAMES].sort(), 'keys.js KEY_NAMES, each in a service');
  for (const g of SERVICE_GROUPS) assert.ok(g.title && g.blurb && g.services.length, g.id);
  for (const s of SERVICES) assert.ok(s.title && s.blurb && ['key', 'app', 'google', 'guide'].includes(s.how), s.id);
  // a module the apps cannot add yet links to its guide, a document of this repository, as the Inbox item does
  for (const s of SERVICES.filter((x) => x.how === 'guide')) {
    const path = s.guide.replace('https://github.com/jagajaga/suslik/blob/main/', '');
    assert.ok(existsSync(join(repo, path)), `${s.id}: ${path}`);
    assert.equal(CONNECT_IN_APP[s.id].target, s.guide, s.id);
    assert.equal(safeLink(s.guide), s.guide, s.id);
  }
});

// What else Suslik connects to, from where it is defined: every connector of the catalog and every one the apps show,
// every module of the installer that connects an account of the owner's, and every owner-module example. A new one
// fails here until it is a service (or, for a module or an example that connects no account, named in NOT_A_SERVICE).
const MODULE_SERVICE = { sync: 'obsidian', telegram: 'telegram', whatsapp: 'whatsapp', gmail: 'gmail', calendar: 'calendar',
  meetings: 'fireflies', garmin: 'garmin', tailnet: 'tailnet', logins: 'logins' };
const NOT_A_SERVICE = ['auth', 'media', 'people', 'proactive', 'backup', 'selfadmin', 'suslik', 'camoucat'];
test('every connector, account module and owner-module example Suslik has is a service on the step', () => {
  const ids = new Set(SERVICES.map((s) => s.id));
  const dirs = (d) => readdirSync(join(repo, d), { withFileTypes: true }).filter((e) => e.isDirectory()).map((e) => e.name);
  for (const id of [...dirs('connectors/catalog'), ...dirs('connectors/shown'), ...dirs('docs/examples/owner-modules')]) {
    assert.ok(ids.has(id) || NOT_A_SERVICE.includes(id), `${id} is not on the services step`);
  }
  const installer = readFileSync(join(repo, 'scripts/installer.py'), 'utf8');
  const body = installer.slice(installer.indexOf('\nMODULES: dict[str, dict] = {'));
  const modules = [...body.slice(0, body.indexOf('\n}\n')).matchAll(/^ {4}"([a-z]+)": \{/gm)].map((m) => m[1]);
  assert.ok(modules.length > 10, 'read the installer\'s modules');
  for (const m of modules) {
    if (NOT_A_SERVICE.includes(m)) continue;
    assert.ok(Object.hasOwn(MODULE_SERVICE, m) && ids.has(MODULE_SERVICE[m]), `module ${m} is not on the services step`);
  }
});

test('the services left for the app are the ones the server makes an Inbox item for, and each opens its own page', () => {
  assert.deepEqual([...IN_APP].sort(), Object.keys(CONNECT_IN_APP).sort());
  for (const id of IN_APP) {
    // a module run by commands on the server has no page in the apps: its item says the commands
    if (serviceSpec(id).how === 'guide') assert.equal(CONNECT_IN_APP[id].guide, true, id);
    else assert.match(CONNECT_IN_APP[id].target, /^suslik:\/\/settings\/[a-z0-9-]+$/, id);
  }
  assert.deepEqual(KEYS_MADE, [CONNECT_IN_APP_KEY]);
});

test('nothing decided: not ready, every service left, nothing to send', () => {
  const m = servicesModel();
  assert.equal(m.ready, false);
  assert.deepEqual(m.left, SERVICES.map((s) => s.id));
  assert.ok(m.services.every((s) => s.state === 'todo'));
  assert.deepEqual(m.values, {});
  assert.deepEqual(m.connectInApp, []);
  assert.equal(servicesSummary(m), `0 of ${SERVICES.length} decided. ${SERVICES.length} left.`);
  assert.match(servicesHint(m), /^Connect or skip each service to go on\. Left: Gmail, Google Calendar, Google Contacts and \d+ more\.$/);
});

test('there is no skip-all: one decision covers exactly one service, and ready needs each of them', () => {
  const decisions = all('skip');
  for (const s of SERVICES) {
    const { [s.id]: _, ...rest } = decisions;
    const m = servicesModel({ decisions: rest });
    assert.equal(m.ready, false, `${s.id} undecided holds it back`);
    assert.deepEqual(m.left, [s.id]);
  }
  const m = servicesModel({ decisions });
  assert.equal(m.ready, true);
  assert.deepEqual(m.values, {}, 'skipping everything sends nothing, not even CONNECT_IN_APP');
  assert.equal(servicesHint(m), null);
  assert.equal(servicesSummary(m), `${SERVICES.length} of ${SERVICES.length} decided: ${SERVICES.length} skipped. All done.`);
});

test('a service that needs only the app is left for the app at once; CONNECT_IN_APP lists them in order, joined with "."', () => {
  const m = servicesModel({ decisions: { ...all('skip'), tailnet: 'connect', slack: 'connect', bot: 'connect' } });
  assert.equal(m.ready, true);
  assert.deepEqual(m.connectInApp, ['bot', 'slack', 'tailnet']);
  assert.deepEqual(m.values, { CONNECT_IN_APP: 'bot.slack.tailnet' });
  assert.match(m.values.CONNECT_IN_APP, /^[A-Za-z0-9_.:/+=-]{1,512}$/, 'the gate\'s featureByte');
  assert.equal(connectInAppValue(['tailnet', 'nope', 'gmail']), 'gmail.tailnet');
  assert.deepEqual(servicesEvents(m.values), [{ kind: 'setSecret', key: 'CONNECT_IN_APP', value: 'bot.slack.tailnet' }]);
});

test('Connect on a key service waits for its key; a key of the wrong shape is refused with keys.js\'s words', () => {
  let m = servicesModel({ decisions: { flights: 'connect' } });
  let f = m.services.find((s) => s.id === 'flights');
  assert.equal(f.state, 'todo');
  assert.equal(f.connecting, true);
  m = servicesModel({ decisions: { flights: 'connect' }, values: { SERPAPI_KEY: 'a b' } });
  f = m.services.find((s) => s.id === 'flights');
  assert.equal(f.errors.SERPAPI_KEY, 'A key has only letters, digits and _ . : / + = -');
  m = servicesModel({ decisions: { flights: 'connect' }, values: { TRAVELPAYOUTS_TOKEN: ' tp-1 ' } });
  assert.equal(m.services.find((s) => s.id === 'flights').state, 'connected', 'one of the two is enough');
  assert.deepEqual(m.values, { TRAVELPAYOUTS_TOKEN: 'tp-1' });
});

test('a checked key is connected only once the provider took it; refused and unchecked say so', () => {
  const base = { decisions: { elevenlabs: 'connect' }, values: { ELEVENLABS_API_KEY: 'sk_abc' } };
  assert.deepEqual(CHECKED_KEYS, ['ELEVENLABS_API_KEY', 'FIREFLIES_API_KEY']);
  let s = servicesModel(base).services.find((x) => x.id === 'elevenlabs');
  assert.equal(s.state, 'todo');
  assert.equal(s.checking, true, 'not asked yet counts as checking');
  s = servicesModel({ ...base, checks: { ELEVENLABS_API_KEY: 'checking' } }).services.find((x) => x.id === 'elevenlabs');
  assert.equal(s.state, 'todo');
  s = servicesModel({ ...base, checks: { ELEVENLABS_API_KEY: 'bad' } }).services.find((x) => x.id === 'elevenlabs');
  assert.equal(s.state, 'todo');
  assert.match(s.errors.ELEVENLABS_API_KEY, /was not accepted/);
  const ok = servicesModel({ ...base, checks: { ELEVENLABS_API_KEY: 'ok' } });
  assert.equal(ok.services.find((x) => x.id === 'elevenlabs').state, 'connected');
  assert.deepEqual(ok.values, { ELEVENLABS_API_KEY: 'sk_abc' });
  const unknown = servicesModel({ ...base, checks: { ELEVENLABS_API_KEY: 'unknown' } }).services.find((x) => x.id === 'elevenlabs');
  assert.equal(unknown.state, 'connected');
  assert.match(unknown.notes.ELEVENLABS_API_KEY, /could not be checked from here/);
});

test('Telegram and WhatsApp take their keys here and are finished in the app; half a pair is not enough', () => {
  let m = servicesModel({ decisions: { telegram: 'connect' }, values: { TG_API_ID: '12345' } });
  let t = m.services.find((s) => s.id === 'telegram');
  assert.equal(t.state, 'todo');
  assert.equal(t.errors.TG_API_HASH, 'Needed with the Telegram api_id.');
  m = servicesModel({ decisions: { telegram: 'connect', whatsapp: 'connect' }, values: { TG_API_ID: '12345', TG_API_HASH: 'f00', WHATSAPP_DECRYPTION_KEY: WA.toUpperCase() } });
  assert.deepEqual(m.services.filter((s) => s.state === 'in-app').map((s) => s.id), ['telegram', 'whatsapp']);
  assert.deepEqual(m.values, { TG_API_ID: '12345', TG_API_HASH: 'f00', WHATSAPP_DECRYPTION_KEY: WA, CONNECT_IN_APP: 'telegram.whatsapp' });
});

test('the Google client is typed once for the group; a skipped service sends nothing that was typed for it', () => {
  const values = { GOOGLE_OAUTH_CLIENT_ID: '1234-abc.apps.googleusercontent.com', GOOGLE_OAUTH_CLIENT_SECRET: 'GOCSPX-x', SERPAPI_KEY: 'serp' };
  let m = servicesModel({ decisions: { gmail: 'connect', calendar: 'connect', drive: 'connect', flights: 'skip' }, values });
  assert.deepEqual(m.connectInApp, ['gmail', 'calendar', 'drive']);
  assert.deepEqual(m.values, { GOOGLE_OAUTH_CLIENT_ID: values.GOOGLE_OAUTH_CLIENT_ID, GOOGLE_OAUTH_CLIENT_SECRET: 'GOCSPX-x', CONNECT_IN_APP: 'gmail.calendar.drive' });
  m = servicesModel({ decisions: { gmail: 'skip', calendar: 'skip', drive: 'skip' }, values });
  assert.deepEqual(m.values, {});
});

test('a decision can be changed until Continue: skipped to connected, and back to undecided', () => {
  const decisions = { ...all('skip') };
  assert.equal(servicesModel({ decisions }).ready, true);
  delete decisions.oura;
  assert.equal(servicesModel({ decisions }).ready, false);
  decisions.oura = 'connect';
  const m = servicesModel({ decisions });
  assert.equal(m.ready, true);
  assert.equal(m.services.find((s) => s.id === 'oura').state, 'in-app');
});

test('the Google redirect address and the server\'s one-time link are made only from what the server gave', () => {
  assert.equal(googleRedirectUri('k7m2qx-203-0-113-7.sslip.io'), 'https://k7m2qx-203-0-113-7.sslip.io/api/v1/connect/google/callback');
  assert.equal(googleRedirectUri('https://Box.Example.org/'), 'https://box.example.org/api/v1/connect/google/callback');
  for (const bad of [null, '', 'x', 'https://a.b/c', 'a.b:8443', 'user@a.b', 'a..b']) assert.equal(googleRedirectUri(bad), null, String(bad));
  const link = 'https://k7m2qx-203-0-113-7.sslip.io/api/v1/connect/google/from-setup?t=' + 'A'.repeat(43);
  assert.equal(googleSigninLink(link, ['calendar', 'gmail', 'drive']), link + '&parts=gmail,calendar');
  assert.equal(googleSigninLink(link, ['drive', 'calendar', 'contacts', 'gmail']), link);
  assert.equal(googleSigninLink(link, ['gmail', 'calendar', 'contacts']), link + '&parts=gmail,calendar,contacts');
  assert.equal(googleSigninLink(link, []), null);
  assert.equal(googleSigninLink(link, ['drive']), null, 'Drive is allowed in the app, after a link');
  for (const bad of [undefined, link + 'x', link.replace('https', 'http'), 'https://evil.example/?u=' + link, link.replace('from-setup', 'setup')]) {
    assert.equal(googleSigninLink(bad, ['gmail']), null, String(bad));
  }
  assert.equal(safeLink(link + '&parts=gmail'), link + '&parts=gmail', 'links.js lets the page link it');
  assert.equal(safeLink(link + '&parts=gmail"x'), null);
});

test('no row is built but by THE service row: only ui.js names its class, and the step makes one per service', () => {
  // other tests write entry files into src/ for a moment (zz-*.js, bundle-all.test.mjs): not page source
  for (const f of readdirSync(src).filter((x) => x.endsWith('.js') && !x.startsWith('zz-'))) {
    let text;
    try { text = readFileSync(join(src, f), 'utf8'); } catch (e) { if (e.code === 'ENOENT') continue; throw e; }
    if (f !== 'ui.js') assert.doesNotMatch(text, /service-row|service-state|service-actions/, `${f} builds a row of its own`);
  }
  const step = readFileSync(join(src, 'services-step.js'), 'utf8');
  assert.equal(step.match(/serviceRow\(/g).length, 1, 'one call site, in the loop over every service');
  const code = (step + readFileSync(join(src, 'services.js'), 'utf8')).replace(/^\s*\/\/.*$/gm, '');
  assert.doesNotMatch(code, /skip all|skip everything|skipAll/i, 'no "skip all" anywhere but the comments that say there is none');
  assert.ok(readFileSync(join(repo, 'setup/style.css'), 'utf8').includes('.service-row {'));
});

// The step drawn with a tiny DOM stub (as cloud-card.test.mjs): what the person sees and presses.
class Node0 {
  constructor(tag) { this.tag = tag; this.children = []; this.attrs = {}; this.handlers = {}; this.className = ''; this.textContent = ''; this.value = ''; this.hidden = false; this.disabled = false; this.dataset = {}; this.classList = { add: () => {} }; }
  append(...xs) { this.children.push(...xs); }
  replaceChildren(...xs) { this.children = xs; }
  setAttribute(k, v) { this.attrs[k] = v; }
  getAttribute(k) { return this.attrs[k]; }
  addEventListener(k, f) { this.handlers[k] = f; }
  fire(k) { return this.handlers[k]?.(); }
  walk(f) { f(this); for (const c of this.children) if (c instanceof Node0) c.walk(f); }
  find(id) { let hit = null; this.walk((n) => { if (n.attrs['data-testid'] === id) hit = n; }); return hit; }
  all(pred) { const out = []; this.walk((n) => { if (pred(n)) out.push(n); }); return out; }
  text() { let t = this.textContent; for (const c of this.children) t += c instanceof Node0 ? c.text() : c.data; return t; }
}

async function mount(extra = {}) {
  globalThis.document = { createElement: (t) => new Node0(t), createTextNode: (data) => ({ data }) };
  const { renderServicesStep } = await import('../src/services-step.js');
  const timers = [];
  const changes = [];
  const continued = [];
  const view = renderServicesStep({
    onChange: (m) => changes.push(m), onContinue: (m) => continued.push(m),
    wait: (fn) => { timers.push(fn); return () => { const i = timers.indexOf(fn); if (i >= 0) timers.splice(i, 1); }; },
    ...extra,
  });
  const type = (name, v) => { const input = view.element.find(keyTestId(name)); input.value = v; input.fire('input'); };
  return { view, timers, changes, continued, type, el: view.element, press: (id) => view.element.find(id).fire('click') };
}

test('drawn: every service is one row with its own Connect and Skip; Continue waits for the last one', async () => {
  const { view, el, press, continued } = await mount();
  const rows = el.all((n) => n.className === 'service-row');
  assert.equal(rows.length, SERVICES.length);
  for (const s of SERVICES) {
    const row = el.find('service-' + s.id);
    assert.ok(rows.includes(row), s.id);
    assert.equal(row.find('service-' + s.id + '-connect').text(), 'Connect');
    assert.equal(row.find('service-' + s.id + '-skip').text(), 'Skip');
    assert.equal(row.find('service-' + s.id + '-undo').hidden, true);
  }
  assert.doesNotMatch(el.text(), /skip all/i);
  const next = el.find('services-continue');
  for (const s of SERVICES) {
    assert.equal(next.disabled, true, `still waiting before ${s.id}`);
    press('service-' + s.id + '-skip');
    assert.equal(el.find('service-' + s.id).dataset.state, 'skipped');
    assert.equal(el.find('service-' + s.id + '-state').textContent, 'Skipped');
  }
  assert.equal(next.disabled, false);
  assert.equal(el.find('services-hint').hidden, true);
  press('service-oura-undo');
  assert.equal(el.find('service-oura').dataset.state, 'todo');
  assert.equal(next.disabled, true, 'an undone row holds Continue again');
  assert.match(el.find('services-hint').textContent, /Left: Oura\./);
  next.fire('click');
  assert.equal(continued.length, 0);
  press('service-oura-connect');
  assert.equal(el.find('service-oura-state').textContent, 'Finish in the app');
  next.fire('click');
  assert.equal(continued.length, 1);
  assert.deepEqual(view.values(), { CONNECT_IN_APP: 'oura' });
  view.dispose();
});

test('drawn: a checked key is asked once typing stops, for the value it then has; a late answer for an old value is dropped', async () => {
  const asked = [];
  let answer;
  const { view, el, press, timers, type } = await mount({ checkKey: (name, value) => { asked.push([name, value]); return new Promise((r) => { answer = r; }); } });
  press('service-elevenlabs-connect');
  assert.equal(el.find('service-elevenlabs').find(keyTestId('ELEVENLABS_API_KEY')).attrs['data-testid'], 'more-key-elevenlabs-api-key');
  type('ELEVENLABS_API_KEY', 'sk_one');
  type('ELEVENLABS_API_KEY', 'sk_two');
  assert.equal(timers.length, 1, 'the first wait was cancelled');
  assert.equal(el.find('service-elevenlabs-state').textContent, 'Checking');
  timers.shift()();
  assert.deepEqual(asked, [['ELEVENLABS_API_KEY', 'sk_two']]);
  answer('bad');
  await new Promise((r) => setImmediate(r));
  assert.match(el.find('service-elevenlabs').text(), /was not accepted/);
  assert.equal(el.find('service-elevenlabs').dataset.state, 'todo');
  type('ELEVENLABS_API_KEY', 'sk_three');
  timers.shift()();
  answer('ok');
  await new Promise((r) => setImmediate(r));
  assert.equal(el.find('service-elevenlabs').dataset.state, 'connected');
  assert.deepEqual(view.values(), { ELEVENLABS_API_KEY: 'sk_three' });
  view.dispose();
});

test('drawn: the Google group asks for the client once, then shows the redirect and "Sign in with Google" when the server gives them', async () => {
  const { view, el, press, type } = await mount();
  const shared = el.find('service-shared-google');
  assert.equal(shared.hidden, true);
  press('service-gmail-connect');
  assert.equal(shared.hidden, false);
  assert.equal(el.all((n) => n.attrs['data-testid'] === keyTestId('GOOGLE_OAUTH_CLIENT_ID')).length, 1, 'one field for the group');
  assert.match(el.find('service-google-redirect').text(), /shows here once it is up/);
  type('GOOGLE_OAUTH_CLIENT_ID', '1234-abc.apps.googleusercontent.com');
  type('GOOGLE_OAUTH_CLIENT_SECRET', 'GOCSPX-x');
  assert.equal(el.find('service-gmail').dataset.state, 'in-app');
  view.setServer({ host: 'k7m2qx-203-0-113-7.sslip.io' });
  assert.equal(el.find('service-google-redirect-uri').text(), 'https://k7m2qx-203-0-113-7.sslip.io/api/v1/connect/google/callback');
  assert.equal(el.find('service-google-signin').children.length, 0);
  const link = 'https://k7m2qx-203-0-113-7.sslip.io/api/v1/connect/google/from-setup?t=' + 'B'.repeat(43);
  view.setServer({ connectLinks: { google: link } });
  const a = el.find('service-google-signin').all((n) => n.tag === 'a')[0];
  assert.equal(a.href, link + '&parts=gmail');
  assert.equal(a.attrs.target, '_blank');
  view.dispose();
});
