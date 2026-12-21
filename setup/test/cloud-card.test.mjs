// SPDX-License-Identifier: AGPL-3.0-only
// Drives renderCloud with a tiny DOM stub and a stub gate api.
import assert from 'node:assert/strict';
import { test } from 'node:test';

class Node0 {
  constructor(tag) {
    this.tag = tag; this.children = []; this.attrs = {}; this.handlers = {}; this.className = ''; this.textContent = ''; this.value = '';
  }
  append(...xs) { this.children.push(...xs); }
  replaceChildren(...xs) { this.children = xs; }
  setAttribute(k, v) { this.attrs[k] = v; }
  addEventListener(k, f) { this.handlers[k] = f; }
  fire(k) { return this.handlers[k]?.(); }
  walk(f) { f(this); for (const c of this.children) if (c instanceof Node0) c.walk(f); }
  find(id) { let hit = null; this.walk((n) => { if (n.attrs['data-testid'] === id) hit = n; }); return hit; }
  text() { let t = this.textContent; for (const c of this.children) t += c instanceof Node0 ? c.text() : c.data; return t; }
}
globalThis.document = { createElement: (t) => new Node0(t), createTextNode: (data) => ({ data }) };
const unloads = [];
globalThis.window = { addEventListener: (k, f) => unloads.push(f), removeEventListener: (k, f) => { const i = unloads.indexOf(f); if (i >= 0) unloads.splice(i, 1); } };
const { renderCloud } = await import('../src/cloud.js');

// refuse: { [api call name]: note } — the gate's refusal, delivered during that call as the real gate does.
function setup(known, extra = {}, refuse = {}) {
  const calls = [];
  const handlers = {};
  const timers = [];
  const api = new Proxy({}, {
    get: (_, name) => (name === 'on' ? (k, f) => { handlers[k] = f; } : (...a) => {
      calls.push([name, ...a]);
      const note = refuse[name];
      if (note) handlers[note.kind](note);
    }),
  });
  let record = known;
  const created = [];
  const maybe = [];
  const root = renderCloud({
    api, buildInfo: { release: 'v1.0.0' }, onLinux() {}, onCreated: (s) => created.push(s),
    loadResume: () => record, saveResume: (r) => { record = r; }, clearResume: () => { record = null; },
    newName: () => 'suslik-ab12', newCode: () => 'C'.repeat(52), newPrefix: () => 'k7m2qx', answersReady: () => true,
    resetGate: () => calls.push(['reset']), later: (f, ms) => { const x = { f, ms }; timers.push(x); return () => { const i = timers.indexOf(x); if (i >= 0) timers.splice(i, 1); }; },
    onServerMaybe: (v) => maybe.push(v), ...extra,
  });
  return { root, calls, handlers, created, timers, maybe, record: () => record };
}
const saved = { provider: 'hetzner', serverId: '77', serverName: 'suslik-zz99', setupCode: 'S'.repeat(52), createdAt: 'x' };
const names = (calls) => calls.map((c) => c[0]);
function typeToken(t, v) {
  const input = t.root.find('cloud-token');
  input.value = v;
  input.fire('input');
}

test('reload with a record offers Resume and Delete, never Create, and restores the gate', () => {
  const t = setup(saved);
  assert.ok(t.root.find('cloud-resume') && t.root.find('cloud-delete'));
  assert.equal(t.root.find('cloud-create'), null);
  assert.deepEqual(t.calls, [['chooseCloud', 'hetzner'], ['setSecret', 'setupCode', saved.setupCode]]);
  typeToken(t, 'hz-token');
  t.root.find('cloud-resume').fire('click');
  // a fresh gate each time: a wrong token can be corrected and Resume pressed again
  assert.deepEqual(t.calls.slice(2), [['reset'], ['chooseCloud', 'hetzner'], ['setSecret', 'setupCode', saved.setupCode],
    ['setSecret', 'cloudToken', 'hz-token'], ['resume', '77', 'suslik-zz99']]);
});

const found = { id: 77, name: saved.serverName, host: '203.0.113.5' };

