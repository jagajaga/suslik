// SPDX-License-Identifier: AGPL-3.0-only
import { test } from 'node:test';
import assert from 'node:assert/strict';
import crypto from 'node:crypto';
import { openDb, Store } from '../src/db.js';
import { Auth, totpAt, base32Decode } from '../src/auth.js';
import { Bridge } from '../src/bridge.js';
import { buildServer } from '../src/server.js';
import { loadConfig } from './test-config.js';
import { Graphs, GraphsError, cleanQuery, MAX_NODES } from '../src/graphs.js';
import { FakeOpenClaw } from './fake-openclaw.js';

const SECRET = Buffer.from('12345678901234567890');
const code = () => totpAt(SECRET, Math.floor(Date.now() / 30_000));

/** graph-tools as the gateway sees it: answers per path, every call recorded. */
function upstream (answers = {}) {
  const calls = [];
  const fetchImpl = async (url) => {
    const u = new URL(url);
    calls.push(u.pathname + u.search);
    const a = answers[u.pathname] ?? { status: 200, body: { view: u.pathname.split('/').pop(), nodes: [], edges: [], q: Object.fromEntries(u.searchParams) } };
    if (a instanceof Error) throw a;
    return new Response(JSON.stringify(a.body), { status: a.status, headers: { 'content-type': 'application/json' } });
  };
  return { calls, fetchImpl };
}

async function setup ({ graphs, env = {} } = {}) {
  const config = loadConfig({ ...env, SUSLIK_PACE_MS: '0', SUSLIK_SECRET_KEY: crypto.randomBytes(32).toString('hex') });
  const db = openDb(':memory:');
  const store = new Store(db);
  const auth = new Auth({ db, config });
  auth.setPassword('owner password 123');
  auth.setTotpSecret(SECRET);
  const bridge = new Bridge({ store, oc: new FakeOpenClaw(), config });
  const app = buildServer({ config, auth, bridge, store, graphs });
  const login = async (payload) => {
    const r = await app.inject({ method: 'POST', url: '/api/v1/auth/login', payload });
    assert.equal(r.statusCode, 200, r.body);
    return { authorization: `Bearer ${r.json().token}` };
  };
  const owner = await login({ password: 'owner password 123', totp: code(), deviceName: 'Mac' });
  const t = auth.createTestUser('tester');
  const tester = await login({ username: 'tester', password: t.password, totp: totpAt(base32Decode(t.totpSecret), Math.floor(Date.now() / 30_000)), deviceName: 'X' });
  return { app, owner, tester };
}

test('only the owner gets graphs; other accounts and strangers do not reach graph-tools', async () => {
  const up = upstream();
  const { app, owner, tester } = await setup({ graphs: new Graphs({ url: 'http://graph-tools:8000', fetchImpl: up.fetchImpl }) });
  const r = await app.inject({ url: '/api/v1/graphs/network', headers: owner });
  assert.equal(r.statusCode, 200, r.body);
  assert.equal(r.json().view, 'network');
  for (const url of ['/api/v1/graphs/network', '/api/v1/graphs/person/p_0123456789', '/api/v1/graphs/issues', '/api/v1/graphs/health', '/api/v1/graphs']) {
    assert.equal((await app.inject({ url, headers: tester })).statusCode, 403, url);
    assert.equal((await app.inject({ url })).statusCode, 401, url);
  }
  assert.deepEqual(up.calls, ['/graphs/network']);
  const index = (await app.inject({ url: '/api/v1/graphs', headers: owner })).json();
  assert.equal(index.enabled, true);
  assert.equal(index.maxNodes, MAX_NODES);
  assert.deepEqual(index.views, ['network', 'person', 'path', 'meetings', 'pulse', 'health', 'issues']);
});

test('the graph index says enabled:false while the graph is off on this server', async () => {
  const up = upstream();
  const graphs = new Graphs({ url: 'http://graph-tools:8000', fetchImpl: up.fetchImpl });
  const off = await setup({ graphs, env: { SUSLIK_GRAPH_STATE: 'off-no-openai-key' } });
  assert.equal((await off.app.inject({ url: '/api/v1/graphs', headers: off.owner })).json().enabled, false);
  const on = await setup({ graphs, env: { SUSLIK_GRAPH_STATE: 'on' } });
  assert.equal((await on.app.inject({ url: '/api/v1/graphs', headers: on.owner })).json().enabled, true);
});

