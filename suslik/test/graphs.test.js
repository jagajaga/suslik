// SPDX-License-Identifier: AGPL-3.0-only
import { test } from 'node:test';
import assert from 'node:assert/strict';
import crypto from 'node:crypto';
import fs from 'node:fs';
import os from 'node:os';
import path from 'node:path';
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
  now += 23 * 60 * 60_000;                              // still shown within a day, refreshed behind
  assert.equal((await g.get('network', { limit: '60' })).stale, true);
  await new Promise((r) => setTimeout(r, 0));
  assert.equal(up.calls.length, 4);
  now += 24 * 60 * 60_000 + 1;                          // more than a day old: waited for
  assert.equal((await g.get('network', { limit: '60' })).stale, false);
  assert.equal(up.calls.length, 5);
});

test('an answer graph-tools built earlier is as old as its build: stale, asked again, never passed off as new', async () => {
  let now = Date.parse('2026-12-11T12:00:00Z');
  let builtAt = '2026-12-11T11:40:00Z';                 // graph-tools served its 20-minute-old build at once
  const calls = [];
  const fetchImpl = async (url) => {
    calls.push(url);
    return new Response(JSON.stringify({ view: 'health', builtAt }), { status: 200, headers: { 'content-type': 'application/json' } });
  };
  const g = new Graphs({ url: 'http://g', fetchImpl, now: () => now });
  const first = await g.get('health');
  assert.equal(first.cachedAt, '2026-12-11T11:40:00.000Z');
  assert.equal(first.stale, true);
  builtAt = '2026-12-11T12:00:00Z';                     // meanwhile it built a fresh one
  assert.equal((await g.get('health')).stale, true);    // still the old one, asked for again behind it
  await new Promise((r) => setTimeout(r, 0));
  assert.equal(calls.length, 2);
  const next = await g.get('health');
  assert.equal(next.stale, false);
  assert.equal(next.cachedAt, '2026-12-11T12:00:00.000Z');
  builtAt = '2026-12-11T12:05:00Z';                     // a clock ahead of the gateway's never makes it newer than now
  now += 2 * 60_000;
  await g.get('health');
  await new Promise((r) => setTimeout(r, 0));
  assert.equal((await g.get('health')).cachedAt, new Date(now).toISOString());
});

test('the section\'s views survive a restart (cache file); a person\'s ties do not; a broken file is an empty cache', async (t) => {
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), 'suslik-graphs-'));
  t.after(() => fs.rmSync(dir, { recursive: true, force: true }));
  const file = path.join(dir, 'graphs-cache.json');
  let now = 1_000_000;
  const up = upstream();
  const g = new Graphs({ url: 'http://g', fetchImpl: up.fetchImpl, now: () => now, file, saveDelayMs: 5 });
  await g.get('network', { limit: '250' });
  await g.get('pulse', {});
  await g.get('person', { id: 'p_1' });
  await new Promise((r) => setTimeout(r, 30));
  assert.equal(fs.statSync(file).mode & 0o777, 0o600, 'his data: only this service reads it');

  now += 60 * 60_000;                                   // an hour later, a new gateway process
  const up2 = upstream();
  const g2 = new Graphs({ url: 'http://g', fetchImpl: up2.fetchImpl, now: () => now, file, saveDelayMs: 5 });
  const net = await g2.get('network', { limit: '250' });
  assert.equal(net.stale, true, 'served at once from the file, refreshed behind');
  assert.equal(net.cachedAt, new Date(1_000_000).toISOString());
  assert.deepEqual(net.q, { limit: '250' });
  assert.equal((await g2.get('pulse', {})).stale, true);
  await new Promise((r) => setTimeout(r, 0));
  assert.deepEqual(up2.calls.sort(), ['/graphs/network?limit=250', '/graphs/pulse'].sort());
  await g2.get('person', { id: 'p_1' });
  assert.ok(up2.calls.some((c) => c.startsWith('/graphs/person?')), 'not kept: asked again');

  fs.writeFileSync(file, '{not json');
  const g3 = new Graphs({ url: 'http://g', fetchImpl: upstream().fetchImpl, now: () => now, file });
  assert.equal(g3.cache.size, 0);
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
  assert.equal(up.calls.length, 2, 'the rebuild forget started is the one this request waited for');
});

