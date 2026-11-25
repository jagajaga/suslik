// SPDX-License-Identifier: AGPL-3.0-only
import test from 'node:test';
import assert from 'node:assert/strict';
import {createClient, MARKER_KEY_NAME, NotTestProject} from '../lib/hcloud.mjs';
import {RUN_LABEL, CLEANUP_BUDGET_MS, selectDoomed, cleanup, dropRef, dropReleases} from '../lib/cleanup.mjs';
import {main} from '../bin/cleanup.mjs';

const NOW = new Date('2026-11-24T12:00:00Z');
const STARTED = new Date('2026-11-24T10:00:00Z');
const iso = (minutesBeforeNow) => new Date(NOW.getTime() - minutesBeforeNow * 60000).toISOString();
const none = () => ({servers: [], ssh_keys: [], firewalls: [], primary_ips: [], volumes: []});
const KINDS = ['servers', 'ssh_keys', 'firewalls', 'primary_ips', 'volumes'];

test('cleanup selects labelled servers of this run only', () => {
  const r = none();
  r.servers = [
    {id: 1, created: iso(600), labels: {[RUN_LABEL]: 'mine'}},
    {id: 2, created: iso(600), labels: {[RUN_LABEL]: 'other'}},
  ];
  assert.deepEqual(selectDoomed(r, {runId: 'mine', runStartedAt: STARTED, now: NOW}).servers, [1]);
});

test('cleanup selects unlabelled servers created after the run started', () => {
  const r = none();
  r.servers = [{id: 1, created: iso(100), labels: {suslik: 'setup'}}, {id: 2, created: new Date(STARTED.getTime() - 60000).toISOString(), labels: {}}];
  assert.deepEqual(selectDoomed(r, {runId: 'mine', runStartedAt: STARTED, now: NOW}).servers, [1, 2]);
});

test('cleanup keeps unlabelled servers created before the run started', () => {
  const r = none();
  r.servers = [{id: 1, created: new Date(STARTED.getTime() - 61000).toISOString(), labels: {}}];
  assert.deepEqual(selectDoomed(r, {runId: 'mine', runStartedAt: STARTED, now: NOW}).servers, []);
});

test('another run\'s resource created inside the window is kept', () => {
  const r = none();
  r.servers = [{id: 1, created: iso(10), labels: {[RUN_LABEL]: 'other'}}];
  assert.deepEqual(selectDoomed(r, {runId: 'mine', runStartedAt: STARTED, now: NOW}).servers, []);
});

test('sweep selects anything older than 3 h, any label', () => {
  const r = none();
  r.servers = [{id: 1, created: iso(181), labels: {}}, {id: 2, created: iso(179), labels: {}}, {id: 3, created: iso(500), labels: {[RUN_LABEL]: 'x'}}];
  r.volumes = [{id: 9, created: iso(500), labels: {}}];
  const d = selectDoomed(r, {sweepAgeHours: 3, now: NOW});
  assert.deepEqual(d.servers, [1, 3]);
  assert.deepEqual(d.volumes, [9]);
});

test('the marker key is never selected', () => {
  const r = none();
  r.ssh_keys = [{id: 1, name: MARKER_KEY_NAME, created: iso(5000), labels: {[RUN_LABEL]: 'mine'}}, {id: 2, name: 'k', created: iso(5000), labels: {}}];
  assert.deepEqual(selectDoomed(r, {sweepAgeHours: 3, now: NOW}).ssh_keys, [2]);
  assert.deepEqual(selectDoomed(r, {runId: 'mine', runStartedAt: STARTED, now: NOW}).ssh_keys, []);
});

