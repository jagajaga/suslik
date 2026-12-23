// SPDX-License-Identifier: AGPL-3.0-only
// Circles phases 2 and 3 (src/circles-proxy.js; docs/API.md "Circles: asks, approval, circles, askers"): the owner's
// routes passed to desk-core literally, the bot-listener secret refused on every one, the genesis through
// suslik-connect or circles-setup, and desk-core's events as inbox items of kind `asks` with their own limit and the `asks` push.
// desk-core is a stand-in. Invented names only.
import { test } from 'node:test';
import assert from 'node:assert/strict';
import crypto from 'node:crypto';
import fs from 'node:fs';
import os from 'node:os';
import path from 'node:path';
import { openDb, Store } from '../src/db.js';
import { Auth, totpAt } from '../src/auth.js';
import { Bridge } from '../src/bridge.js';
import { buildServer } from '../src/server.js';
import { ConnectClient } from '../src/connect.js';
import { Inbox } from '../src/inbox.js';
import { apnsMessage } from '../src/push.js';
import { CIRCLES_ROUTES, CirclesDesk, deskEventItem, deskPath, pollDeskEvents, suggestCircles, withPeople } from '../src/circles-proxy.js';
import { Contours } from '../src/contours.js';
import { loadConfig } from './test-config.js';
import { FakeOpenClaw } from './fake-openclaw.js';

const SECRET = Buffer.from('12345678901234567890');

/** desk-core, in memory: records each call and answers with what it got. */
function fakeDesk ({ down = false, strangeBearer = false, events = [], refuseUnsigned = false, state = {}, proposals = null } = {}) {
  const calls = [];
  const fetchImpl = async (url, init) => {
    const u = new URL(url);
    calls.push({ method: init.method, path: u.pathname, query: u.search, auth: init.headers.authorization,
      approver: init.headers['x-approver-key'], body: init.body ? JSON.parse(init.body) : null });
    if (down) throw new TypeError('fetch failed');
    if (strangeBearer) return { status: 401, json: async () => ({ error: 'bearer', code: 'bearer' }) };
    if (u.pathname === '/v1/events') {
      const after = Number(u.searchParams.get('after'));
      const ev = events.filter((e) => e.id > after);
      return { status: 200, json: async () => ({ events: ev, cursor: ev.at(-1)?.id ?? after }) };
    }
    if (u.pathname === '/v1/asks/decisions') return { status: 409, json: async () => ({ error: 'stale', code: 'replay' }) };
    if (proposals && u.pathname === '/v1/trust-circles/proposals') return { status: 200, json: async () => ({ title: 'T', proposals }) };
    if (proposals && u.pathname === '/v1/askers') return { status: 200, json: async () => ({ people: [{ id: 'pe_AAAAAAAA', registry_id: 'p_alex' }] }) };
    if (refuseUnsigned && init.method !== 'GET' && /^\/v1\/(peers|asks\/outgoing)/.test(u.pathname) && !/\/cards\/[^/]+\/dismiss$/.test(u.pathname) &&
        !(init.body && JSON.parse(init.body).signed)) {
      return { status: 400, json: async () => ({ error: 'the body carries the owner\'s envelope as `signed`', code: 'bad_request' }) };
    }
    return { status: 200, json: async () => ({ path: u.pathname, echo: init.body ? JSON.parse(init.body) : null, words: { send: 'Send' },
      ...(u.pathname === '/v1/circles/state' && { genesis_form: 2, ...state }) }) };
  };
  return { fetchImpl, calls };
}

async function setup ({ down = false, strangeBearer = false, connect = null, refuseUnsigned = false, setup: setupService = null, deskState = {}, proposals = null, contours = null } = {}) {
  const tmp = fs.mkdtempSync(path.join(os.tmpdir(), 'suslik-circles-'));
  fs.writeFileSync(path.join(tmp, 'desk.bearer'), 'gw-desk-bearer\n');
  const config = loadConfig({ SUSLIK_PACE_MS: '0', SUSLIK_SECRET_KEY: crypto.randomBytes(32).toString('hex'), SUSLIK_DATA_DIR: tmp });
  const fake = fakeDesk({ down, strangeBearer, refuseUnsigned, state: deskState, proposals });
  const circlesDesk = new CirclesDesk({ url: 'http://desk-core:8790', bearerFile: path.join(tmp, 'desk.bearer'), fetchImpl: fake.fetchImpl, connect, setup: setupService });
  const db = openDb(':memory:');
  const store = new Store(db);
  const auth = new Auth({ db, config });
  auth.setPassword('owner password 123');
  auth.setTotpSecret(SECRET);
  const bridge = new Bridge({ store, oc: new FakeOpenClaw(), config });
  const app = buildServer({ config, auth, bridge, store, circlesDesk, ...(contours && { contours }) });
  const r = await app.inject({ method: 'POST', url: '/api/v1/auth/login', payload: { password: 'owner password 123', totp: totpAt(SECRET, Math.floor(Date.now() / 30_000)) } });
  const h = { authorization: `Bearer ${r.json().token}` };
  const t = auth.createTestUser('t');
  const testToken = auth.issueToken('probe', t.id, { account: 't', method: 'password' }).token;
  return { app, fake, h, testToken, config };
}