test('Delete reviews the server found, requires a fresh confirmation and blocks duplicate deletes', () => {
  const t = setup(saved);
  typeToken(t, 'hz-token');
  t.root.find('cloud-delete').fire('click');
  t.handlers.serverKnown(found);
  assert.equal(names(t.calls).includes('deleteServer'), false);
  assert.equal(t.created.length, 0);
  const confirm = t.root.find('cloud-delete-confirm');
  assert.equal(confirm.textContent, 'Delete ' + saved.serverName);
  confirm.fire('click');
  confirm.fire('click');
  assert.equal(names(t.calls).filter((n) => n === 'deleteServer').length, 1);
  t.handlers.deleted({});
  assert.equal(t.record(), null);
  assert.ok(t.root.find('provider-hetzner'));
  assert.match(t.root.text(), /Server deleted. Backup storage may still be billed separately/);
  t.root.find('provider-hetzner').fire('click');
  assert.doesNotMatch(t.root.text(), /Server deleted/);
});

test('a failed Delete lookup followed by Resume cannot delete the server', () => {
  for (const token of ['', 'bad token', 'revoked']) {
    const t = setup(saved);
    typeToken(t, token);
    t.root.find('cloud-delete').fire('click');
    if (token === 'revoked') t.handlers.providerError({ op: 'getServer', status: 401 });
    typeToken(t, 'hz-token');
    t.root.find('cloud-resume').fire('click');
    t.handlers.serverKnown(found);
    assert.equal(names(t.calls).includes('deleteServer'), false);
    assert.equal(t.root.find('cloud-delete-confirm'), null);
    assert.equal(t.created.length, 1);
  }
});

test('Keep and resume invalidates the delete confirmation', () => {
  const t = setup(saved);
  typeToken(t, 'hz-token');
  t.root.find('cloud-delete').fire('click');
  t.handlers.serverKnown(found);
  const confirm = t.root.find('cloud-delete-confirm');
  t.root.find('cloud-resume').fire('click');
  confirm.fire('click');
  assert.equal(t.created.length, 1);
  assert.equal(names(t.calls).includes('deleteServer'), false);
});

test('a failed delete keeps the recovery record and offers a choice again', () => {
  const t = setup(saved);
  typeToken(t, 'hz-token');
  t.root.find('cloud-delete').fire('click');
  t.handlers.serverKnown(found);
  t.root.find('cloud-delete-confirm').fire('click');
  t.handlers.providerError({ op: 'delete', status: 503, body: '' });
  assert.equal(t.record().serverName, saved.serverName);
  assert.ok(t.root.find('cloud-delete-confirm'));
  t.root.find('cloud-resume').fire('click');
  assert.equal(t.created.length, 1);
});

async function toReady(t, provider = 'hetzner') {
  t.root.find('provider-' + provider).fire('click');
  typeToken(t, 'hz-token');
  t.root.find('cloud-check').fire('click');
  t.handlers.tokenOk({});
  const enc = (o) => new TextEncoder().encode(JSON.stringify(o));
  t.handlers.catalog({ part: 1, body: enc({ locations: [{ name: 'nbg9', city: 'Exampleburg', country: 'DE' }] }) });
  t.handlers.catalog({ part: 2, body: enc({ server_types: [{ name: 'm4', cores: 2, memory: 4, prices: [{ location: 'nbg9', price_monthly: { gross: '7.49' } }] }] }) });
}

test('Create saves the record first, then creates', async () => {
  const t = setup(null);
  await toReady(t);
  t.root.find('cloud-create').fire('click');
  assert.equal(t.record().serverName, 'suslik-ab12');
  assert.equal(t.record().serverId, null);
  const i = t.calls.findIndex((c) => c[0] === 'create');
  assert.deepEqual(t.calls[i], ['create', { region: 'nbg9', size: 'm4', name: 'suslik-ab12' }]);
  assert.ok(names(t.calls).indexOf('setSecret') < i);
});

test('a 4xx create rejection clears the record and offers Create again', async () => {
  const t = setup(null);
  await toReady(t);
  t.root.find('cloud-create').fire('click');
  t.handlers.providerError({ op: 'create', status: 422, body: new Uint8Array() });
  assert.equal(t.record(), null);
  assert.match(t.root.text(), new RegExp('not available in this region'));
  assert.ok(t.root.find('cloud-create'));
  assert.deepEqual(t.maybe, [true, false]);
});