// A stateful fake of the Hetzner API. opts.locked[id] = n makes DELETE of that id answer 423 n times,
// opts.throttled[id] = n answer 429 n times; opts.stuck = server ids that never disappear;
// opts.onDelete(state, id) runs after each successful DELETE; opts.echoToken answers every request
// 401 with the bearer token in the message (as a careless proxy would).
// opts.refused = ids whose DELETE answers 422 (not worth a retry); opts.autoGone[id] = n removes that
// resource by itself after n more listings of its kind (a server's own primary IP, auto_delete).
function fakeHetzner({marker = true, resources = none(), locked = {}, throttled = {}, stuck = [], onDelete, echoToken = false, refused = [], autoGone = {}} = {}) {
  const state = {log: [], resources: structuredClone(resources), locked: {...locked}, throttled: {...throttled}, gone: new Set(), autoGone: {...autoGone}};
  if (marker) state.resources.ssh_keys.push({id: 999, name: MARKER_KEY_NAME, created: iso(9000), labels: {}});
  const json = (status, body) => new Response(JSON.stringify(body), {status});
  state.fetch = async (url, init = {}) => {
    const u = new URL(url);
    const path = u.pathname.replace(/^\/v1/, '');
    const method = init.method ?? 'GET';
    state.log.push(`${method} ${path}${u.search}`);
    if (echoToken) return json(401, {error: {code: 'unauthorized', message: `invalid token: ${init.headers?.Authorization}`}});
    const m = path.match(/^\/(\w+)(?:\/(\d+))?$/);
    const kind = m[1];
    const id = m[2] && Number(m[2]);
    if (method === 'GET' && !id) {
      for (const [gid, n] of Object.entries(state.autoGone)) {
        if (!state.resources[kind].some((x) => x.id === Number(gid))) continue;
        if (n <= 0) state.resources[kind] = state.resources[kind].filter((x) => x.id !== Number(gid));
        else state.autoGone[gid] = n - 1;
      }
      let items = state.resources[kind];
      const name = u.searchParams.get('name');
      if (name) items = items.filter((x) => x.name === name);
      return json(200, {[kind]: items, meta: {pagination: {next_page: null}}});
    }
    if (method === 'GET') {
      const there = state.resources[kind].find((x) => x.id === id);
      return there ? json(200, {server: there}) : json(404, {error: {code: 'not_found', message: 'gone'}});
    }
    if (method === 'DELETE') {
      if (refused.includes(id)) return json(422, {error: {code: 'unprocessable', message: 'not now'}});
      if (state.locked[id] > 0) {
        state.locked[id]--;
        return json(423, {error: {code: 'locked', message: 'locked'}});
      }
      if (state.throttled[id] > 0) {
        state.throttled[id]--;
        return json(429, {error: {code: 'rate_limit_exceeded', message: 'slow down'}});
      }
      if (!stuck.includes(id)) state.resources[kind] = state.resources[kind].filter((x) => x.id !== id);
      onDelete?.(state, kind, id);
      return json(200, {});
    }
    return json(405, {});
  };
  return state;
}

const fast = {sleep: async () => {}};
const client = (fake) => createClient({token: 't', fetch: fake.fetch});
const withRun = (n, kind = 'servers') => ({...none(), [kind]: Array.from({length: n}, (_, i) => ({id: i + 1, name: `r${i + 1}`, created: iso(30), labels: {[RUN_LABEL]: 'r'}}))});
const deletes = (fake) => fake.log.filter((l) => l.startsWith('DELETE'));

test('cleanup never runs without the marker', async () => {
  const fake = fakeHetzner({marker: false, resources: withRun(1)});
  await assert.rejects(cleanup(client(fake), {runId: 'r', runStartedAt: STARTED, now: NOW, ...fast}), NotTestProject);
  assert.equal(deletes(fake).length, 0);
});

test('a locked server is retried until deleted', async () => {
  const fake = fakeHetzner({resources: withRun(1), locked: {1: 2}});
  const sleeps = [];
  const res = await cleanup(client(fake), {runId: 'r', runStartedAt: STARTED, now: NOW, sleep: async (ms) => sleeps.push(ms)});
  assert.deepEqual(res.deleted.servers, [1]);
  assert.deepEqual(res.failed.servers, []);
  assert.equal(deletes(fake).length, 3);
  assert.deepEqual(sleeps.slice(0, 2), [6000, 6000]);
});