test('forget() builds the kept views again at once, and an answer asked for before the fix is never cached', async () => {
  let release;
  const calls = [];
  let n = 0;
  const fetchImpl = async (url) => {
    const u = new URL(url);
    calls.push(u.pathname + u.search);
    const mine = ++n;
    if (mine === 3) await new Promise((r) => { release = r; }); // the refresh in flight while he fixes something
    return new Response(JSON.stringify({ view: u.pathname.split('/').pop(), n: mine }), { status: 200, headers: { 'content-type': 'application/json' } });
  };
  let now = 1_000_000;
  const g = new Graphs({ url: 'http://g', fetchImpl, now: () => now });
  await g.get('health', {});
  await g.get('person', { id: 'p_1' });
  now += 2 * 60_000;                                    // health is past its minute: refreshed behind (call 3, held)
  assert.equal((await g.get('health', {})).stale, true);
  g.forget();
  await new Promise((r) => setTimeout(r, 0));
  assert.deepEqual(calls.slice(3), ['/graphs/health'], 'rebuilt before anyone asks');
  const after = await g.get('health', {});
  assert.equal(after.n, 4, 'the rebuild, not the refresh asked before the fix');
  release();
  await new Promise((r) => setTimeout(r, 0));
  assert.equal((await g.get('health', {})).n, 4, 'the old refresh did not overwrite it');
  assert.equal(calls.filter((c) => c.startsWith('/graphs/person')).length, 1, "a person's ties are not rebuilt unasked");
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

test('a fact fixed from the review of dates: owner only, checked before graph-tools, every view asked again after', async () => {
  const calls = [];
  const fetchImpl = async (url, init = {}) => {
    const u = new URL(url);
    calls.push(`${init.method || 'GET'} ${u.pathname} ${init.body || ''}`.trim());
    if (u.pathname.startsWith('/graphs/facts/')) {
      const [, , , uuid, action] = u.pathname.split('/');
      if (uuid === 'gone-fact-0001') return new Response(JSON.stringify({ error: 'this fact is not in memory any more' }), { status: 404 });
      return new Response(JSON.stringify({ ok: true, uuid, action }), { status: 200 });
    }
    return new Response(JSON.stringify({ view: 'issues', items: [] }), { status: 200 });
  };
  const graphs = new Graphs({ url: 'http://g', fetchImpl });
  const { app, owner, tester } = await setup({ graphs });
  const post = (url, payload, headers = owner) => app.inject({ method: 'POST', url, payload, headers });
  const id = '0b3e7a52-55f1-4b7e-9d1c-3f0a2d9c1e77';

  await app.inject({ url: '/api/v1/graphs/issues', headers: owner });
  assert.equal((await post(`/api/v1/graphs/facts/${id}/date`, { date: '2021-03-04' })).statusCode, 200);
  assert.ok(calls.includes(`POST /graphs/facts/${id}/date {"date":"2021-03-04"}`), calls.join('\n'));
  // forget(): the issues are asked again, not served from the cache
  await new Promise((r) => setTimeout(r, 0));
  assert.equal(calls.filter((c) => c === 'GET /graphs/issues').length, 2, calls.join('\n'));
  assert.equal((await post(`/api/v1/graphs/facts/${id}/remove`, {})).json().action, 'remove');
  assert.equal((await post(`/api/v1/graphs/facts/${id}/fine`, {})).json().action, 'fine');

  const before = calls.length;
  assert.equal((await post(`/api/v1/graphs/facts/${id}/date`, { date: '4 March' })).statusCode, 400);
  assert.equal((await post(`/api/v1/graphs/facts/${id}/date`, {})).statusCode, 400);
  assert.equal((await post(`/api/v1/graphs/facts/${id}/delete-everything`, {})).statusCode, 400);
  assert.equal((await post('/api/v1/graphs/facts/..%2F..%2Fx/remove', {})).statusCode, 400);
  assert.equal((await post(`/api/v1/graphs/facts/${id}/remove`, {}, tester)).statusCode, 403);
  assert.equal((await app.inject({ method: 'POST', url: `/api/v1/graphs/facts/${id}/remove`, payload: {} })).statusCode, 401);
  assert.equal(calls.length, before, 'nothing refused reaches graph-tools');
  const gone = await post('/api/v1/graphs/facts/gone-fact-0001/remove', {});
  assert.equal(gone.statusCode, 404);
  assert.match(gone.json().error, /not in memory/);
});

test('graph-tools is asked with the circles bearer when the gateway has one (task profiles close its plain routes)', async () => {
  const fs = await import('node:fs');
  const os = await import('node:os');
  const path = await import('node:path');
  const seen = [];
  const fetchImpl = async (url, init = {}) => {
    seen.push(init.headers?.authorization || '');
    return { ok: true, status: 200, json: async () => ({ text: '', ms: 1, nodes: [], edges: [] }) };
  };
  const file = path.join(fs.mkdtempSync(path.join(os.tmpdir(), 'graphs-bearer-')), 'token');
  fs.writeFileSync(file, 'circles-token\n');
  const g = new Graphs({ url: 'http://graph-tools:8000', fetchImpl, bearerFile: file });
  await g.ask('who?', []).catch(() => {});
  await g.fetchView('circles', new URLSearchParams()).catch(() => {});
  await g.factAction('f1', 'fine').catch(() => {});
  assert.ok(seen.length >= 2 && seen.every((h) => h === 'Bearer circles-token'), JSON.stringify(seen));
  const none = new Graphs({ url: 'http://graph-tools:8000', fetchImpl });
  seen.length = 0;
  await none.ask('who?', []).catch(() => {});
  assert.ok(seen.every((h) => h === ''));
});