const filled = (route) => route.replace(/:([a-z]+)/g, (_, k) => (k === 'key' ? 'cdb9407e1585d2156079ef64dcde0eb1' : 'ak_ABCDEFGHIJKLMNOP'));

test('every owner route reaches desk-core under /v1 with the gateway bearer, bodies unchanged', async () => {
  const { app, fake, h } = await setup();
  for (const [method, route] of CIRCLES_ROUTES) {
    const url = filled(route) + (method === 'get' ? '?state=open' : '');
    const body = method === 'get' ? undefined : { env: { op: 'x' }, leaves: [], sig: 'AA' };
    const r = await app.inject({ method: method.toUpperCase(), url, headers: { ...h, 'x-approver-key': 'k1' }, payload: body });
    if (route === '/api/v1/asks/decisions') {
      assert.equal(r.statusCode, 409, 'desk-core\'s refusal passes through');
      assert.equal(r.json().code, 'replay');
    } else {
      assert.equal(r.statusCode, 200, `${method} ${route}: ${r.body}`);
      assert.equal(r.json().path, filled(route).replace('/api/v1/', '/v1/'));
      if (body) assert.deepEqual(r.json().echo, body);
    }
    const c = fake.calls.at(-1);
    assert.equal(c.auth, 'Bearer gw-desk-bearer');
    assert.equal(c.approver, 'k1');
    assert.equal(c.method, method.toUpperCase());
    if (method === 'get') assert.equal(c.query, '?state=open');
  }
});

test('the bot-listener secret, another account and no token are refused on every app route', async () => {
  const { app, fake, testToken, config } = await setup();
  assert.ok(config.botToken, 'the test config has a bot secret');
  const routes = [...CIRCLES_ROUTES, ['get', '/api/v1/circles/genesis'], ['post', '/api/v1/circles/genesis']];
  for (const [method, route] of routes) {
    for (const [auth, want] of [[`Bearer ${config.botToken}`, 401], [null, 401], [`Bearer ${testToken}`, 403]]) {
      const r = await app.inject({ method: method.toUpperCase(), url: filled(route), headers: auth ? { authorization: auth } : {}, payload: method === 'get' ? undefined : {} });
      assert.equal(r.statusCode, want, `${method} ${route} with ${auth ? auth.slice(0, 12) : 'nothing'}`);
    }
  }
  assert.equal(fake.calls.length, 0, 'nothing reached desk-core');
});

// Phase 4 (Suslik to Suslik): the connected-Susliks routes, written out here so that none can leave CIRCLES_ROUTES, or
// be registered anywhere else, without this failing. The writes that change what can leave carry the owner's envelope
// (CIRCLES.md §14.1), which desk-core verifies; dismissing one of federation's cards is unsigned, like Deny.
const PEER_ROUTES = [
  ['post', '/api/v1/peers/invites', 'signed'],
  ['post', '/api/v1/peers/accept', 'signed'],
  ['get', '/api/v1/peers'],
  ['get', '/api/v1/peers/cards'],
  ['post', '/api/v1/peers/cards/:id/dismiss', 'unsigned'],
  ['post', '/api/v1/peers/rejoin', 'signed'],
  ['post', '/api/v1/peers/rejoin/accept', 'signed'],
  ['post', '/api/v1/peers/revocation', 'signed'],
  ['get', '/api/v1/peers/:fp/safety'],
  ['post', '/api/v1/peers/:fp/verify', 'signed'],
  ['post', '/api/v1/peers/:fp/bind', 'signed'],
  ['post', '/api/v1/peers/:fp/asks', 'signed'],
  ['delete', '/api/v1/peers/:fp', 'signed'],
  ['get', '/api/v1/asks/outgoing'],
];