for (const [why, status] of [['a 5xx', 503], ['a lost answer', 0], ['a 2xx the gate could not read', 201]]) {
  test(`${why} to the create keeps the record, offers no second Create and looks the server up by name`, async () => {
    const t = setup(null);
    await toReady(t);
    t.root.find('cloud-create').fire('click');
    const first = t.record();
    t.handlers.providerError({ op: 'create', status, body: new Uint8Array() });
    assert.deepEqual(t.record(), first);
    assert.equal(t.root.find('cloud-create'), null);
    assert.match(t.root.text(), new RegExp('looking for it by name'));
    assert.ok(t.root.find('cloud-start-over'));
    // the card ticks the gate, which sends findServer, until the server is known
    assert.equal(t.timers.length, 1);
    t.timers.shift().f();
    assert.equal(t.calls.at(-1)[0], 'tick');
    t.handlers.providerError({ op: 'findServer', status: 200, body: new Uint8Array() });
    assert.match(t.root.text(), new RegExp('No server named suslik-ab12 was found at Hetzner yet'));
    assert.equal(t.timers.length, 1);
    t.timers.shift().f();
    t.handlers.serverKnown({ id: 9, name: 'suslik-ab12', host: '203.0.113.5' });
    assert.deepEqual(t.record(), { ...first, serverId: '9' });
    assert.equal(t.created.length, 1);
    t.timers.forEach((x) => x.f());
    assert.equal(names(t.calls).filter((n) => n === 'create').length, 1);
    assert.equal(names(t.calls).filter((n) => n === 'tick').length, 2);
  });
}

test('every pick starts a fresh gate, so the token goes to the provider on screen', () => {
  const t = setup(null);
  t.root.find('provider-hetzner').fire('click');
  t.root.walk((n) => { if (n.textContent === 'Back') n.fire('click'); });
  t.root.find('provider-digitalocean').fire('click');
  typeToken(t, 'dop_v1_x');
  t.root.find('cloud-check').fire('click');
  const lastReset = t.calls.map((c) => c[0]).lastIndexOf('reset');
  assert.deepEqual(t.calls.slice(lastReset), [['reset'], ['chooseCloud', 'digitalocean'], ['setSecret', 'cloudToken', 'dop_v1_x'], ['checkToken']]);
  t.handlers.tokenRejected({});
  t.root.walk((n) => { if (n.textContent === 'Back') n.fire('click'); });
  t.root.find('provider-other').fire('click');
  assert.deepEqual(t.calls.slice(-2), [['reset'], ['chooseLinux']]);
});

test('Create rebuilds the gate: provider, the checked token, the setup code, then the create', async () => {
  const t = setup(null);
  await toReady(t);
  const at = t.calls.length;
  t.root.find('cloud-create').fire('click');
  assert.deepEqual(t.calls.slice(at), [['reset'], ['chooseCloud', 'hetzner'], ['setSecret', 'setupCode', 'C'.repeat(52)],
    ['setAnswer', 'namePrefix', 'k7m2qx'],
    ['setSecret', 'cloudToken', 'hz-token'], ['sendAnswers', { provider: 'hetzner', region: 'nbg9', name: 'suslik-ab12' }],
    ['create', { region: 'nbg9', size: 'm4', name: 'suslik-ab12' }]]);
  // the record keeps the prefix the cloud-init carries, for a reload to poll the same name
  assert.equal(t.record().namePrefix, 'k7m2qx');
});

test('a reload restores the name prefix with the setup code, and again before Resume', () => {
  const t = setup({ ...saved, namePrefix: 'abcd23' });
  assert.deepEqual(t.calls, [['chooseCloud', 'hetzner'], ['setSecret', 'setupCode', saved.setupCode],
    ['setAnswer', 'namePrefix', 'abcd23']]);
  typeToken(t, 'hz-token');
  t.root.find('cloud-resume').fire('click');
  assert.deepEqual(t.calls.slice(3), [['reset'], ['chooseCloud', 'hetzner'], ['setSecret', 'setupCode', saved.setupCode],
    ['setAnswer', 'namePrefix', 'abcd23'], ['setSecret', 'cloudToken', 'hz-token'], ['resume', '77', 'suslik-zz99']]);
});

