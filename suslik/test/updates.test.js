// SPDX-License-Identifier: AGPL-3.0-only

// Settings ▸ Updates (src/updates.js): the connector's answer reaches the apps in the documented shape only, the app
// builds come from the apps' GitHub releases this server keeps, an older connector or none gives `server: null` with
// `serverProblem` saying which (not reported vs not answering now), and only the owner sees it. scripts/updates_view.py is checked in tests/test_updates_view.py.
import { test } from 'node:test';
import assert from 'node:assert/strict';
import fs from 'node:fs';
import os from 'node:os';
import path from 'node:path';
import { registerUpdates, shapeServer, appBuilds, recordAppNotes } from '../src/updates.js';
import { ConnectError } from '../src/connect.js';

const REL = { version: 'v1.3.0', date: '2026-12-01', new: ['Settings ▸ Updates shows what changed'], fixed: ['A fix'], security: [] };
const ANSWER = {
  running: 'v1.2.0', commit: '6e67cf4', latest: 'v1.3.0', newer: true, checkedAt: 1800000000.7, problem: null,
  changes: [REL, { version: 'not a tag' }], current: { ...REL, version: 'v1.2.0', date: 'yesterday' },
  updateNow: { available: true, detail: 'Not yet', path: '/srv/suslik' }, where: '/srv/suslik',
};

function route (connect, appDir) {
  let handler;
  registerUpdates({ get: (p, h) => { assert.equal(p, '/api/v1/updates'); handler = h; }, post: () => {}, put: () => {} }, { connect, appDir });
  return async (userId = 1) => {
    const reply = { status: 200, headers: {}, body: undefined,
      header (k, v) { this.headers[k] = v; return this; }, code (c) { this.status = c; return this; }, send (b) { this.body = b; return this; } };
    const out = await handler({ device: { user_id: userId } }, reply);
    return { status: reply.status, headers: reply.headers, body: out === reply ? reply.body : out };
  };
}

test('the connector answer is cut to the contract: no other field, no path, no false "update now"', () => {
  const s = shapeServer(ANSWER);
  assert.deepEqual(Object.keys(s), ['running', 'commit', 'latest', 'newer', 'checkedAt', 'problem', 'changes', 'current', 'whatsNew', 'updateNow', 'local']);
  assert.deepEqual(s.changes, [REL]);
  assert.equal(s.current.date, null);
  assert.equal(s.checkedAt, 1800000000);
  assert.deepEqual(s.updateNow, { available: false, detail: 'Not yet' });
  assert.ok(!JSON.stringify(s).includes('/srv/'));
  assert.deepEqual(shapeServer({ running: 'untagged', latest: '?', newer: true, problem: 'whatever' }),
    { running: 'untagged', commit: null, latest: null, newer: false, checkedAt: null, problem: null, changes: [], current: null,
      whatsNew: { since: null, days: [] }, updateNow: { available: false, detail: '' }, local: null });
});

test('a development build says what it brought, by day, in the words its pull requests wrote', () => {
  const s = shapeServer({ ...ANSWER, running: 'untagged', whatsNew: { since: 'v1.2.0', where: '/srv', days: [
    { date: '2026-12-02', items: ['Чаты открываются быстрее', '', 7, 'x'.repeat(400)] },
    { date: 'today', items: ['dropped: no date'] }, { date: '2026-12-01', items: [] }, { date: '2026-11-30', items: ['You can pin a chat'] }] } });
  assert.deepEqual(s.whatsNew, { since: 'v1.2.0', days: [
    { date: '2026-12-02', items: ['Чаты открываются быстрее', 'x'.repeat(300)] }, { date: '2026-11-30', items: ['You can pin a chat'] }] });
  assert.deepEqual(shapeServer({ ...ANSWER, whatsNew: { since: 'main', days: 'no' } }).whatsNew, { since: null, days: [] });
});