test('phase 4: every connected-Susliks route is owner only, behind the device token', async () => {
  const listed = CIRCLES_ROUTES.filter(([, r]) => r.startsWith('/api/v1/peers') || r === '/api/v1/asks/outgoing').map(([m, r]) => `${m} ${r}`);
  assert.deepEqual(listed.sort(), PEER_ROUTES.map(([m, r]) => `${m} ${r}`).sort());
  const { app, fake, testToken, config } = await setup();
  for (const [method, route] of PEER_ROUTES) {
    for (const [auth, want] of [[null, 401], ['Bearer not-a-token', 401], [`Bearer ${config.botToken}`, 401], [`Bearer ${testToken}`, 403]]) {
      const r = await app.inject({ method: method.toUpperCase(), url: filled(route), headers: auth ? { authorization: auth } : {}, payload: method === 'get' ? undefined : { signed: { env: { op: 'peer.invite' }, leaves: [], sig: 'AA' } } });
      assert.equal(r.statusCode, want, `${method} ${route} with ${auth ? auth.slice(0, 12) : 'nothing'}`);
    }
  }
  assert.equal(fake.calls.length, 0, 'nothing reached desk-core');
});

test('phase 4: a write without the owner\'s envelope is refused, and the refusal comes back unchanged', async () => {
  const { app, fake, h } = await setup({ refuseUnsigned: true });
  for (const [method, route, kind] of PEER_ROUTES.filter(([m]) => m !== 'get')) {
    const r = await app.inject({ method: method.toUpperCase(), url: filled(route), headers: h, payload: { text: 'Free on Friday?' } });
    const c = fake.calls.at(-1);
    assert.equal(c.method, method.toUpperCase());
    assert.deepEqual(c.body, { text: 'Free on Friday?' }, 'the gateway adds no signature of its own');
    if (kind === 'signed') {
      assert.equal(r.statusCode, 400, `${method} ${route}: ${r.body}`);
      assert.equal(r.json().code, 'bad_request');
    } else {
      assert.equal(r.statusCode, 200, `${method} ${route}`);
    }
  }
});

test('without desk-core every route is a 404; desk-core down is a 503 the apps read from their cache', async () => {
  const off = await (async () => {
    const tmp = fs.mkdtempSync(path.join(os.tmpdir(), 'suslik-circles-off-'));
    const config = loadConfig({ SUSLIK_PACE_MS: '0', SUSLIK_SECRET_KEY: crypto.randomBytes(32).toString('hex'), SUSLIK_DATA_DIR: tmp });
    const db = openDb(':memory:');
    const auth = new Auth({ db, config });
    auth.setPassword('owner password 123');
    auth.setTotpSecret(SECRET);
    const store = new Store(db);
    const app = buildServer({ config, auth, bridge: new Bridge({ store, oc: new FakeOpenClaw(), config }), store });
    const r = await app.inject({ method: 'POST', url: '/api/v1/auth/login', payload: { password: 'owner password 123', totp: totpAt(SECRET, Math.floor(Date.now() / 30_000)) } });
    return { app, h: { authorization: `Bearer ${r.json().token}` } };
  })();
  assert.equal((await off.app.inject({ method: 'GET', url: '/api/v1/asks', headers: off.h })).statusCode, 404);
  // nothing there, and one that refuses the gateway's own bearer: never a 401, which tells an app its sign-in has ended
  for (const way of [{ down: true }, { strangeBearer: true }]) {
    const { app, h } = await setup(way);
    const r = await app.inject({ method: 'GET', url: '/api/v1/asks', headers: h });
    assert.equal(r.statusCode, 503);
    assert.deepEqual(r.json(), { error: 'The front desk is not reachable', code: 'desk_down' });
  }
});

test('a path segment that is not an id never reaches desk-core', () => {
  assert.throws(() => deskPath('/api/v1/asks/:id/undo', { id: '../../keys' }));
  assert.throws(() => deskPath('/api/v1/asks/:id/undo', { id: 'a b' }));
  assert.equal(deskPath('/api/v1/asks/:id/undo', { id: 'ak_ABC' }), '/v1/asks/ak_ABC/undo');
});

test('the genesis goes to suslik-connect\'s circles login, never to desk-core', async () => {
  const seen = [];
  const connect = { client: { call: async (m, p, b) => { seen.push([m, p, b]); return { state: 'waiting', path: 'terminal' }; } } };
  const { app, fake, h } = await setup({ connect });
  let r = await app.inject({ method: 'GET', url: '/api/v1/circles/genesis', headers: h });
  assert.equal(r.json().state, 'waiting');
  r = await app.inject({ method: 'POST', url: '/api/v1/circles/genesis', headers: h, payload: { session: 's', bundle: { v: 1 }, blob: 'AA' } });
  assert.deepEqual(seen, [['GET', '/v1/logins/circles', undefined], ['POST', '/v1/logins/circles', { session: 's', bundle: { v: 1 }, blob: 'AA' }]]);
  assert.equal(fake.calls.length, 0);
});