test('Other provider: the cloud-init carries a fresh name prefix', () => {
  const t = setup(null, { aiStep: () => document.createElement('div') });
  t.root.find('provider-other').fire('click');
  t.root.find('cloud-init-show').fire('click');
  assert.deepEqual(t.calls.slice(-6), [['reset'], ['chooseLinux'], ['setSecret', 'setupCode', 'C'.repeat(52)],
    ['sendAnswers'], ['setAnswer', 'namePrefix', 'k7m2qx'], ['renderCloudInit']]);
});

test('an answer the gate refuses does not count as a refused create: the record is kept', async () => {
  // e.g. a stray OpenAI key under a subscription: refused, yet the create still goes out
  const t = setup(null, {}, { sendAnswers: { kind: 'invalid', what: 'openai key' } });
  await toReady(t);
  t.root.find('cloud-create').fire('click');
  assert.ok(names(t.calls).indexOf('sendAnswers') < names(t.calls).indexOf('create'));
  assert.match(t.root.text(), new RegExp('Creating suslik-ab12'));
  assert.equal(t.record().serverName, 'suslik-ab12');
  assert.deepEqual(t.maybe, [true]);
  assert.equal(t.root.find('cloud-create'), null);
});

test('a 401 while looking for a lost server stops the lookup and asks for a new token', async () => {
  const t = setup(null);
  await toReady(t);
  t.root.find('cloud-create').fire('click');
  const first = t.record();
  t.timers.length = 0;
  t.handlers.providerError({ op: 'create', status: 0, body: new Uint8Array() });
  assert.equal(t.timers.length, 1);
  t.timers.shift().f();
  assert.equal(t.calls.at(-1)[0], 'tick');
  t.handlers.providerError({ op: 'findServer', status: 401, body: new Uint8Array() });
  assert.match(t.root.text(), new RegExp('did not accept this token\\. Paste a new one to keep looking for suslik-ab12'));
  assert.doesNotMatch(t.root.text(), new RegExp('looking for it by name'));
  assert.match(t.root.text(), new RegExp('suslik-ab12 may have been created for this setup'));
  assert.equal(t.timers.length, 0);
  assert.deepEqual(t.record(), first);
  // the new token resumes by name, with the same setup code and name prefix
  typeToken(t, 'hz-new');
  const at = t.calls.length;
  t.root.find('cloud-resume').fire('click');
  assert.deepEqual(t.calls.slice(at), [['reset'], ['chooseCloud', 'hetzner'], ['setSecret', 'setupCode', 'C'.repeat(52)],
    ['setAnswer', 'namePrefix', 'k7m2qx'], ['setSecret', 'cloudToken', 'hz-new'], ['resume', '', 'suslik-ab12']]);
  t.handlers.serverKnown({ id: 9, name: 'suslik-ab12', host: '203.0.113.5' });
  assert.equal(t.created.length, 1);
});

test('a resume by name that finds nothing says so, not that a create went unanswered', () => {
  const t = setup({ ...saved, serverId: null });
  typeToken(t, 'hz-token');
  t.root.find('cloud-resume').fire('click');
  t.handlers.providerError({ op: 'findServer', status: 200, body: new Uint8Array() });
  assert.match(t.root.text(), new RegExp('No server named suslik-zz99 was found at Hetzner yet'));
  assert.match(t.root.text(), new RegExp('may still exist and be billed to you\\. The page keeps looking for it by name'));
  assert.doesNotMatch(t.root.text(), new RegExp('did not confirm|no answer'));
  assert.equal(t.timers.length, 1);
});

test('the token is trimmed, and one the gate cannot take is refused on the spot', () => {
  const t = setup(null);
  t.root.find('provider-hetzner').fire('click');
  typeToken(t, '  hz-token \n');
  t.root.find('cloud-check').fire('click');
  assert.deepEqual(t.calls.at(-2), ['setSecret', 'cloudToken', 'hz-token']);
  t.handlers.tokenRejected({});
  typeToken(t, 'hz token!');
  const at = t.calls.length;
  t.root.find('cloud-check').fire('click');
  assert.equal(t.calls.length, at);
  assert.match(t.root.text(), new RegExp('only letters, digits'));
  assert.ok(t.root.find('cloud-check'));
});