test('a resource that stays locked is reported failed after 10 retries in each of the 3 passes', async () => {
  const fake = fakeHetzner({resources: withRun(1), locked: {1: 99}});
  const res = await cleanup(client(fake), {runId: 'r', runStartedAt: STARTED, now: NOW, ...fast});
  assert.deepEqual(res.failed.servers, [1]);
  assert.equal(deletes(fake).length, 33);
});

test('a rate-limited delete (429) is retried until deleted', async () => {
  const fake = fakeHetzner({resources: withRun(1), throttled: {1: 3}});
  const res = await cleanup(client(fake), {runId: 'r', runStartedAt: STARTED, now: NOW, ...fast});
  assert.deepEqual(res.deleted.servers, [1]);
  assert.deepEqual(res.failed.servers, []);
  assert.equal(deletes(fake).length, 4);
});

test('every server delete goes out before the first poll', async () => {
  const fake = fakeHetzner({resources: withRun(3)});
  const res = await cleanup(client(fake), {runId: 'r', runStartedAt: STARTED, now: NOW, ...fast});
  assert.deepEqual(res.deleted.servers.sort(), [1, 2, 3]);
  const lastDelete = fake.log.findLastIndex((l) => l.startsWith('DELETE /servers/'));
  const firstPoll = fake.log.findIndex((l) => /^GET \/servers\/\d+$/.test(l));
  assert.ok(lastDelete < firstPoll, fake.log.join('\n'));
});

test('a server created while cleanup was listing is deleted by a second pass', async () => {
  let spawned = false;
  const onDelete = (state, kind) => {
    if (kind !== 'servers' || spawned) return;
    spawned = true;
    state.resources.servers.push({id: 50, name: 'late', created: iso(1), labels: {[RUN_LABEL]: 'r'}});
  };
  const fake = fakeHetzner({resources: withRun(1), onDelete});
  const res = await cleanup(client(fake), {runId: 'r', runStartedAt: STARTED, now: NOW, ...fast});
  assert.deepEqual(res.deleted.servers.sort((a, b) => a - b), [1, 50]);
  assert.deepEqual(res.remaining.servers, []);
  assert.ok(!fake.resources.servers.length);
});

test('the list and delete pass repeats at most 3 times', async () => {
  let next = 100;
  const onDelete = (state, kind) => {
    if (kind === 'servers') state.resources.servers.push({id: next++, name: 'again', created: iso(1), labels: {[RUN_LABEL]: 'r'}});
  };
  const fake = fakeHetzner({resources: withRun(1), onDelete});
  const res = await cleanup(client(fake), {runId: 'r', runStartedAt: STARTED, now: NOW, ...fast});
  assert.equal(deletes(fake).length, 3);
  assert.equal(res.remaining.servers.length, 1);
});

test('servers are confirmed gone before keys and firewalls go', async () => {
  const resources = {...withRun(1), ssh_keys: [{id: 5, name: 'k', created: iso(30), labels: {[RUN_LABEL]: 'r'}}], firewalls: [{id: 6, created: iso(30), labels: {[RUN_LABEL]: 'r'}}]};
  const fake = fakeHetzner({resources});
  const res = await cleanup(client(fake), {runId: 'r', runStartedAt: STARTED, now: NOW, ...fast});
  const log = fake.log;
  const serverGone = log.indexOf('GET /servers/1');
  assert.ok(serverGone > log.indexOf('DELETE /servers/1'));
  assert.ok(log.indexOf('DELETE /ssh_keys/5') > serverGone);
  assert.ok(log.indexOf('DELETE /firewalls/6') > serverGone);
  assert.deepEqual(res.deleted.ssh_keys, [5]);
  assert.ok(fake.resources.ssh_keys.some((k) => k.name === MARKER_KEY_NAME));
});