test('without suslik-connect the genesis goes to circles-setup while a set-up is open, and else desk-core says how it stands', async () => {
  let open = { state: 'waiting', path: 'terminal' };
  const seen = [];
  const limits = {};
  const setupService = { call: async (m, p, b, o) => { seen.push([m, p, b]); limits[m] = o.timeoutMs; if (open instanceof Error) throw open; return open; } };
  const refusal = (code, status, extra = {}) => Object.assign(new Error('words'), { code, status, extra });
  const never = { client: { call: async () => assert.fail('suslik-connect was asked') } };
  const { app, fake, h } = await setup({ setup: setupService, connect: never });
  const ask = async (method, payload) => { const r = await app.inject({ method, url: '/api/v1/circles/genesis', headers: h, payload }); return [r.statusCode, r.json()]; };
  assert.deepEqual(await ask('GET'), [200, open]);
  assert.deepEqual(await ask('POST', { session: 's' }), [200, open]);
  assert.deepEqual(seen, [['GET', '/v1/logins/circles', undefined], ['POST', '/v1/logins/circles', { session: 's' }]]);
  assert.equal(fake.calls.length, 0);
  // its refusals are its own: never turned into "nobody is there"
  open = refusal('clock', 422, { server_time: 5 });
  assert.deepEqual(await ask('POST', {}), [422, { error: 'words', code: 'clock', server_time: 5 }]);
  open = refusal('no_session', 409);
  assert.deepEqual(await ask('POST', {}), [409, { error: 'words', code: 'no_session' }]);
  assert.equal(fake.calls.length, 0);
  // nobody there, and the moment the login has written the anchor before desk-core looked
  open = refusal('connector_unreachable', 502);
  assert.equal((await ask('GET'))[1].state, 'none');
  assert.equal((await ask('GET'))[1].form, 2, 'the form of a genesis this server takes, in this state too');
  assert.deepEqual((await ask('POST', {}))[1].code, 'no_session');
  open = { state: 'done', path: 'terminal', fingerprint: 'ab' };
  assert.deepEqual(await ask('GET'), [200, { ...open, state: 'confirmed' }]);
  assert.deepEqual([...new Set(fake.calls.map((c) => c.method + c.path))], ['GET/v1/circles/state']);
  assert.ok(limits.GET <= 2000 && limits.POST <= 10_000, 'an address that answers nothing never holds the app up');
});

test('the app path through circles-setup: the POST that wrote anchor/ is never refused as set up, and carries the number desk-core reads', async () => {
  const open = { state: 'done', path: 'app', fingerprint: 'ab', short_fingerprint: '11111 11111 11111 11111' };
  const setupService = { call: async () => open };
  const ask = async (app, h, method) => {
    const r = await app.inject({ method, url: '/api/v1/circles/genesis', headers: h, payload: method === 'POST' ? {} : undefined });
    return [r.statusCode, r.json()];
  };
  let { app, h } = await setup({ setup: setupService });                            // desk-core has not looked yet
  assert.deepEqual(await ask(app, h, 'POST'), [200, { ...open, state: 'confirmed' }]);
  const read = { genesis: 'done', fingerprint: 'cd', short_fingerprint: '22222 22222 22222 22222' };
  ({ app, h } = await setup({ setup: setupService, deskState: read }));
  for (const method of ['POST', 'GET']) {
    // the genesis desk-core verifies is the one the app compares its own with: a foreign one fails there, loudly
    assert.deepEqual(await ask(app, h, method), [200, { ...open, fingerprint: read.fingerprint, short_fingerprint: read.short_fingerprint }]);
  }
  // circles-setup has ended (set up): a late bundle hears the number that is there
  ({ app, h } = await setup({ setup: { call: async () => { throw Object.assign(new Error('gone'), { code: 'connector_unreachable' }); } }, deskState: read }));
  const [status, body] = await ask(app, h, 'POST');
  assert.equal(status, 409);
  assert.deepEqual({ ...body, error: undefined }, { error: undefined, code: 'anchored', fingerprint: read.fingerprint, short_fingerprint: read.short_fingerprint });
});