test('a refusal from the gate leaves no spinner: the token step or Create comes back with the reason', async () => {
  const t = setup(null, {}, { checkToken: { kind: 'invalid', what: 'cloud token' } });
  t.root.find('provider-hetzner').fire('click');
  typeToken(t, 'hz-token');
  t.root.find('cloud-check').fire('click');
  assert.doesNotMatch(t.root.text(), new RegExp('Checking the token'));
  assert.match(t.root.text(), new RegExp('could not use this token'));
  assert.ok(t.root.find('cloud-check'));

  const c = setup(null, {}, { create: { kind: 'invalid', what: 'answers' } });
  await toReady(c);
  c.root.find('cloud-create').fire('click');
  assert.doesNotMatch(c.root.text(), new RegExp('Creating'));
  assert.match(c.root.text(), new RegExp('answers above are missing'));
  assert.equal(c.record(), null);
  assert.ok(c.root.find('cloud-create'));
});

test('a resume record older than two days says how old it is', () => {
  const old = { ...saved, createdAt: '2026-11-01T00:00:00Z' };
  const t = setup(old, { now: () => Date.parse('2026-11-04T01:00:00Z') });
  assert.match(t.root.text(), new RegExp('It was created 3 days ago\\.'));
  const fresh = setup({ ...saved, createdAt: '2026-11-03T00:00:00Z' }, { now: () => Date.parse('2026-11-04T01:00:00Z') });
  assert.doesNotMatch(fresh.root.text(), new RegExp('days ago'));
});

test('Create stays disabled until the answers are ready', async () => {
  let ready = false;
  let poke = () => {};
  const t = setup(null, { answersReady: () => ready, onAnswersChange: (f) => { poke = f; } });
  await toReady(t);
  assert.equal(t.root.find('cloud-create').disabled, true);
  t.root.find('cloud-create').fire('click');
  assert.ok(!names(t.calls).includes('create'));
  ready = true;
  poke();
  assert.notEqual(t.root.find('cloud-create').disabled, true);
});

test('start over needs a confirmation and then forgets the record', () => {
  const t = setup(saved);
  t.root.find('cloud-start-over').fire('click');
  assert.ok(t.record());
  t.root.find('cloud-start-over-confirm').fire('click');
  assert.equal(t.record(), null);
});

test('a card dropped by the page takes its unload warning with it', () => {
  const before = unloads.length;
  const offs = [];
  setup(null, { onDispose: (f) => offs.push(f) });
  assert.equal(unloads.length, before + 1);
  for (const off of offs) off();
  assert.equal(unloads.length, before);
});

// ---- Try again: a server that never came up is deleted and a new one created --------------------

async function created(t) {
  await toReady(t);
  t.root.find('cloud-create').fire('click');
  t.handlers.serverKnown({ id: 4711, name: 'suslik-ab12', host: '203.0.113.7' });
}

test('Try again deletes the server, then creates a new one with the same choices and a new name, code and prefix', async () => {
  let control = null;
  const recreated = [];
  let n = 0;
  const t = setup(null, {
    onControl: (c) => { control = c; }, onRecreate: () => recreated.push('card'),
    newName: () => ['suslik-ab12', 'suslik-cd34'][n], newCode: () => ['C', 'D'][n].repeat(52), newPrefix: () => ['k7m2qx', 'zz23ab'][n++],
  });
  await created(t);
  assert.equal(t.created.length, 1);
  assert.equal(t.record().serverId, '4711');
  assert.equal(control.again(), true);
  assert.equal(names(t.calls).at(-1), 'deleteServer');
  // a second click while the delete is on its way does nothing
  assert.equal(control.again(), false);
  assert.equal(names(t.calls).filter((c) => c === 'deleteServer').length, 1);
  const at = t.calls.length;
  t.handlers.deleted({});
  assert.deepEqual(recreated, ['card']);
  assert.match(t.root.text(), /Server deleted. Backup storage may still be billed separately/);
  // the create waits for the next turn, outside the gate's own output
  assert.equal(names(t.calls.slice(at)).includes('create'), false);
  assert.equal(t.timers.length, 1);
  t.timers.shift().f();
  assert.deepEqual(t.calls.slice(at), [['reset'], ['chooseCloud', 'hetzner'], ['setSecret', 'setupCode', 'D'.repeat(52)],
    ['setAnswer', 'namePrefix', 'zz23ab'], ['setSecret', 'cloudToken', 'hz-token'],
    ['sendAnswers', { provider: 'hetzner', region: 'nbg9', name: 'suslik-cd34' }],
    ['create', { region: 'nbg9', size: 'm4', name: 'suslik-cd34' }]]);
  assert.equal(t.record().serverName, 'suslik-cd34');
  assert.equal(t.record().serverId, null);
  assert.match(t.root.text(), /Creating suslik-cd34/);
  t.handlers.serverKnown({ id: 4712, name: 'suslik-cd34', host: '203.0.113.8' });
  assert.equal(t.created.length, 2);
  assert.equal(t.created[1].name, 'suslik-cd34');
});