test('a server that never goes away is reported failed and its keys are kept', async () => {
  const resources = {...withRun(1), ssh_keys: [{id: 5, name: 'k', created: iso(30), labels: {[RUN_LABEL]: 'r'}}]};
  const fake = fakeHetzner({resources, stuck: [1]});
  const polls = [];
  const res = await cleanup(client(fake), {runId: 'r', runStartedAt: STARTED, now: NOW, sleep: async (ms) => polls.push(ms)});
  assert.deepEqual(res.failed.servers, [1]);
  assert.ok(polls.filter((ms) => ms === 5000).length >= 59);
  assert.ok(res.remaining.servers.includes(1));
});

test('an already-gone resource (404 on delete) counts as deleted', async () => {
  const fake = fakeHetzner({resources: withRun(1, 'volumes')});
  const origFetch = fake.fetch;
  fake.fetch = async (url, init) => (init?.method === 'DELETE' ? new Response(JSON.stringify({error: {code: 'not_found', message: 'x'}}), {status: 404}) : origFetch(url, init));
  const res = await cleanup(client(fake), {runId: 'r', runStartedAt: STARTED, now: NOW, ...fast});
  assert.deepEqual(res.deleted.volumes, [1]);
});

// A pathological project: servers go at once, but every key, firewall, IP and volume stays locked.
// Unbounded, that is 10 retries x 6 s per resource, one after another, in each of 3 passes (an hour
// for these 60); the whole cleanup has to fit its budget instead, and report what is left.
test('a cleanup that cannot finish stops inside its budget and reports what is left', async () => {
  const resources = none();
  let id = 1;
  for (const kind of KINDS) {
    const n = kind === 'servers' ? 3 : 15;
    for (let i = 0; i < n; i++) resources[kind].push({id: id++, name: `r${id}`, created: iso(30), labels: {[RUN_LABEL]: 'r'}});
  }
  const locked = Object.fromEntries(KINDS.filter((k) => k !== 'servers').flatMap((k) => resources[k].map((r) => [r.id, 1e9])));
  const fake = fakeHetzner({resources, locked});
  let t = 0;
  const sleeps = [];
  const res = await cleanup(client(fake), {runId: 'r', runStartedAt: STARTED, now: NOW, clock: () => t, sleep: async (ms) => { sleeps.push(ms); t += ms; }});
  assert.ok(t <= CLEANUP_BUDGET_MS, `slept ${t} ms, over the ${CLEANUP_BUDGET_MS} ms budget`);
  assert.ok(t >= CLEANUP_BUDGET_MS - 6000, `gave up early, after ${t} ms`);
  assert.deepEqual(res.deleted.servers.sort((a, b) => a - b), [1, 2, 3]);
  assert.equal(res.failed.firewalls.length, 15);
  assert.equal(res.failed.volumes.length, 15);
  assert.equal(res.remaining.firewalls.length, 15);
  assert.ok(fake.log.at(-1).startsWith('GET /volumes'), 'the last word is a fresh list of what is left');
});

test('the budget also bounds the polls for a server that never goes away', async () => {
  const fake = fakeHetzner({resources: withRun(1), stuck: [1]});
  let t = 0;
  const res = await cleanup(client(fake), {runId: 'r', runStartedAt: STARTED, now: NOW, budgetMs: 60_000, clock: () => t, sleep: async (ms) => { t += ms; }});
  assert.ok(t <= 60_000, `${t}`);
  assert.deepEqual(res.failed.servers, [1]);
});

// ---- releases

test('dropRef: a release that does not exist is nothing to delete', async () => {
  const notFound = Object.assign(new Error('Command failed: gh release delete v1-e2e.r'), {stderr: 'release not found\n'});
  await dropRef({gh: async () => { throw notFound; }, repo: 'o/r', tag: 'v1-e2e.r'});
  const denied = Object.assign(new Error('Command failed: gh release delete v1-e2e.r'), {stderr: 'HTTP 403: Resource not accessible by integration\n'});
  await assert.rejects(dropRef({gh: async () => { throw denied; }, repo: 'o/r', tag: 'v1-e2e.r'}), /Command failed/);
});