test('a genesis refused for its clock keeps the server\'s time, which the app makes the bundle again at', async () => {
  const connect = { client: new ConnectClient({ url: 'http://connect', tokenFile: '/nonexistent', fetchImpl: async () => new Response(
    JSON.stringify({ error: 'The clock is wrong.', code: 'clock', server_time: 1795620000000 }), { status: 422, headers: { 'content-type': 'application/json' } }) }) };
  const { app, h } = await setup({ connect });
  const r = await app.inject({ method: 'POST', url: '/api/v1/circles/genesis', headers: h, payload: { bundle: { v: 1 }, blob: 'AA' } });
  assert.equal(r.statusCode, 422);
  assert.deepEqual(r.json(), { error: 'The clock is wrong.', code: 'clock', server_time: 1795620000000 });
});

test('a refused second set-up keeps the number that is there, through the real ConnectClient: suslik-connect and circles-enrol', async () => {
  const body = { error: 'circles is already set up on this server', code: 'anchored', fingerprint: 'ab'.repeat(32),
    short_fingerprint: '12345 67890 12345 67890' };
  const answering = (b) => new ConnectClient({ url: 'http://connect', tokenFile: '/nonexistent', fetchImpl: async () => new Response(
    JSON.stringify(b), { status: 409, headers: { 'content-type': 'application/json' } }) });
  const post = async (opts) => {
    const { app, h } = await setup(opts);
    const r = await app.inject({ method: 'POST', url: '/api/v1/circles/genesis', headers: h, payload: { bundle: { v: 1 }, blob: 'AA' } });
    return [r.statusCode, r.json()];
  };
  assert.deepEqual(await post({ connect: { client: answering(body) } }), [409, body], 'suslik-connect');
  assert.deepEqual(await post({ setup: answering(body) }), [409, body], 'circles-enrol, on an experimental instance');
  // a number of another form, and anything else in the refusal, stays behind
  const odd = { ...body, fingerprint: 'AB'.repeat(32), short_fingerprint: '1234 567890 12345 67890', other: 'x' };
  assert.deepEqual(await post({ connect: { client: answering(odd) } }), [409, { error: body.error, code: 'anchored' }]);
  assert.deepEqual(await post({ connect: { client: answering({ ...body, fingerprint: 'ab'.repeat(33) }) } }),
    [409, { ...body, fingerprint: undefined }].map((x) => JSON.parse(JSON.stringify(x))));
});

test('desk-core\'s events become inbox items of kind asks: no question text, suslik://asks, their own limit', async () => {
  const inbox = new Inbox({ db: openDb(':memory:'), limits: { minute: 2, hour: 5 }, asksLimits: { minute: 3, hour: 10 } });
  for (let i = 0; i < 2; i++) inbox.create(1, { title: `bot ${i}` });
  assert.throws(() => inbox.create(1, { title: 'bot again' }), /too many/);
  // the bot's notifications filled their count; asks still get through, and count on their own
  for (let i = 0; i < 3; i++) assert.equal(inbox.create(1, deskEventItem({ id: i + 1, kind: 'digest', dedupe: `digest:${i}` })).created, true);
  assert.throws(() => inbox.create(1, deskEventItem({ id: 9, kind: 'urgent', dedupe: 'urgent:x' })), /too many/);
  const it = deskEventItem({ id: 4, kind: 'security', dedupe: 'probe:pe_A:1' });
  assert.deepEqual(Object.keys(it).sort(), ['dedupeKey', 'kind', 'priority', 'target', 'title']);
  assert.equal(it.target, 'suslik://asks');
  assert.equal(it.priority, 'high');
  assert.equal(deskEventItem({ id: 5, kind: 'anything else' }).title, deskEventItem({ id: 6, kind: 'digest' }).title);
  // the same digest twice is one item
  const again = new Inbox({ db: openDb(':memory:') });
  assert.equal(again.create(1, deskEventItem({ id: 1, kind: 'digest', dedupe: 'digest:1' })).created, true);
  assert.equal(again.create(1, deskEventItem({ id: 1, kind: 'digest', dedupe: 'digest:1' })).created, false);
});

test('the asks push is an alert with fixed words on Apple, and opens Asks', () => {
  const m = apnsMessage({ kind: 'asks', id: 'n1' });
  assert.equal(m.pushType, 'alert');
  assert.equal(m.payload.aps.alert.body, 'Someone asked your Suslik');
  assert.equal(m.payload.kind, 'asks');
  assert.equal(apnsMessage({ kind: 'inbox', id: 'n1' }).pushType, 'background');
});