test('Try again whose delete fails creates nothing and can be pressed again', async () => {
  let control = null;
  const t = setup(null, { onControl: (c) => { control = c; }, onRecreate: () => assert.fail('no recreate') });
  await created(t);
  control.again();
  t.handlers.providerError({ op: 'delete', status: 503, body: new Uint8Array() });
  assert.equal(names(t.calls).includes('create') && names(t.calls).filter((c) => c === 'create').length, 1);
  assert.equal(t.record().serverName, 'suslik-ab12');
  assert.equal(control.again(), true);
});

test('a plain Delete (not Try again) still goes back to the provider choice', async () => {
  const t = setup(null, { onRecreate: () => assert.fail('no recreate') });
  await created(t);
  t.handlers.deleted({});
  assert.ok(t.root.find('provider-hetzner'));
  assert.equal(t.timers.length, 0);
});

test('Try again before a server exists does nothing', () => {
  let control = null;
  setup(null, { onControl: (c) => { control = c; } });
  assert.equal(control.again(), false);
});

test('replacement refuses to delete a resumed server when the plan is unavailable', () => {
  let control;
  const t = setup(saved, { onControl: (c) => { control = c; } });
  typeToken(t, 'hz-token');
  t.root.find('cloud-resume').fire('click');
  t.handlers.serverKnown(found);
  assert.equal(control.canReplace(), false);
  assert.equal(control.again(), false);
  assert.equal(names(t.calls).includes('deleteServer'), false);
  assert.ok(t.record());
});

test('replacement checks the answers again before deleting', async () => {
  let control;
  let ready = true;
  const t = setup(null, { onControl: (c) => { control = c; }, answersReady: () => ready });
  await created(t);
  assert.equal(control.canReplace(), true);
  ready = false;
  assert.equal(control.canReplace(), false);
  assert.equal(control.again(), false);
  assert.equal(names(t.calls).includes('deleteServer'), false);
});

test('billing summary follows the backup choice without losing the plan', async () => {
  let update;
  let choice = 'storagebox';
  const t = setup(null, { backupChoice: () => choice, onAnswersChange: (cb) => { update = cb; } });
  await toReady(t);
  const billing = t.root.find('cloud-billing');
  assert.match(billing.text(), /Exampleburg, DE · 4 GB. About €10.69/);
  choice = 's3';
  update();
  assert.match(billing.text(), /€7.49.*Storage billed separately/);
  choice = 'none';
  update();
  assert.match(billing.text(), /€7.49.*No backups/);
});

test('DigitalOcean separates the Spaces minimum from the server price', () => {
  const t = setup(null, { backupChoice: () => 'spaces' });
  t.root.find('provider-digitalocean').fire('click');
  typeToken(t, 'do-token');
  t.root.find('cloud-check').fire('click');
  t.handlers.tokenOk({});
  t.handlers.catalog({ part: 1, body: { regions: [{ slug: 'ex', name: 'Example' }] } });
  t.handlers.catalog({ part: 2, body: { sizes: [{ slug: 's-16', memory: 16384, vcpus: 8, price_monthly: 96, regions: ['ex'] }] } });
  assert.ok(t.root.find('cloud-billing').text().includes('From $101.00/month ($96.00 server + $5 Spaces)'));
});