function fakeGh(releases) {
  const calls = [];
  const gh = async (args) => {
    calls.push(args);
    if (args[0] === 'release' && args[1] === 'list') return JSON.stringify(releases);
    return '';
  };
  gh.calls = calls;
  return gh;
}
const rel = (tagName, minutes, isPrerelease = true) => ({tagName, createdAt: iso(minutes), isPrerelease});

test('releases: no repo is a no-op', async () => {
  const gh = fakeGh([rel('v1-e2e.r', 1)]);
  assert.deepEqual(await dropReleases({gh, runId: 'r', now: NOW}), []);
  assert.equal(gh.calls.length, 0);
});

test('releases: per-run drops only this run\'s pre-release, with its tag', async () => {
  const gh = fakeGh([rel('v1.2.3-e2e.r', 10), rel('v1.2.3-e2e.rr', 10), rel('v1.2.3', 10, false), rel('v1.2.3-e2e.x', 10)]);
  const dropped = await dropReleases({gh, repo: 'o/r', runId: 'r', now: NOW});
  assert.deepEqual(dropped, ['v1.2.3-e2e.r']);
  assert.deepEqual(gh.calls[1], ['release', 'delete', 'v1.2.3-e2e.r', '--repo', 'o/r', '--cleanup-tag', '--yes']);
});

test('releases: sweep drops old e2e pre-releases and nothing else', async () => {
  const gh = fakeGh([rel('v1-e2e.old', 300), rel('v1-e2e.new', 30), rel('v1', 900, false), rel('v2-e2e.old2', 900, false)]);
  const dropped = await dropReleases({gh, repo: 'o/r', sweepAgeHours: 3, now: NOW});
  assert.deepEqual(dropped, ['v1-e2e.old']);
});

// ---- CLI

function cli(argv, fake, env = {E2E_HCLOUD_TOKEN: 'secret-token'}, extra = {}) {
  const out = [];
  const err = [];
  return main(argv, {env, fetch: fake.fetch, now: NOW, sleep: async () => {}, stdout: (s) => out.push(s), stderr: (s) => err.push(s), ...extra}).then((code) => ({code, out: out.join('\n'), err: err.join('\n')}));
}

test('CLI: missing token exits 2 with a message', async () => {
  const r = await cli(['--sweep', '--older-than-hours', '3'], fakeHetzner(), {});
  assert.equal(r.code, 2);
  assert.match(r.err, /E2E_HCLOUD_TOKEN/);
});

test('CLI: per-run success exits 0', async () => {
  const fake = fakeHetzner({resources: withRun(1)});
  const r = await cli(['--run-id', 'r', '--run-started', STARTED.toISOString()], fake);
  assert.equal(r.code, 0);
});

test('CLI: never prints the token, even when the API echoes it in an error', async () => {
  for (const argv of [['--run-id', 'r', '--run-started', STARTED.toISOString()], ['--sweep', '--older-than-hours', '3']]) {
    const fake = fakeHetzner({resources: withRun(1), echoToken: true});
    const gh = async () => { throw new Error('gh failed for gh-fake-value'); };
    const r = await cli([...argv, '--repo', 'o/r'], fake, {E2E_HCLOUD_TOKEN: 'secret-token', GH_TOKEN: 'gh-fake-value'}, {gh});
    assert.equal(r.code, 1);
    assert.match(r.err, /invalid token: Bearer \*\*\*hcloud-token\*\*\*/, 'the echo reached the output, redacted');
    assert.ok(!(r.out + r.err).includes('secret-token'));
    assert.ok(!(r.out + r.err).includes('gh-fake-value'));
  }
});

test('CLI: a server that never goes away exits 1', async () => {
  const fake = fakeHetzner({resources: withRun(1), stuck: [1]});
  const r = await cli(['--run-id', 'r', '--run-started', STARTED.toISOString()], fake);
  assert.equal(r.code, 1);
});

test('CLI: refuses a project without the marker (exit 1, nothing deleted)', async () => {
  const fake = fakeHetzner({marker: false, resources: withRun(1)});
  const r = await cli(['--sweep', '--older-than-hours', '3'], fake);
  assert.equal(r.code, 1);
  assert.equal(deletes(fake).length, 0);
});