test('the long poll walks desk-core\'s cursor and hands each event over once', async () => {
  const events = [{ id: 1, kind: 'digest', dedupe: 'd1' }, { id: 2, kind: 'urgent', dedupe: 'u2' }];
  const fake = fakeDesk({ events });
  const tmp = fs.mkdtempSync(path.join(os.tmpdir(), 'suslik-poll-'));
  fs.writeFileSync(path.join(tmp, 'b'), 'x\n');
  const desk = new CirclesDesk({ url: 'http://desk-core:8790', bearerFile: path.join(tmp, 'b'), fetchImpl: fake.fetchImpl });
  const got = [];
  let saved = 0;
  const stop = pollDeskEvents(desk, { notify: async (e) => got.push(e.id), store: { get: () => saved, set: (v) => { saved = v; } }, waitS: 0 });
  await new Promise((r) => setTimeout(r, 50));
  stop();
  assert.deepEqual(got, [1, 2]);
  assert.equal(saved, 2);
  assert.ok(fake.calls.every((c) => c.path === '/v1/events'));
});

// ── "Put Nina in Friends and family?": the one field this gateway fills (suggestCircles) ──────────────────────────

const ASKS = () => ({
  cards: [], words: { 'first.reason.weekly': 'Suggested because you message {person} every week.',
    'first.reason.messaged': 'Suggested because you have messaged {person} before.' },
  registry_circles: { family_friends: 'tc_FRIENDSAA', known: 'tc_KNOWNAAA' },
  first_asks: [
    { person: 'pe_NINAAAAA', registry_id: 'p_nina', asks: ['ak_ABCDEFGHIJKLMNOP'], suggested: null },
    { person: 'pe_OLEGAAAA', registry_id: 'p_oleg', asks: ['ak_BBCDEFGHIJKLMNOP'], suggested: null },
    { person: 'pe_PEERAAAA', registry_id: null, asks: ['ak_CBCDEFGHIJKLMNOP'], suggested: null },
  ],
});

test('a first-time asker gets the circle graph-tools reads, with its reason, and only a circle desk-core names', async () => {
  const asked = [];
  const contact = async (ids) => {
    asked.push(ids);
    return { p_nina: { circle: 'family_friends', reason: 'weekly' }, p_oleg: { circle: 'work', reason: 'messaged' } };
  };
  const out = await suggestCircles(ASKS(), contact);
  assert.deepEqual(asked, [['p_nina', 'p_oleg']]);                       // registry ids only, each once
  assert.deepEqual(out.first_asks[0].suggested, { circle: 'tc_FRIENDSAA', kind: 'family_friends', reason: 'weekly',
    line: 'Suggested because you message {person} every week.' });
  assert.equal(out.first_asks[1].suggested, null);                       // no circle of his is "Work": none
  assert.equal(out.first_asks[2].suggested, null);
});

test('no reason, no suggestion: a reason without words, an odd answer, graph-tools down or slow', async () => {
  for (const people of [
    { p_nina: { circle: 'family_friends', reason: 'daily' } },           // a reason with no words: never shown bare
    { p_nina: { circle: 'family_friends' } },
    { p_nina: 'family_friends' },
    { __proto__: { p_nina: { circle: 'family_friends', reason: 'weekly' } } },   // not its own: nothing
    null,
  ]) {
    const out = await suggestCircles(ASKS(), async () => people);
    assert.deepEqual(out.first_asks.map((x) => x.suggested), [null, null, null], JSON.stringify(people));
  }
  const thrown = await suggestCircles(ASKS(), async () => { throw new Error('down'); });
  assert.deepEqual(thrown.first_asks.map((x) => x.suggested), [null, null, null]);
  const none = await suggestCircles({ ...ASKS(), registry_circles: { __proto__: { family_friends: 'tc_X' } } },
    async () => ({ p_nina: { circle: 'family_friends', reason: 'weekly' } }));
  assert.equal(none.first_asks[0].suggested, null);
  let called = false;
  await suggestCircles({ cards: [], first_asks: [] }, async () => { called = true; return {}; });
  assert.equal(called, false);                                           // nobody to ask about: graph-tools is not asked
});