test('the app builds come from the releases this server took, and are null when there are none', () => {
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), 'updates-'));
  assert.deepEqual(appBuilds(dir), { android: null, mac: null });
  fs.writeFileSync(path.join(dir, 'version.json'), JSON.stringify({ versionCode: 9, versionName: '1.4.2', publishedAt: '2026-11-30T10:00:00.000Z' }));
  fs.mkdirSync(path.join(dir, 'mac'));
  fs.writeFileSync(path.join(dir, 'mac', 'builds.json'), JSON.stringify([
    { version: '1.5.0', build: 20261130, pubDate: 'Mon, 30 Nov 2026 12:00:00 GMT' }, { version: '1.4.0', build: 20261120 }]));
  assert.deepEqual(appBuilds(dir), {
    android: { version: '1.4.2', publishedAt: '2026-11-30T10:00:00.000Z', releases: [], problem: null },
    mac: { version: '1.5.0', build: 20261130, publishedAt: '2026-11-30T12:00:00.000Z', releases: [], problem: null },
  });
  // a failed check of the releases says so next to the build it may leave old (the error is in the log)
  fs.writeFileSync(path.join(dir, 'problems.json'), JSON.stringify({ mac: { problem: 'check_failed', at: 1 }, android: { problem: 'odd' } }));
  assert.equal(appBuilds(dir).mac.problem, 'check_failed');
  assert.equal(appBuilds(dir).android.problem, null);
});

test('each published app build keeps what it brought; the apps show the installed and the offered version', () => {
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), 'updates-'));
  fs.writeFileSync(path.join(dir, 'version.json'), JSON.stringify({ versionCode: 9, versionName: '1.4.2' }));
  recordAppNotes(dir, 'android', { version: '1.4.1', build: 8, notes: ['You can pin a chat', ''] });
  recordAppNotes(dir, 'android', { version: '1.4.2', build: 9, notes: ['Заметки открываются сразу'] });
  recordAppNotes(dir, 'android', { version: '1.4.2', build: 9, notes: ['Заметки открываются сразу'] });
  recordAppNotes(dir, 'mac', { version: '1.5.0', build: 3, notes: [] });
  assert.deepEqual(appBuilds(dir).android.releases, [
    { version: '1.4.2', build: 9, publishedAt: null, date: null, notes: ['Заметки открываются сразу'] },     // a re-publish replaces, never repeats
    { version: '1.4.1', build: 8, publishedAt: null, date: null, notes: ['You can pin a chat'] }]);
  assert.equal(appBuilds(dir).mac, null, 'no Mac build published: the notes alone do not make one');
  for (let i = 0; i < 15; i++) recordAppNotes(dir, 'android', { version: `2.0.${i}`, build: 100 + i });
  assert.equal(appBuilds(dir).android.releases.length, 10);
});

test('a build has one date, its GitHub release\'s: never the day this server downloaded it', () => {
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), 'updates-'));
  fs.mkdirSync(path.join(dir, 'mac'));
  fs.writeFileSync(path.join(dir, 'version.json'), JSON.stringify({ versionCode: 9, versionName: '1.4.2', publishedAt: '2026-11-28T22:30:00Z' }));
  fs.writeFileSync(path.join(dir, 'mac', 'builds.json'), JSON.stringify([{ version: '1.5.0', build: 3, pubDate: 'Sat, 28 Nov 2026 09:00:00 GMT' }]));
  recordAppNotes(dir, 'android', { version: '1.4.1', build: 8, notes: ['a'], publishedAt: '2026-11-20T08:00:00Z' });
  // kept before the notes carried the date (their `date` was the download day): the build's own release date instead
  const notes = JSON.parse(fs.readFileSync(path.join(dir, 'notes.json'), 'utf8'));
  notes.android.unshift({ version: '1.4.2', build: 9, date: '2026-12-05', notes: ['b'] });
  notes.mac = [{ version: '1.5.0', build: 3, date: '2026-12-05', notes: [] }, { version: '1.4.0', build: 2, date: '2026-12-05', notes: [] }];
  fs.writeFileSync(path.join(dir, 'notes.json'), JSON.stringify(notes));
  const b = appBuilds(dir);
  assert.deepEqual(b.android.releases.map((r) => [r.version, r.publishedAt, r.date]), [
    ['1.4.2', '2026-11-28T22:30:00.000Z', '2026-11-28'], ['1.4.1', '2026-11-20T08:00:00.000Z', '2026-11-20']]);
  assert.equal(b.android.releases[0].publishedAt, b.android.publishedAt, 'the offered build: the same date in both places');
  assert.deepEqual(b.mac.releases.map((r) => [r.version, r.publishedAt]), [['1.5.0', '2026-11-28T09:00:00.000Z'], ['1.4.0', null]],
    'a build whose release date is not known has none, never the download day');
});