test('CLI: bad arguments exit 2', async () => {
  assert.equal((await cli(['--run-id', 'r'], fakeHetzner())).code, 2);
  assert.equal((await cli([], fakeHetzner())).code, 2);
  assert.equal((await cli(['--sweep'], fakeHetzner())).code, 2);
  assert.equal((await cli(['--sweep', '--any-age', '--older-than-hours', '3'], fakeHetzner())).code, 2);
  assert.equal((await cli(['--any-age', '--run-id', 'r', '--run-started', STARTED.toISOString()], fakeHetzner())).code, 2);
});

test('CLI: a sweep younger than 2 h, negative or not a finite number is refused before any request', async () => {
  for (const h of ['0', '1.9', '-1', '-0', 'NaN', 'Infinity', '', 'x', '1e400']) {
    const fake = fakeHetzner({resources: withRun(1)});
    const r = await cli(['--sweep', '--older-than-hours', h], fake);
    assert.equal(r.code, 2, h);
    assert.match(r.err, /N >= 2/);
    assert.equal(fake.log.length, 0, h);
  }
  const fake = fakeHetzner({resources: withRun(1)});
  assert.equal((await cli(['--sweep', '--older-than-hours', '2'], fake)).code, 0);
});

test('CLI: --any-age sweeps everything, of any age, in the test project', async () => {
  const fake = fakeHetzner({resources: {...none(), servers: [{id: 7, name: 'by-hand', created: iso(1), labels: {}}]}});
  const r = await cli(['--sweep', '--any-age'], fake);
  assert.equal(r.code, 0, r.err);
  assert.match(r.out, /deleted servers: 7/);
  assert.match(r.err, /regardless of age/);
});

test('CLI: --any-age with a token for another project stops at NotTestProject, nothing deleted', async () => {
  const fake = fakeHetzner({marker: false, resources: {...none(), servers: [{id: 7, name: 'theirs', created: iso(1), labels: {}}]}});
  const r = await cli(['--sweep', '--any-age'], fake);
  assert.equal(r.code, 1);
  assert.match(r.err, /NotTestProject/);
  assert.equal(deletes(fake).length, 0);
});

test('CLI: with --repo the release is dropped too', async () => {
  const fake = fakeHetzner({resources: withRun(1)});
  const gh = fakeGh([rel('v1-e2e.r', 5)]);
  const r = await cli(['--run-id', 'r', '--run-started', STARTED.toISOString(), '--repo', 'o/r'], fake, undefined, {gh});
  assert.equal(r.code, 0);
  assert.equal(gh.calls.length, 2);
});

// Run 45526495556: a server's own primary IPs refused a delete and went by themselves a minute later.
test('a resource that refuses its delete but goes by itself soon after counts as deleted', async () => {
  const fake = fakeHetzner({resources: withRun(2, 'primary_ips'), refused: [1, 2], autoGone: {1: 3, 2: 5}});
  const res = await cleanup(client(fake), {runId: 'r', runStartedAt: STARTED, now: NOW, ...fast});
  assert.deepEqual(res.failed.primary_ips, []);
  assert.deepEqual(res.deleted.primary_ips.sort(), [1, 2]);
  assert.deepEqual(res.remaining.primary_ips, []);
});

test('a resource that refuses its delete and stays is failed, with the reason and no value', async () => {
  const fake = fakeHetzner({resources: withRun(1, 'primary_ips'), refused: [1]});
  let t = 0;
  const res = await cleanup(client(fake), {runId: 'r', runStartedAt: STARTED, now: NOW, sleep: async (ms) => { t += ms; }, clock: () => t});
  assert.deepEqual(res.failed.primary_ips, [1]);
  assert.equal(res.why.primary_ips[1], 'HTTP 422 unprocessable');
  assert.ok(t >= 150_000 && t <= 160_000, `waited ${t} ms for it to go`);
});