test('GET /api/v1/asks comes back with the suggestion filled from graph-tools; every other route stays literal', async () => {
  const tmp = fs.mkdtempSync(path.join(os.tmpdir(), 'suslik-circles-'));
  fs.writeFileSync(path.join(tmp, 'desk.bearer'), 'gw-desk-bearer\n');
  fs.writeFileSync(path.join(tmp, 'circles.bearer'), 'gw-circles-bearer\n');
  const config = loadConfig({ SUSLIK_PACE_MS: '0', SUSLIK_SECRET_KEY: crypto.randomBytes(32).toString('hex'), SUSLIK_DATA_DIR: tmp });
  const toTools = [];
  const contours = new Contours({ dir: '', graphTools: 'http://graph-tools:8000', bearerFile: path.join(tmp, 'circles.bearer'),
    fetchImpl: async (url, init) => {
      toTools.push({ url, auth: init.headers.authorization, body: JSON.parse(init.body) });
      return { ok: true, status: 200, json: async () => ({ people: { p_nina: { circle: 'family_friends', reason: 'weekly' } } }) };
    } });
  const circlesDesk = new CirclesDesk({ url: 'http://desk-core:8790', bearerFile: path.join(tmp, 'desk.bearer'),
    fetchImpl: async (url) => ({ status: 200, json: async () => (new URL(url).pathname === '/v1/asks' ? ASKS() : { path: new URL(url).pathname }) }) });
  const db = openDb(':memory:');
  const store = new Store(db);
  const auth = new Auth({ db, config });
  auth.setPassword('owner password 123');
  auth.setTotpSecret(SECRET);
  const app = buildServer({ config, auth, bridge: new Bridge({ store, oc: new FakeOpenClaw(), config }), store, circlesDesk, contours });
  const login = await app.inject({ method: 'POST', url: '/api/v1/auth/login', payload: { password: 'owner password 123', totp: totpAt(SECRET, Math.floor(Date.now() / 30_000)) } });
  const h = { authorization: `Bearer ${login.json().token}` };
  const r = await app.inject({ method: 'GET', url: '/api/v1/asks?state=open', headers: h });
  assert.equal(r.statusCode, 200, r.body);
  assert.equal(r.json().first_asks[0].suggested.circle, 'tc_FRIENDSAA');
  assert.deepEqual(toTools, [{ url: 'http://graph-tools:8000/circles/contact', auth: 'Bearer gw-circles-bearer', body: { ids: ['p_nina', 'p_oleg'] } }]);
  const other = await app.inject({ method: 'GET', url: '/api/v1/asks/digest', headers: h });
  assert.equal(other.statusCode, 200);
  assert.equal(toTools.length, 1);                                       // no other route asks graph-tools
});

test('a proposed circle suggests only people desk-core has, by the registry ids on its part\'s facts', async () => {
  const proposals = [{ id: 'pp_ct_job1', part: 'ct_job1' }, { id: 'pp_ct_rowing', part: 'ct_rowing' }];
  const asked = [];
  const desk = {
    log: () => {},
    call: async (method, p) => {
      asked.push(`${method} ${p}`);
      return { status: 200, body: { people: [{ id: 'pe_AAAAAAAA', registry_id: 'p_alex' }, { id: 'pe_BBBBBBBB', registry_id: null }] } };
    },
  };
  const contours = {
    url: 'http://graph-tools',
    tools: async (method, route, body) => {
      asked.push(`${method} ${route} ${body.parts.join(',')}`);
      return { people: { ct_job1: [{ person_id: 'p_alex', facts: 4 }, { person_id: 'p_stranger', facts: 9 }], ct_rowing: [] } };
    },
  };
  const got = await withPeople({ title: 'T', proposals }, desk, contours);
  assert.deepEqual(asked, ['POST /circles/part-people ct_job1,ct_rowing', 'GET /v1/askers']);
  assert.equal(got.people_known, true);
  assert.deepEqual(got.proposals.map((p) => p.people), [
    [{ id: 'pe_AAAAAAAA', facts: 4, why: { key: 'proposal.people.why', part: 'ct_job1' } }], []]);
  // graph-tools down, or no graph-tools: no people, and the app is told it does not know
  const down = await withPeople({ proposals }, desk, { url: 'x', tools: async () => { throw new Error('down'); } });
  assert.equal(down.people_known, false);
  assert.deepEqual(down.proposals.map((p) => p.people), [[], []]);
  assert.equal((await withPeople({ proposals }, desk, { url: '' })).people_known, false);
  const other = { path: '/v1/trust-circles/proposals' };
  assert.equal(await withPeople(other, desk, contours), other, 'an answer without proposals passes unchanged');
});

test('the app\'s proposed circles come with the people graph-tools and desk-core both know', async () => {
  const contours = {
    enabled: false, url: 'http://graph-tools',
    tools: async () => ({ people: { ct_job1: [{ person_id: 'p_alex', facts: 3 }, { person_id: 'p_stranger', facts: 5 }] } }),
  };
  const { app, h } = await setup({ proposals: [{ id: 'pp_ct_job1', part: 'ct_job1' }], contours });
  const r = await app.inject({ method: 'GET', url: '/api/v1/trust-circles/proposals', headers: h });
  assert.equal(r.statusCode, 200, r.body);
  assert.deepEqual(r.json(), { title: 'T', people_known: true, proposals: [{ id: 'pp_ct_job1', part: 'ct_job1',
    people: [{ id: 'pe_AAAAAAAA', facts: 3, why: { key: 'proposal.people.why', part: 'ct_job1' } }] }] });
});