test('GET /api/v1/updates: owner only, no-store, server null without a connector or with an older one', async () => {
  const calls = [];
  const connect = { enabled: true, client: { call: async (m, p) => { calls.push(`${m} ${p}`); return ANSWER; } } };
  const get = route(connect, null);
  const ok = await get();
  assert.equal(ok.status, 200);
  assert.equal(ok.headers['cache-control'], 'no-store');
  assert.equal(ok.body.server.latest, 'v1.3.0');
  assert.deepEqual(ok.body.apps, { android: null, mac: null });
  assert.deepEqual(calls, ['GET /v1/updates']);
  assert.equal(ok.body.channel, null, 'a connector that does not say its channel (older)');
  const other = await get(2);
  assert.equal(other.status, 403);
  assert.equal(other.body.code, 'owner_only');
  assert.equal(calls.length, 1);

  assert.equal(ok.body.serverProblem, null);
  const old = route({ enabled: true, client: { call: async () => { throw new ConnectError(404, 'not_found', 'not found'); } } }, null);
  assert.deepEqual([(await old()).body.server, (await old()).body.serverProblem], [null, 'not_reported']);
  assert.deepEqual([(await route(null, null)()).body.server, (await route(null, null)()).body.serverProblem], [null, 'not_reported']);
  assert.equal((await route({ enabled: false }, null)()).body.server, null);
  // a connector that reports updates but fails now is not "doesn't report updates" (3.8)
  const down = route({ enabled: true, client: { call: async () => { throw new ConnectError(502, 'connector_error', 'down'); } } }, null);
  assert.deepEqual([(await down()).body.server, (await down()).body.serverProblem], [null, 'unreachable']);
  const broken = route({ enabled: true, client: { call: async () => { throw new TypeError('bug'); } } }, null);
  await assert.rejects(broken(), TypeError);
});

test('local changes reach the apps in the documented shape only', () => {
  const s = shapeServer({ ...ANSWER, local: { drift: true, where: '/srv', waiting: { release: 'v1.4.0', patch: '02-c', detail: 'conflicts', sha: 'abc' },
    changes: [{ id: '01-a', title: 'A', reason: 'why', state: 'retired', detail: 'contained in v1.3.0', date: '2026-12-01', file: '/srv/x' },
      { id: '02-c', title: 'C', reason: '', state: 'blocked', detail: 'conflicts', date: 'later' },
      { id: '../x', title: 'bad', state: 'applied' }, { id: '03-d', state: 'not a state' }] } });
  assert.deepEqual(s.local, {
    changes: [{ id: '01-a', title: 'A', reason: 'why', state: 'retired', detail: 'contained in v1.3.0', date: '2026-12-01' },
      { id: '02-c', title: 'C', reason: '', state: 'blocked', detail: 'conflicts', date: null }],
    waiting: { release: 'v1.4.0', patch: '02-c', detail: 'conflicts', rework: null }, drift: true });
  assert.ok(!JSON.stringify(s).includes('/srv'));
});

function postRoute (connect, bridge = null) {
  let handler;
  registerUpdates({ get: () => {}, put: () => {}, post: (p, h) => { assert.equal(p, '/api/v1/updates/local/:id'); handler = h; } }, { connect, appDir: null, bridge });
  return async (id, action, userId = 1) => {
    const reply = { status: 200, body: undefined, code (c) { this.status = c; return this; }, send (b) { this.body = b; return this; } };
    const out = await handler({ device: { user_id: userId }, params: { id }, body: { action } }, reply);
    return { status: reply.status, body: out === reply ? reply.body : out };
  };
}