test('no app can ask for more than 80 nodes (250 in the circles), nor pass anything graph-tools does not expect', async () => {
  assert.deepEqual(cleanQuery('network', { limit: '5000', evil: '1' }), { limit: '250' });
  assert.deepEqual(cleanQuery('network', { limit: '200' }), { limit: '200' });
  assert.deepEqual(cleanQuery('network', { limit: '-3' }), { limit: '10' });
  assert.deepEqual(cleanQuery('person', { id: 'p_0123456789', limit: '999' }), { id: 'p_0123456789', limit: '80' });
  assert.deepEqual(cleanQuery('path', { to: 'Дядя Гена/M' }), { to: 'Дядя Гена/M' });
  assert.deepEqual(cleanQuery('meetings', { days: '100000' }), { days: '730' });
  assert.deepEqual(cleanQuery('issues', { kind: 'junk_person, duplicate' }), { kind: 'junk_person,duplicate' });
  assert.throws(() => cleanQuery('network', { limit: 'lots' }), (e) => e instanceof GraphsError && e.status === 400);
  assert.throws(() => cleanQuery('path', {}), (e) => e.status === 400);
  assert.throws(() => cleanQuery('person', { id: 'a\nb' }), (e) => e.status === 400);
  assert.throws(() => cleanQuery('issues', { kind: 'secrets' }), (e) => e.status === 400 && e.extra.kinds.includes('duplicate'));
  assert.throws(() => cleanQuery('everything', {}), (e) => e.status === 404);

  const up = upstream();
  const { app, owner } = await setup({ graphs: new Graphs({ url: 'http://g', fetchImpl: up.fetchImpl }) });
  const r = await app.inject({ url: '/api/v1/graphs/person/p_0123456789?limit=500&x=1', headers: owner });
  assert.equal(r.statusCode, 200);
  assert.deepEqual(r.json().q, { id: 'p_0123456789', limit: '80' });
  assert.equal((await app.inject({ url: '/api/v1/graphs/network?limit=abc', headers: owner })).statusCode, 400);
});

test('answers are cached per view and query, served stale while a fresh one loads, errors never cached', async () => {
  let now = 1_000_000;
  const up = upstream();
  const g = new Graphs({ url: 'http://g', fetchImpl: up.fetchImpl, now: () => now });
  const a = await g.get('network', { limit: '60' });
  assert.equal(a.stale, false);
  assert.ok(a.cachedAt);
  await g.get('network', { limit: '60' });
  await g.get('network', { limit: '40' });
  assert.deepEqual(up.calls, ['/graphs/network?limit=60', '/graphs/network?limit=40']);
  now += 11 * 60_000;                                   // past the 10-minute life: stale, refreshed behind
  const stale = await g.get('network', { limit: '60' });
  assert.equal(stale.stale, true);
  await new Promise((r) => setTimeout(r, 0));
  assert.equal(up.calls.length, 3);
  assert.equal((await g.get('network', { limit: '60' })).stale, false);
  now += 2 * 60 * 60_000;                               // far too old: waited for
  assert.equal((await g.get('network', { limit: '60' })).stale, false);
  assert.equal(up.calls.length, 4);
});

test('forget(): after a fix the next request asks graph-tools again, never the old answer', async () => {
  const up = upstream();
  const g = new Graphs({ url: 'http://g', fetchImpl: up.fetchImpl });
  await g.get('issues', {});
  await g.get('issues', {});
  assert.equal(up.calls.length, 1);
  g.forget();
  const fresh = await g.get('issues', {});
  assert.equal(fresh.stale, false);
  assert.equal(up.calls.length, 2);
});

test('graph-tools problems come back as clear errors, with the candidates of an ambiguous name', async () => {
  const up = upstream({
    '/graphs/path': { status: 409, body: { error: "'Илья' matches several people", candidates: [{ id: 'p_1', name: 'Илья' }] } },
    '/graphs/pulse': { status: 500, body: { error: 'boom' } },
    '/graphs/health': new TypeError('fetch failed'),
  });
  const { app, owner } = await setup({ graphs: new Graphs({ url: 'http://g', fetchImpl: up.fetchImpl }) });
  const amb = await app.inject({ url: '/api/v1/graphs/path?to=%D0%98%D0%BB%D1%8C%D1%8F', headers: owner });
  assert.equal(amb.statusCode, 409);
  assert.deepEqual(amb.json().candidates, [{ id: 'p_1', name: 'Илья' }]);
  assert.equal((await app.inject({ url: '/api/v1/graphs/pulse', headers: owner })).statusCode, 502);
  const down = await app.inject({ url: '/api/v1/graphs/health', headers: owner });
  assert.equal(down.statusCode, 503);
  assert.match(down.json().error, /not reachable/);
  // Not cached: the next request asks again.
  await app.inject({ url: '/api/v1/graphs/pulse', headers: owner });
  assert.equal(up.calls.filter((c) => c === '/graphs/pulse').length, 2);
});

test('without GRAPH_TOOLS_URL the section says it is off', async () => {
  const { app, owner } = await setup({ graphs: new Graphs({ url: '' }) });
  assert.equal((await app.inject({ url: '/api/v1/graphs/network', headers: owner })).statusCode, 501);
  assert.equal((await app.inject({ url: '/api/v1/graphs', headers: owner })).json().enabled, false);
});