test('a part\'s facts and the parts\' counts come from graph-tools, through the owner\'s circles routes', async () => {
  const tmp = fs.mkdtempSync(path.join(os.tmpdir(), 'suslik-circles-'));
  fs.writeFileSync(path.join(tmp, 'desk.bearer'), 'gw-desk-bearer\n');
  fs.writeFileSync(path.join(tmp, 'circles.bearer'), 'gw-circles-bearer\n');
  const config = loadConfig({ SUSLIK_PACE_MS: '0', SUSLIK_SECRET_KEY: crypto.randomBytes(32).toString('hex'), SUSLIK_DATA_DIR: tmp });
  const toTools = [];
  const page = { items: [{ ref: 'edge:u1', text: 'Alex plays tennis on Sundays', at: 1800000000, private: false }], more: true, cursor: '1800000000:u1', total: 3 };
  let toolsDown = false;
  const contours = new Contours({ dir: '', graphTools: 'http://graph-tools:8000', bearerFile: path.join(tmp, 'circles.bearer'),
    fetchImpl: async (url, init) => {
      toTools.push({ url, method: init.method, auth: init.headers.authorization });
      if (toolsDown) throw new TypeError('fetch failed');
      const u = new URL(url);
      if (u.pathname === '/circles/part-counts') return { ok: true, status: 200, json: async () => ({ parts_count: { ct_tennis: 3 } }) };
      if (u.pathname === '/circles/part-facts/ct_gone') return { ok: false, status: 404, json: async () => ({ error: 'no such part' }) };
      return { ok: true, status: 200, json: async () => page };
    } });
  const circlesDesk = new CirclesDesk({ url: 'http://desk-core:8790', bearerFile: path.join(tmp, 'desk.bearer'),
    fetchImpl: async (url) => ({ status: 200, json: async () => ({ path: new URL(url).pathname, circles: [] }) }) });
  const db = openDb(':memory:');
  const store = new Store(db);
  const auth = new Auth({ db, config });
  auth.setPassword('owner password 123');
  auth.setTotpSecret(SECRET);
  const app = buildServer({ config, auth, bridge: new Bridge({ store, oc: new FakeOpenClaw(), config }), store, circlesDesk, contours });
  const login = await app.inject({ method: 'POST', url: '/api/v1/auth/login', payload: { password: 'owner password 123', totp: totpAt(SECRET, Math.floor(Date.now() / 30_000)) } });
  const h = { authorization: `Bearer ${login.json().token}` };
  const circles = await app.inject({ method: 'GET', url: '/api/v1/trust-circles', headers: h });
  assert.equal(circles.statusCode, 200, circles.body);
  assert.deepEqual(circles.json(), { path: '/v1/trust-circles', circles: [], parts_count: { ct_tennis: 3 } });
  const facts = await app.inject({ method: 'GET', url: '/api/v1/circles/parts/ct_tennis/facts?cursor=1800000000%3Au0&limit=2', headers: h });
  assert.equal(facts.statusCode, 200, facts.body);
  assert.deepEqual(facts.json(), page);
  assert.deepEqual(toTools.slice(-1), [{ url: 'http://graph-tools:8000/circles/part-facts/ct_tennis?cursor=1800000000%3Au0&limit=2',
    method: 'GET', auth: 'Bearer gw-circles-bearer' }]);
  const n = toTools.length;
  assert.equal((await app.inject({ method: 'GET', url: '/api/v1/circles/parts/ct_tennis/facts?limit=500', headers: h })).statusCode, 400);
  assert.equal(toTools.length, n);                                       // refused before graph-tools is asked
  assert.equal((await app.inject({ method: 'GET', url: '/api/v1/circles/parts/ct_gone/facts', headers: h })).statusCode, 404);
  assert.equal((await app.inject({ method: 'GET', url: '/api/v1/circles/parts/ct_tennis/facts' })).statusCode, 401);
  // graph-tools down: the circles still come, with no counts; the facts say memory cannot be reached
  toolsDown = true;
  assert.deepEqual((await app.inject({ method: 'GET', url: '/api/v1/trust-circles', headers: h })).json().parts_count, {});
  assert.equal((await app.inject({ method: 'GET', url: '/api/v1/circles/parts/ct_tennis/facts', headers: h })).statusCode, 503);
});