test('POST /api/v1/updates/local/:id: drop, or rework in a chat of its own; owner only; the connector decides what fits', async () => {
  const calls = [];
  const change = { id: '02-c', title: 'C thirty', reason: 'needed', state: 'blocked' };
  const connect = { enabled: true, client: { call: async (m, p, b) => {
    calls.push(`${m} ${p} ${b.action}`);
    if (p.endsWith('/09-x')) throw new ConnectError(409, 'not_blocked', 'only a change that holds an update back');
    return { ok: true, change, waiting: { release: 'v1.4.0', patch: '02-c', detail: 'conflicts',
      rework: b.action === 'rework' ? { state: 'asked', at: 1796000000 } : null } };
  } } };
  const sent = [];
  const bridge = { createChat: async (title) => { sent.push(['chat', title]); return { id: 7 }; },
    sendText: async (chatId, m) => { sent.push(['text', chatId, m.text]); } };
  const post = postRoute(connect, bridge);
  assert.deepEqual(await post('02-c', 'drop'), { status: 200, body: { ok: true } });
  assert.equal(sent.length, 0);
  const r = await post('02-c', 'rework');
  assert.equal(r.status, 202);
  assert.deepEqual(r.body, { ok: true, rework: { state: 'asked', at: 1796000000 } }, 'the rework as the server keeps it');
  assert.deepEqual(sent[0], ['chat', 'Rework: C thirty']);
  assert.match(sent[1][2], /The update to v1\.4\.0 waits because my local change "C thirty" \(02-c\)/);
  assert.match(sent[1][2], /code\.propose/);
  assert.deepEqual(calls, ['POST /v1/updates/local/02-c drop', 'POST /v1/updates/local/02-c rework']);
  assert.equal((await post('09-x', 'drop')).status, 409);
  assert.equal((await post('02-c', 'drop', 2)).status, 403);
  assert.equal((await post('../etc', 'drop')).status, 404);
  assert.equal((await post('02-c', 'merge')).status, 400);
  assert.equal(calls.length, 3, 'nothing refused here reaches the connector');
});

test('a rework he asked for is the server\'s to say: asked or ready, with when; anything else is no rework', () => {
  const local = (rework) => shapeServer({ ...ANSWER, local: { changes: [], waiting: { release: 'v1.4.0', patch: '02-c', detail: '', rework } } }).local.waiting.rework;
  assert.deepEqual(local({ state: 'asked', at: 1796000000, chat: '/srv' }), { state: 'asked', at: 1796000000 });
  assert.deepEqual(local({ state: 'ready', at: null }), { state: 'ready', at: null });
  assert.deepEqual(local({ state: 'asked', at: '2026-12-05' }), { state: 'asked', at: null });
  for (const bad of [undefined, null, 'asked', { state: 'working', at: 1 }, { at: 1 }]) assert.equal(local(bad), null);
});

test('the update channel: GET says it, PUT switches it through the connector; owner only, stable or upstream', async () => {
  const calls = [];
  const connect = { enabled: true, client: { call: async (m, p, b) => {
    calls.push(`${m} ${p}${b ? ` ${b.channel}` : ''}`);
    return p === '/v1/updates' ? { ...ANSWER, channel: 'upstream' } : { channel: b.channel };
  } } };
  assert.equal((await route(connect, null)()).body.channel, 'upstream');
  let handler;
  const heard = [];
  registerUpdates({ get: () => {}, post: () => {}, put: (p, h) => { assert.equal(p, '/api/v1/updates/channel'); handler = h; } },
    { connect, appDir: null, onChannel: (c) => heard.push(c) });
  const put = async (channel, userId = 1, conn = connect) => {
    const reply = { status: 200, body: undefined, code (c) { this.status = c; return this; }, send (b) { this.body = b; return this; } };
    if (conn !== connect) registerUpdates({ get: () => {}, post: () => {}, put: (_p, h) => { handler = h; } }, { connect: conn, appDir: null });
    const out = await handler({ device: { user_id: userId }, body: { channel } }, reply);
    return { status: reply.status, body: out === reply ? reply.body : out };
  };
  assert.deepEqual(await put('stable'), { status: 200, body: { channel: 'stable' } });
  assert.deepEqual(heard, ['stable']);
  assert.equal((await put('nightly')).body.code, 'bad_channel');
  assert.equal((await put('upstream', 2)).body.code, 'owner_only');
  assert.deepEqual(calls, ['GET /v1/updates', 'PUT /v1/updates/channel stable'], 'nothing refused reaches the connector');
  assert.equal((await put('upstream', 1, null)).status, 503);
  const old = { enabled: true, client: { call: async () => { throw new ConnectError(404, 'not_found', 'not found'); } } };
  assert.deepEqual(await put('upstream', 1, old), { status: 503, body: { error: 'not found', code: 'connector_unreachable' } });
});
