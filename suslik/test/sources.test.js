// SPDX-License-Identifier: AGPL-3.0-only
// Memory ▸ a source's setup (src/sources.js): what each source offers, its settings written for the host's jobs, its
// actions queued for the host, why it is behind, and never a counting state (everything comes from files and caches).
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
import { Idempotency } from '../src/idempotency.js';
import { loadConfig } from './test-config.js';
import { FakeOpenClaw } from './fake-openclaw.js';
import { settles } from './wait.js';
import { Sources, LEGACY_SPEC, DESCRIBED, FEEDS, cleanSettings, describedView, isConnector, planAt, stateOf } from '../src/sources.js';

const SECRET = Buffer.from('12345678901234567890');
const NOW = Date.parse('2026-11-26T10:00:00Z');
const ROOT = path.dirname(path.dirname(path.dirname(new URL(import.meta.url).pathname)));

// The sources that moved into their descriptions, as they were before (tests/fixtures/extensions/golden/sources);
// their views ship as connectors/source-views.json (tests/test_extension_sources.py regenerates it).
const GOLD = path.join(ROOT, 'tests', 'fixtures', 'extensions', 'golden', 'sources');
const gold = (id) => JSON.parse(fs.readFileSync(path.join(GOLD, `${id}.json`), 'utf8'));
const MOVED = fs.readdirSync(GOLD).map((n) => n.replace(/\.json$/, '')).filter((id) => !['ids', 'order'].includes(id));
const LISTED = (id) => ({ connector: { id, title: id } });
const withoutConnector = (v) => Object.fromEntries(Object.entries(v).filter(([k]) => k !== 'connector'));

const HEALTH = {
  generatedAt: '2026-11-26T09:59:00Z',
  catalog: [
    { id: 'telegram', label: 'Telegram', status: 'ok', episodes: 12000, oldest: '2019-03-01T00:00:00Z', newest: '2026-11-25T20:00:00Z', how: 'Backed up daily.' },
    { id: 'whatsapp', label: 'WhatsApp', status: 'stale', episodes: 3400, oldest: '2020-05-01T00:00:00Z', newest: '2026-11-23T09:49:15Z', how: 'From the phone.' },
    { id: 'gmail', label: 'Gmail', status: 'ok', episodes: 4600, oldest: '2012-01-01T00:00:00Z', newest: '2026-11-25T00:00:00Z', how: 'Daily.' },
    { id: 'calendar', label: 'Google Calendar', status: 'outside', episodes: 0, oldest: '', newest: '', how: 'Read directly.' },
    { id: 'slack', label: 'Slack', status: 'outside', episodes: 0, oldest: '', newest: '', how: 'Live.' },
  ],
  sources: [{ id: 'other', episodes: 25, oldest: '2026-01-01T00:00:00Z', newest: '2026-11-01T00:00:00Z' }],
};
const STRAYS = { items: [{ kind: 'stray_namespace', detail: 'last written 2026-11-01', subject: { type: 'namespace', ns: 'scratch_1', episodes: 25, examples: ['a', 'b'] } }] };
const STATUS = {
  updated: NOW / 1000 - 120,
  sources: {
    telegram: { memory: { job: 'telegram-incremental', schedule: 'daily at 13:00', last: { at: 1, ok: true, running: false, message: '' } },
      backup: { job: 'telegram-backup', schedule: 'daily at 12:00', last: { at: 1, ok: true, running: false, message: '' }, newest: '2026-11-25' },
      scope: [{ id: 'groups', label: 'Groups of up to 25 people', value: '40', rule: 'Groups with more than 25 people are not backed up (your rule).' }] },
    whatsapp: { memory: { schedule: 'daily at 13:45', last: null },
      backup: { schedule: 'daily at 13:00', last: { at: 1, ok: true, running: false, message: '' }, newest: '2026-11-23T09:49:15Z',
        phones: [{ phone: '…0101', backupDate: '2026-11-23', needsKey: false }, { phone: '…0202', backupDate: '2026-09-15', needsKey: true }] } },
    gmail: { backup: { schedule: 'daily at 13:30', accounts: [{ label: 'a', email: 'a@x.org' }] },
      scope: [{ id: 'dropped', label: 'Left out', value: '3', counts: [{ reason: 'calendar', threads: 3 }] }] },
    calendar: { backup: { schedule: 'hourly', last: null } },
  },
};

function fakeGraphs ({ health = HEALTH, strays = STRAYS, fail = false } = {}) {
  return {
    enabled: true,
    get: async (view) => {
      if (fail) throw new Error('graph down');
      return view === 'health' ? health : strays;
    },
  };
}

function dir (status = STATUS) {
  const d = fs.mkdtempSync(path.join(os.tmpdir(), 'sources-'));
  if (status) fs.writeFileSync(path.join(d, 'status.json'), JSON.stringify(status));
  return d;
}

async function setup (sources, { idempotency = null } = {}) {
  const config = loadConfig({ SUSLIK_PACE_MS: '0', SUSLIK_SECRET_KEY: crypto.randomBytes(32).toString('hex') });
  const db = idempotency?.db || openDb(':memory:');
  const store = new Store(db);
  const auth = new Auth({ db, config });
  auth.setPassword('owner password 123');
  auth.setTotpSecret(SECRET);
  const bridge = new Bridge({ store, oc: new FakeOpenClaw(), config });
  const app = buildServer({ config, auth, bridge, store, sources, idempotency });
  const login = async (payload) => {
    const r = await app.inject({ method: 'POST', url: '/api/v1/auth/login', payload });
    assert.equal(r.statusCode, 200, r.body);
    return { authorization: `Bearer ${r.json().token}` };
  };
  const owner = await login({ password: 'owner password 123', totp: totpAt(SECRET, Math.floor(Date.now() / 30_000)), deviceName: 'Mac' });
  const t = auth.createTestUser('tester');
  const tester = await login({ username: 'tester', password: t.password, totp: totpAt(base32Decode(t.totpSecret), Math.floor(Date.now() / 30_000)), deviceName: 'X' });
  return { app, owner, tester };
}

test('the owner only; 501 until the host writes its status', async () => {
  const none = await setup(new Sources({ dir: dir(null), graphs: fakeGraphs(), clock: () => NOW }));
  assert.equal((await none.app.inject({ url: '/api/v1/memory/sources', headers: none.owner })).statusCode, 501);
  const { app, owner, tester } = await setup(new Sources({ dir: dir(), graphs: fakeGraphs(), clock: () => NOW }));
  assert.equal((await app.inject({ url: '/api/v1/memory/sources' })).statusCode, 401);
  assert.equal((await app.inject({ url: '/api/v1/memory/sources', headers: tester })).statusCode, 403);
  const r = await app.inject({ url: '/api/v1/memory/sources', headers: owner });
  assert.equal(r.statusCode, 200);
  assert.equal(r.headers['cache-control'], 'private, no-cache', 'a cached read the apps revalidate (conditional.js)');
  assert.deepEqual(r.json().sources.map((s) => s.id), ['telegram', 'whatsapp', 'gmail', 'calendar', 'slack', 'other']);
});

test('each source offers only what it can do', async () => {
  const s = new Sources({ dir: dir(), graphs: fakeGraphs(), clock: () => NOW });
  const by = Object.fromEntries((await s.list()).sources.map((x) => [x.id, x]));
  const tg = by.telegram;
  assert.equal(tg.kind, 'graph');
  assert.deepEqual([tg.memory.on, tg.memory.since, tg.memory.sinceOffered, tg.memory.priority], [true, null, true, 'normal']);
  assert.equal(tg.episodes, 12000);
  assert.equal(tg.backup.schedule, 'daily at 12:00');
  assert.match(tg.scope[0].rule, /25 people/);
  assert.equal(tg.connection.id, 'telegram');
  assert.equal(by.gmail.memory.sinceOffered, false);
  assert.ok(by.gmail.notes.some((n) => /no start date/i.test(n)));
  assert.deepEqual(by.gmail.backup.accounts, ['a@x.org']);
  assert.equal(by.calendar.kind, 'direct');
  assert.equal(by.calendar.memory, null);
  assert.equal(by.calendar.backup.word, 'sync');
  assert.equal(by.slack.backup, null);
  assert.equal(by.slack.memory, null);
  assert.equal(by.other.episodes, 25);
  assert.deepEqual(by.other.namespaces.map((n) => [n.ns, n.episodes]), [['scratch_1', 25]]);
  assert.equal(by.other.memory.canRemove, true);
  for (const x of Object.values(by)) assert.ok(x.notes.length > 0 || x.id === 'gmail', `${x.id} says what it does not offer`);
});

test('WhatsApp behind: the phone\'s own backup is old, no button pretends to fix it', async () => {
  const s = new Sources({ dir: dir(), graphs: fakeGraphs(), clock: () => NOW });
  const wa = (await s.list()).sources.find((x) => x.id === 'whatsapp');
  assert.equal(wa.behind.reason, 'phone-backup');
  assert.match(wa.behind.text, /more than a day old/);
  assert.equal(wa.behind.at, Date.parse('2026-11-23T12:00:00Z') / 1000, 'the date goes as a field, not in the sentence');
  assert.equal(wa.behind.fix, null);
});

test('behind: off, failed backup, not fed, each with its own fix', async () => {
  const d = dir({ ...STATUS, sources: { ...STATUS.sources, telegram: { ...STATUS.sources.telegram,
    backup: { ...STATUS.sources.telegram.backup, last: { at: 1, ok: false, running: false, message: 'not signed in' } } } } });
  const stale = { ...HEALTH, catalog: HEALTH.catalog.map((c) => (c.id === 'telegram' ? { ...c, status: 'stale', newest: '2026-11-20T00:00:00Z' } : c)) };
  const s = new Sources({ dir: d, graphs: fakeGraphs({ health: stale }), clock: () => NOW });
  let tg = await s.one('telegram');
  assert.equal(tg.behind.reason, 'backup-failed');
  assert.deepEqual(tg.behind.fix, { action: 'backup-now', label: 'Back up now' });
  fs.writeFileSync(path.join(d, 'status.json'), JSON.stringify(STATUS));
  tg = await s.one('telegram');
  assert.equal(tg.behind.reason, 'not-fed');
  assert.match(tg.behind.text, /5 days are backed up/);
  assert.equal(tg.behind.fix.action, 'feed-now');
  await s.update('telegram', { memory: false });
  tg = await s.one('telegram');
  assert.equal(tg.status, 'off');
  assert.equal(tg.behind.reason, 'memory-off');
  assert.equal(tg.memory.canFeedNow, false);
});

test('behind: every reason is said without a date or a clock time (the apps show those in local time)', async () => {
  const seen = new Set();
  const say = (x) => {
    seen.add(x.behind.reason);
    assert.doesNotMatch(x.behind.text, CLOCK, `${x.behind.reason}: "${x.behind.text}"`);
    assert.doesNotMatch(x.behind.text, JARGON, `${x.behind.reason}: "${x.behind.text}"`);
  };
  const tgStale = (newest) => ({ ...HEALTH, catalog: HEALTH.catalog.map((c) => (c.id === 'telegram' ? { ...c, status: 'stale', newest } : c)) });
  const withTg = (backup, memory = STATUS.sources.telegram.memory) => dir({ ...STATUS, sources: { ...STATUS.sources, telegram: { ...STATUS.sources.telegram, memory, backup: { ...STATUS.sources.telegram.backup, ...backup } } } });
  const cases = [
    [withTg({ last: { at: 1, ok: false, running: false, message: 'It stopped with an error.' } }), tgStale('2026-11-20T00:00:00Z')],
    [withTg({}), tgStale('2026-11-20T00:00:00Z')],
    [withTg({}, { ...STATUS.sources.telegram.memory, waitsFor: 'whatsapp' }), tgStale('2026-11-20T00:00:00Z')],
    [withTg({ newest: '2026-11-25' }), tgStale('2026-11-25T20:00:00Z')],
  ];
  for (const [d, health] of cases) say(await new Sources({ dir: d, graphs: fakeGraphs({ health }), clock: () => NOW }).one('telegram'));
  say(await new Sources({ dir: dir(), graphs: fakeGraphs(), clock: () => NOW }).one('whatsapp'));
  const off = new Sources({ dir: withTg({}), graphs: fakeGraphs({ health: tgStale('2026-11-20T00:00:00Z') }), clock: () => NOW });
  await off.update('telegram', { backup: false });
  say(await off.one('telegram'));
  await off.update('telegram', { memory: false });
  say(await off.one('telegram'));
  assert.deepEqual([...seen].sort(), ['backup-failed', 'backup-off', 'memory-off', 'not-fed', 'nothing-new', 'phone-backup', 'priority']);
});

test('settings: written for the host, checked, only what the source offers', async () => {
  const d = dir();
  const { app, owner } = await setup(new Sources({ dir: d, graphs: fakeGraphs(), clock: () => NOW }));
  const put = (id, payload) => app.inject({ method: 'PUT', url: `/api/v1/memory/sources/${id}`, headers: owner, payload });
  for (const [id, bad] of [['telegram', { since: '2030-01-01' }], ['telegram', { since: '2020-02-31' }], ['telegram', { priority: 'urgent' }],
    ['gmail', { since: '2020-01-01' }], ['calendar', { memory: false }], ['slack', { backup: false }], ['meetings', { backup: false }],
    ['telegram', { memory: 'off' }], ['telegram', { colour: 'red' }], ['telegram', {}], ['nonesuch', { memory: false }]]) {
    const r = await put(id, bad);
    assert.ok([400, 404].includes(r.statusCode), `${id} ${JSON.stringify(bad)}: ${r.statusCode}`);
  }
  assert.ok(!fs.existsSync(path.join(d, 'settings.json')), 'nothing written by a refusal');
  let r = await put('whatsapp', { since: '2019-01-01', priority: 'low', backup: false });
  assert.equal(r.statusCode, 200, r.body);
  assert.deepEqual([r.json().memory.since, r.json().memory.priority, r.json().backup.on], ['2019-01-01', 'low', false]);
  const written = JSON.parse(fs.readFileSync(path.join(d, 'settings.json'), 'utf8'));
  assert.deepEqual(written.sources.whatsapp, { since: '2019-01-01', priority: 'low', backup: false });
  assert.equal(written.by, 'app:Mac');
  r = await put('whatsapp', { since: null });
  assert.equal(r.json().memory.since, null);
});

test('actions are queued for the host; a removal switches feeding off first and is refused twice', async () => {
  const d = dir();
  const { app, owner } = await setup(new Sources({ dir: d, graphs: fakeGraphs(), clock: () => NOW }));
  const post = (id, action, payload = {}) => app.inject({ method: 'POST', url: `/api/v1/memory/sources/${id}/${action}`, headers: owner, payload });
  assert.equal((await post('telegram', 'explode')).statusCode, 404);
  assert.equal((await post('meetings', 'backup-now')).statusCode, 400);
  assert.equal((await post('other', 'feed-now')).statusCode, 400);
  let r = await post('telegram', 'backup-now');
  assert.equal(r.statusCode, 200, r.body);
  const reqs = () => fs.readdirSync(path.join(d, 'requests')).map((f) => JSON.parse(fs.readFileSync(path.join(d, 'requests', f), 'utf8')));
  assert.deepEqual(reqs().map((q) => [q.source, q.action]), [['telegram', 'backup-now']]);
  assert.equal(r.json().source.actions['backup-now'].state, 'queued');
  r = await post('telegram', 'remove', { episodes: 12000 });
  assert.equal(r.statusCode, 200, r.body);
  assert.equal(r.json().source.memory.on, false, 'off before the host deletes anything');
  assert.equal(r.json().source.memory.canRemove, false);
  assert.equal((await post('telegram', 'remove')).statusCode, 409);
  assert.equal((await post('telegram', 'feed-now')).statusCode, 409);
  // other namespaces: only the ones the graph lists as outside the named sources
  assert.equal((await post('other', 'remove', { namespaces: ['tg_1'] })).statusCode, 400);
  assert.equal((await post('other', 'remove', { namespaces: ["x' OR 1=1"] })).statusCode, 400);
  r = await post('other', 'remove', { namespaces: ['scratch_1'], episodes: 25 });
  assert.equal(r.statusCode, 200, r.body);
  assert.deepEqual(reqs().find((q) => q.source === 'other').namespaces, ['scratch_1']);
});

// Retries of the apps' offline queue (the Mac's memory-sources.json): each change goes with an Idempotency-Key, kept
// with its request, so a lost answer's retry never asks the host twice, past the gateway's own 24 hours too.
async function keyed ({ clock = () => NOW, failReadBack = null } = {}) {
  const d = dir();
  const db = openDb(':memory:');
  const idem = new Idempotency({ db, clock });
  const sources = new Sources({ dir: d, graphs: fakeGraphs(), clock });
  if (failReadBack) {
    const one = sources.one.bind(sources);
    sources.one = async (id) => { if (failReadBack.on) throw new Error('status.json half written'); return one(id); };
  }
  const t = await setup(sources, { idempotency: idem });
  const send = (method, url, key, payload = {}) => t.app.inject({ method, url, headers: { ...t.owner, ...(key ? { 'idempotency-key': key } : {}) }, payload });
  const reqs = () => { try { return fs.readdirSync(path.join(d, 'requests')); } catch { return []; } };
  const results = () => fs.readdirSync(path.join(d, 'results')).map((f) => JSON.parse(fs.readFileSync(path.join(d, 'results', f), 'utf8')));
  return { ...t, d, db, idem, sources, send, reqs, results };
}
const KEY_A = '11111111-1111-4111-8111-111111111111';
const KEY_B = '22222222-2222-4222-8222-222222222222';

test('an action asked twice with one Idempotency-Key makes one request; the second answer is the first, replayed', async () => {
  const { send, reqs, results, d } = await keyed();
  const first = await send('POST', '/api/v1/memory/sources/gmail/backup-now', KEY_A);
  assert.equal(first.statusCode, 200, first.body);
  const again = await send('POST', '/api/v1/memory/sources/gmail/backup-now', KEY_A);
  assert.equal(again.statusCode, 200);
  assert.equal(again.headers['idempotent-replayed'], 'true');
  assert.equal(again.json().request.id, first.json().request.id);
  assert.equal(reqs().length, 1, 'one request file for one key');
  assert.equal(JSON.parse(fs.readFileSync(path.join(d, 'requests', reqs()[0]), 'utf8')).key, KEY_A, 'the host carries it into every line it writes');
  assert.equal(results()[0].key, KEY_A, 'the key is kept with its result');
  assert.equal(first.json().source.actions['backup-now'].key, KEY_A, 'the app that asked knows its own run');
  const other = await send('POST', '/api/v1/memory/sources/gmail/backup-now', KEY_B);
  assert.equal(other.statusCode, 200);
  assert.notEqual(other.json().request.id, first.json().request.id, 'a new key is a new ask');
  assert.equal(reqs().length, 2);
});

test('the same key after the gateway forgot it (24 hours, a restart) still runs nothing: the earlier request comes back', async () => {
  let now = NOW;
  const { send, reqs, db, d } = await keyed({ clock: () => now });
  const first = await send('POST', '/api/v1/memory/sources/telegram/feed-now', KEY_A);
  assert.equal(first.statusCode, 200, first.body);
  db.prepare('DELETE FROM idempotency_keys').run();
  const again = await send('POST', '/api/v1/memory/sources/telegram/feed-now', KEY_A);
  assert.equal(again.statusCode, 200, again.body);
  assert.equal(again.headers['idempotent-replayed'], undefined, 'not the gateway: the sources kept the key');
  assert.deepEqual(again.json().request, { id: first.json().request.id, state: 'queued' });
  assert.equal(reqs().length, 1);
  // the host took the request (requests/ empty) and its line moved on: the key is in the result it wrote
  for (const f of fs.readdirSync(path.join(d, 'requests'))) fs.unlinkSync(path.join(d, 'requests', f));
  const line = path.join(d, 'results', `${first.json().request.id}.json`);
  fs.writeFileSync(line, JSON.stringify({ ...JSON.parse(fs.readFileSync(line, 'utf8')), state: 'running', since: NOW / 1000 }));
  now += 25 * 3600 * 1000;
  const late = await send('POST', '/api/v1/memory/sources/telegram/feed-now', KEY_A);
  assert.equal(late.statusCode, 200, late.body);
  assert.deepEqual(late.json().request, { id: first.json().request.id, state: 'running' });
  assert.equal(reqs().length, 0, 'nothing asked of the host again');
});

test('a removal retried with its key is its own answer again, not "already under way"', async () => {
  const { send, reqs, db } = await keyed();
  const first = await send('POST', '/api/v1/memory/sources/telegram/remove', KEY_A, { episodes: 12000 });
  assert.equal(first.statusCode, 200, first.body);
  db.prepare('DELETE FROM idempotency_keys').run();    // past the gateway: the sources' own check answers
  const again = await send('POST', '/api/v1/memory/sources/telegram/remove', KEY_A, { episodes: 12000 });
  assert.equal(again.statusCode, 200, again.body);
  assert.equal(again.json().request.id, first.json().request.id);
  assert.equal((await send('POST', '/api/v1/memory/sources/telegram/remove', KEY_B, { episodes: 12000 })).statusCode, 409);
  assert.equal(reqs().length, 1);
});

test('a change written but not read back is still a success the gateway keeps for its retry', async () => {
  const failReadBack = { on: true };
  const { send, reqs, d } = await keyed({ failReadBack });
  const act = await send('POST', '/api/v1/memory/sources/gmail/backup-now', KEY_A);
  assert.equal(act.statusCode, 200, act.body);
  assert.equal(act.json().source, null);
  assert.equal(act.json().request.state, 'queued');
  const actAgain = await send('POST', '/api/v1/memory/sources/gmail/backup-now', KEY_A);
  assert.equal(actAgain.headers['idempotent-replayed'], 'true', 'kept: a 5xx would not be');
  assert.equal(reqs().length, 1);
  const put = await send('PUT', '/api/v1/memory/sources/telegram', KEY_B, { priority: 'low' });
  assert.equal(put.statusCode, 200, put.body);
  assert.deepEqual(put.json(), { id: 'telegram' });
  assert.equal(JSON.parse(fs.readFileSync(path.join(d, 'settings.json'), 'utf8')).sources.telegram.priority, 'low');
  const putAgain = await send('PUT', '/api/v1/memory/sources/telegram', KEY_B, { priority: 'low' });
  assert.equal(putAgain.headers['idempotent-replayed'], 'true');
  failReadBack.on = false;
  const read = await send('PUT', '/api/v1/memory/sources/telegram', null, { priority: 'high' });
  assert.equal(read.json().memory.priority, 'high', 'read back as before when it can be');
});

test('another account\'s keyed write is refused before anything is written', async () => {
  const { app, tester, reqs } = await keyed();
  const r = await app.inject({ method: 'POST', url: '/api/v1/memory/sources/gmail/backup-now', headers: { ...tester, 'idempotency-key': KEY_A } });
  assert.equal(r.statusCode, 403);
  const p = await app.inject({ method: 'PUT', url: '/api/v1/memory/sources/gmail', headers: { ...tester, 'idempotency-key': KEY_B }, payload: { backup: false } });
  assert.equal(p.statusCode, 403);
  assert.equal(reqs().length, 0);
});

test('the graph down: the sources still answer from the host status, at once', async () => {
  const s = new Sources({ dir: dir(), graphs: fakeGraphs({ fail: true }), clock: () => NOW });
  const all = await s.list();
  assert.deepEqual(all.sources.map((x) => x.id), ['telegram', 'whatsapp', 'gmail', 'calendar']);
  assert.equal(all.sources[0].backup.schedule, 'daily at 12:00');
});

test('settings are cleaned the same way on both sides', () => {
  assert.deepEqual(cleanSettings('gmail', { since: '2020-01-01', priority: 'high' }), { memory: true, since: null, priority: 'high', backup: true });
  assert.deepEqual(cleanSettings('meetings', { priority: 'high' }), { memory: true, since: null, priority: 'normal', backup: true });
});

test('this server and the host list the same sources and offer the same things', () => {
  const py = fs.readFileSync(path.join(ROOT, 'scripts', 'sources.py'), 'utf8');
  const block = py.slice(py.indexOf('LEGACY_SPEC: dict[str, dict] = {'), py.indexOf('ACTIONS = ('));
  const hostIds = [...block.matchAll(/^ {4}"([a-z]+)": \{/gm)].map((m) => m[1]);
  assert.ok(hostIds.length > 0);
  assert.deepEqual(hostIds.sort(), Object.keys(LEGACY_SPEC).sort());
  for (const id of hostIds) {
    const part = block.slice(block.indexOf(`    "${id}": {`)).split(/\n {4}"[a-z]+": \{/)[0];
    assert.equal(/"backup":/.test(part), !!LEGACY_SPEC[id].backup, `${id}: backup on both sides`);
    assert.equal(/"memory":/.test(part), !!LEGACY_SPEC[id].memory, `${id}: memory on both sides`);
    assert.equal(/"since": True/.test(part), !!LEGACY_SPEC[id].memory?.since, `${id}: since`);
    assert.equal(/"priority": True/.test(part), !!LEGACY_SPEC[id].memory?.priority, `${id}: priority`);
  }
});

test('graph numbers come from the cache at any age, never waiting on the graph once it has answered', async () => {
  const { Graphs } = await import('../src/graphs.js');
  let now = 0;
  let hang = false;
  let calls = 0;
  const pending = [];
  const fetchImpl = async (url) => {
    calls += 1;
    const body = url.includes('/issues') ? STRAYS : HEALTH;
    if (hang) await new Promise((r) => pending.push(r));
    return { ok: true, status: 200, json: async () => body };
  };
  const g = new Graphs({ url: 'http://graph', fetchImpl, now: () => now });
  assert.equal(g.peek('health'), null);                 // nothing yet: starts the first load
  const s = new Sources({ dir: dir(), graphs: g, clock: () => NOW });
  await s.list();                                       // the first ask after a start waits once
  now = 60 * 60_000;                                    // an hour later: far past their lifetime
  hang = true;                                          // and the graph now hangs
  const before = calls;
  // The graph never answers until the test lets it: a list that waited on it would never come (a bound of seconds,
  // not "under a second" by the clock, which a loaded CI box can miss without anything waiting).
  const all = await settles(s.list(), { what: 'the list, waiting on the hanging graph' });
  assert.ok(pending.length > 0, 'it answered while the graph still hung');
  assert.equal(all.sources.find((x) => x.id === 'telegram').episodes, 12000);
  assert.equal(all.sources.find((x) => x.id === 'other').namespaces.length, 1);
  assert.ok(calls > before, 'refreshes started behind it');
  for (const r of pending) r();
});

// The connector framework's sources (scripts/sources.py spec(): status.json says which connectors the registry lists).
const CONNECTORS_STATUS = {
  ...STATUS,
  sources: {
    ...STATUS.sources,
    'cx-my-weather': { memory: { job: 'connectors-feed', schedule: 'every 30 minutes', last: null }, connector: { id: 'my-weather', title: 'My weather' } },
    'cx-oura': { memory: { job: 'connectors-feed', schedule: 'every 30 minutes', last: null }, connector: { id: 'oura', title: 'Oura' } },
    garmin: { memory: { job: 'connectors-feed', schedule: 'every 30 minutes', last: null }, backup: { schedule: 'every 30 minutes', last: null },
      connector: { id: 'garmin', title: 'Garmin' } },
  },
};

test('connectors are sources: cx-<id> with memory off, a switch, and their own connection', async () => {
  const s = new Sources({ dir: dir(CONNECTORS_STATUS), graphs: fakeGraphs(), clock: () => NOW });
  const by = Object.fromEntries((await s.list()).sources.map((x) => [x.id, x]));
  const w = by['cx-my-weather'];
  assert.equal(w.label, 'My weather');
  assert.equal(w.kind, 'graph');
  assert.equal(w.memory.on, false, 'nothing imports until he turns it on');
  assert.equal(w.memory.sinceOffered, false);
  assert.equal(w.memory.priority, null);
  assert.equal(w.memory.canFeedNow, false);
  assert.deepEqual(w.connection, { id: 'more:my-weather', title: 'My weather' });
  assert.equal(w.backup, null);
  assert.ok(by['cx-oura'] && by.garmin, 'the catalog connectors and Garmin are listed too');
  assert.equal(by.garmin.memory.on, false, 'Garmin\'s memory is off by default like every connector');
  assert.equal(by.garmin.backup.word, 'sync');
});

// Each source is one row in the apps, saying one thing: the list never has an id twice, nor two sources for one
// connector (its `more:<id>` sign-in), whichever of the host's status, the graph's catalog and the strays lists it.
test('every source is listed once, and every connector is one source', async () => {
  const garminInGraph = { id: 'garmin', label: 'Garmin', status: 'ok', episodes: 948, oldest: '', newest: '', how: 'x' };
  const graphs = [
    fakeGraphs(),
    fakeGraphs({ health: { ...HEALTH, catalog: [...HEALTH.catalog, garminInGraph] } }),
    fakeGraphs({ health: { ...HEALTH, catalog: [...HEALTH.catalog, garminInGraph, { ...garminInGraph, id: 'cx-garmin' }, { ...garminInGraph, id: 'cx-oura' }] } }),
  ];
  for (const [n, g] of graphs.entries()) {
    const list = (await new Sources({ dir: dir(CONNECTORS_STATUS), graphs: g, clock: () => NOW }).list()).sources;
    const ids = list.map((x) => x.id);
    assert.deepEqual(ids, [...new Set(ids)], `case ${n}: no source twice`);
    const links = list.map((x) => x.connection?.id).filter((id) => id?.startsWith('more:'));
    assert.deepEqual(links, [...new Set(links)], `case ${n}: no connector behind two sources`);
    assert.equal(ids.filter((id) => /garmin/.test(id)).length, 1, `case ${n}: Garmin once`);
  }
});

test('PUT memory on a connector flips it and the host reads it from settings.json', async () => {
  const d = dir(CONNECTORS_STATUS);
  const { app, owner } = await setup(new Sources({ dir: d, graphs: fakeGraphs(), clock: () => NOW }));
  const put = (id, payload) => app.inject({ method: 'PUT', url: `/api/v1/memory/sources/${id}`, headers: owner, payload });
  let r = await put('cx-my-weather', { memory: true });
  assert.equal(r.statusCode, 200, r.body);
  assert.equal(r.json().memory.on, true);
  assert.equal(r.json().memory.canFeedNow, true);
  assert.deepEqual(JSON.parse(fs.readFileSync(path.join(d, 'settings.json'), 'utf8')).sources['cx-my-weather'], { memory: true });
  r = await put('cx-my-weather', { memory: false });
  assert.equal(r.json().memory.on, false);
  for (const bad of [{ since: '2020-01-01' }, { priority: 'high' }, { backup: false }]) {
    assert.equal((await put('cx-my-weather', bad)).statusCode, 400, JSON.stringify(bad));
  }
  assert.equal((await put('cx-not-listed', { memory: true })).statusCode, 404, 'only the registry\'s connectors');
  assert.equal((await put('cx-Bad_Id', { memory: true })).statusCode, 404);
  const list = await app.inject({ url: '/api/v1/memory/sources', headers: owner });
  assert.equal(list.json().sources.find((x) => x.id === 'cx-my-weather').memory.on, false);
});

test('Garmin fed but empty: state "waiting" with why, the same in the older fields, never "manual"', async () => {
  const d = dir(CONNECTORS_STATUS);
  fs.writeFileSync(path.join(d, 'settings.json'), JSON.stringify({ sources: { garmin: { memory: true } } }));
  const cat = [...HEALTH.catalog, { id: 'garmin', label: 'Garmin', status: 'manual', episodes: 0, oldest: '', newest: '', how: 'x' }];
  const s = new Sources({ dir: d, graphs: fakeGraphs({ health: { ...HEALTH, catalog: cat } }), clock: () => NOW });
  let g = await s.one('garmin');
  assert.equal(g.state.feed, 'waiting');
  assert.equal(g.state.unit, 'day');
  assert.equal(g.status, 'waiting', 'the graph\'s older word for it ("manual") is not what this page says');
  assert.deepEqual(g.behind, { reason: 'waiting', text: g.state.why, fix: g.state.fix }, 'older apps read the same decision');
  assert.deepEqual(g.state.fix, { action: 'feed-now', label: 'Feed now' });
  // the feed he asked for: its real outcome, when the run began, and what it added
  fs.mkdirSync(path.join(d, 'results'));
  const line = { id: 'a', source: 'garmin', action: 'feed-now', state: 'done', message: 'Nothing added. Feeding into memory is off: turn it on first.', at: 1200, since: 1100, result: { count: 0, unit: 'day' }, reason: 'Feeding into memory is off: turn it on first.' };
  fs.writeFileSync(path.join(d, 'results', 'a.json'), JSON.stringify(line));
  g = await s.one('garmin');
  assert.deepEqual(g.actions['feed-now'], { id: 'a', state: 'done', message: line.message, at: 1200, since: 1100, result: { count: 0, unit: 'day' }, reason: line.reason });
  assert.equal(g.state.why, 'Nothing is in memory yet: the last feed added nothing. Feeding into memory is off: turn it on first.');
  fs.writeFileSync(path.join(d, 'results', 'a.json'), JSON.stringify({ ...line, state: 'running', result: undefined, reason: undefined }));
  g = await s.one('garmin');
  assert.equal(g.state.feed, 'running');
  assert.equal(g.state.runningSince, 1100, 'running since the job began, not since he asked');
  // with episodes it is a fed source like any other; switched off it is "off"
  cat[cat.length - 1] = { ...cat[cat.length - 1], status: 'ok', episodes: 3 };
  fs.rmSync(path.join(d, 'results', 'a.json'));
  assert.equal((await s.one('garmin')).status, 'ok');
  fs.writeFileSync(path.join(d, 'settings.json'), JSON.stringify({ sources: { garmin: { memory: false } } }));
  assert.equal((await s.one('garmin')).state.feed, 'off');
});

test('every note a source page shows is whole sentences: no newline for the apps to keep', () => {
  const notes = [...Object.values(LEGACY_SPEC), ...Object.values(DESCRIBED)].flatMap((v) => [...(v.notes || []), ...(v.unfed || [])]);
  assert.ok(notes.length > 10);
  assert.deepEqual(notes.filter((n) => /[\r\n]/.test(n)), []);
});

test('without the registry Garmin stays a source that is read directly', async () => {
  const s = new Sources({ dir: dir(), graphs: fakeGraphs({ health: { ...HEALTH, catalog: [...HEALTH.catalog, { id: 'garmin', label: 'Garmin', status: 'outside', episodes: 0, oldest: '', newest: '', how: 'x' }] } }), clock: () => NOW });
  const g = (await s.list()).sources.find((x) => x.id === 'garmin');
  assert.equal(g.memory, null);
  assert.equal(g.kind, 'direct');
});

test('connector settings clean to memory off by default on both sides', () => {
  assert.deepEqual(cleanSettings('cx-oura', {}), { memory: false, since: null, priority: 'normal', backup: true });
  assert.equal(cleanSettings('cx-oura', { memory: true }).memory, true);
  assert.equal(cleanSettings('garmin', {}, describedView('garmin', LISTED('garmin'))).memory, false);
  assert.equal(cleanSettings('telegram', {}).memory, true);
  assert.equal(isConnector('cx-my-weather'), true);
  assert.equal(isConnector('cx-'), false);
  assert.equal(isConnector('calendar'), false);
});

test('a described source offers what it offered before it moved into its description, whatever the host runs', () => {
  const s = new Sources({ dir: dir() });
  assert.ok(MOVED.length > 0);
  for (const id of MOVED) {
    assert.equal(LEGACY_SPEC[id], undefined, `${id} is not written here any more`);
    assert.ok(DESCRIBED[id], `${id} ships in connectors/source-views.json`);
    for (const listed of [true, false]) {
      const want = (!listed && gold(id).viewUnlisted) || gold(id).view;
      const status = { sources: listed ? { [id]: LISTED(id) } : { [id]: {} } };
      const got = s.specOf(id, status);
      assert.deepEqual(withoutConnector(got), want, `${id} (${listed ? 'listed' : 'unlisted'})`);
      assert.equal(isConnector(id, got), !!gold(id).memoryImport, `${id}: a connector's`);
    }
    // an older host (no entry for it at all, or no status) still shows it, as the registry does not list it
    const older = (!gold(id).memoryImport && gold(id).view) || gold(id).viewUnlisted || gold(id).view;
    assert.deepEqual(withoutConnector(s.specOf(id, { sources: {} })), older, `${id}: with an older host`);
    assert.deepEqual(withoutConnector(s.specOf(id, null)), older, `${id}: with no host status`);
  }
});

// ---- state: the one place every app reads a source's memory state (docs/API.md "Memory sources")

const CLOCK = /\b\d{1,2}:\d{2}\b|\b\d{4}-\d{2}-\d{2}\b|\b\d{1,2} (Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Oct|Nov|Dec)\b/;
const JARGON = /namespace|episode|by hand|as written|\bgraph\b|\.py\b|\bHTTP\b|status \d|exit|\bjob\b/i;

test('state: every source has one, in the documented shape, its words plain and time-free', async () => {
  const s = new Sources({ dir: dir(), graphs: fakeGraphs(), clock: () => NOW });
  const all = (await s.list()).sources;
  assert.ok(all.length >= 5);
  for (const x of all) {
    const st = x.state;
    assert.ok(FEEDS.includes(st.feed), `${x.id}: ${st.feed}`);
    assert.ok(['conversation', 'thread', 'meeting', 'day', 'note', 'item'].includes(st.unit), x.id);
    assert.equal(st.count, x.episodes, `${x.id}: one count, the graph's`);
    assert.equal(st.checkedAt, Date.parse(HEALTH.generatedAt) / 1000);
    // what this module writes; the descriptions' own notes are checked with every UI string (tests/test_ui_words.py)
    const own = Object.hasOwn(LEGACY_SPEC, x.id) ? x.notes : [];
    for (const text of [st.why, st.fix?.label, x.behind?.text, ...own].filter(Boolean)) {
      assert.doesNotMatch(text, CLOCK, `${x.id}: "${text}" carries a date or a clock time: send a field`);
      assert.doesNotMatch(text, JARGON, `${x.id}: "${text}"`);
    }
  }
  const by = Object.fromEntries(all.map((x) => [x.id, x.state]));
  assert.deepEqual([by.telegram.on, by.telegram.feed, by.telegram.unit], [true, 'current', 'conversation']);
  assert.equal(by.telegram.newest, Date.parse('2026-11-25T20:00:00Z') / 1000);
  assert.deepEqual([by.whatsapp.feed, by.calendar.feed, by.calendar.on, by.other.feed], ['behind', 'direct', null, 'on_save']);
});

test('state: on agrees with the switch, whatever the graph says; nothing in memory says why', async () => {
  const off = new Sources({ dir: dir(), graphs: fakeGraphs(), clock: () => NOW });
  await off.update('telegram', { memory: false });
  const tg = (await off.list()).sources.find((x) => x.id === 'telegram');
  assert.deepEqual([tg.state.on, tg.state.feed, tg.status], [false, 'off', 'off']);
  // on, fed by a job that ran, nothing in the graph (the Garmin case): waiting, with the reason, never "manual"
  const spec = { memory: { feed: true } };
  const base = { id: 'cx-x', episodes: 0, memory: { on: true, canFeedNow: true }, actions: {} };
  const ran = stateOf(base, { spec, host: { memory: { last: { at: 100, ok: true }, plan: { every: 1800 } } }, cat: { status: 'manual' }, now: 1000 });
  assert.deepEqual([ran.on, ran.feed, ran.count, ran.unit], [true, 'waiting', 0, 'day']);
  assert.match(ran.why, /found nothing to add/);
  assert.deepEqual([ran.schedule, ran.nextRun], [{ every: 1800 }, 1900]);
  const never = stateOf(base, { spec, host: {}, cat: null, now: 1000 });
  assert.match(never.why, /first run has not happened/);
  const failed = stateOf({ ...base, episodes: 5 }, { spec, host: { memory: { last: { at: 100, ok: false, message: 'It ran too long and was stopped.' } } }, now: 1000 });
  assert.deepEqual([failed.feed, failed.lastRun], ['failed', { at: 100, ok: false, reason: 'It ran too long and was stopped.' }]);
  const running = stateOf({ ...base, episodes: 5 }, { spec, host: { memory: { last: { at: 900, ok: true, running: true } } }, now: 1000 });
  assert.deepEqual([running.feed, running.runningSince], ['running', 900]);
  // a run that waits for the memory cap is paused, never "running" (scripts/job_view.py: doctor and health say so too)
  const paused = stateOf({ ...base, episodes: 5 }, { spec, host: { memory: { last: { at: 900, ok: true, running: false,
    paused: { until: 5000, why: 'the subscription cap holds the feeders' } } } }, now: 1000 });
  assert.deepEqual([paused.feed, paused.runningSince], ['behind', null]);
  assert.equal(paused.why, 'Paused: the subscription cap holds the feeders. It goes on by itself when the cap allows.');
});

test('state: daily run times are epochs for the next 24 hours, rolled on from what the host wrote', () => {
  const now = 1_000_000;
  assert.deepEqual(planAt({ daily: [now - 10, now + 3600] }, now), { daily: [now + 3600, now - 10 + 86_400] });
  assert.deepEqual(planAt({ daily: [now - 3 * 86_400 + 60] }, now), { daily: [now + 60] });
  assert.deepEqual(planAt({ every: 1800 }, now), { every: 1800 });
  assert.equal(planAt({ daily: [] }, now), null);
  assert.equal(planAt('daily at 12:00', now), null);
});

test('state: a source with history still to read in is never up to date (the memory import\'s backlog)', async () => {
  const imp = (over) => ({ view: () => ({ state: 'importing', continuous: false, next_run: NOW / 1000 + 3600, live: { sending: [] },
    sources: [{ id: 'telegram', total: 12000, done: 3000 }, { id: 'gmail', total: 4600, done: 4600 }], ...over }) });
  const at = async (over) => {
    const all = (await new Sources({ dir: dir(), graphs: fakeGraphs(), memoryImport: imp(over), clock: () => NOW }).list()).sources;
    return Object.fromEntries(all.map((x) => [x.id, x.state]));
  };
  let st = await at({ live: { sending: [{ source: 'telegram', passes: 1, episodes: 40 }] } });
  assert.deepEqual([st.telegram.feed, st.gmail.feed], ['running', 'current'], 'fed now; the one read in fully is up to date');
  assert.match(st.telegram.why, /^25% of its history is in memory; the rest is being read in now\.$/);
  st = await at({ continuous: true });
  assert.equal(st.telegram.feed, 'running', 'a continuous import goes on round after round');
  st = await at({ state: 'paused', paused_until: NOW / 1000 + 600, paused_reason: 'cap' });
  assert.deepEqual([st.telegram.feed, st.gmail.feed], ['behind', 'current']);
  assert.match(st.telegram.why, /waits while your memory import is paused/);
  st = await at({ state: 'stalled', stalled_since: NOW / 1000 - 86_400 * 2 });
  assert.equal(st.telegram.feed, 'behind');
  assert.match(st.telegram.why, /has stopped/);
  st = await at({});
  assert.deepEqual([st.telegram.feed, st.telegram.nextRun], ['behind', NOW / 1000 + 3600], 'between runs: behind, with the next run');
  for (const s of Object.values(st)) if (s.why) assert.doesNotMatch(s.why, CLOCK);
  st = await at({ sources: [{ id: 'telegram', total: 10000, done: 9995 }] });
  assert.match(st.telegram.why, /^99% of its history/, 'never "100%" while some is left');
  st = await at({ sources: [{ id: 'telegram', total: 12000, done: 12000 }] });
  assert.equal(st.telegram.feed, 'current', 'all of it read in, nothing due: up to date');
  st = (await new Sources({ dir: dir(), graphs: fakeGraphs(), clock: () => NOW }).list()).sources.find((x) => x.id === 'telegram').state;
  assert.equal(st.feed, 'current', 'no memory import here: the graph alone decides');
});

test('meetings row: transcription out of credits is said plainly, and goes away when credits are back', async () => {
  const health = { ...HEALTH, catalog: [...HEALTH.catalog, { id: 'meetings', label: 'Meetings', status: 'ok', episodes: 40, oldest: '2026-01-01T00:00:00Z', newest: '2026-11-25T00:00:00Z', how: 'From the phone.' }] };
  const status = { ...STATUS, sources: { ...STATUS.sources, meetings: { memory: { schedule: 'hourly', last: { at: 1, ok: true, running: false, message: '' } } } } };
  let answer = { outOfCredits: true, waiting: 4, reason: 'The transcription service has run out of credits.' };
  let asked = 0;
  let t = NOW;
  const s = new Sources({ dir: dir(status), graphs: fakeGraphs({ health }), clock: () => t, transcription: async () => { asked += 1; return answer; } });
  let m = await s.one('meetings');
  assert.equal(m.state.feed, 'behind');
  assert.match(m.state.why, /^Transcription has run out of credits: 4 recordings wait/);
  assert.doesNotMatch(m.state.why, /\d{1,2}:\d\d|20\d\d/, 'no date or clock time in the sentence');
  assert.notEqual((await s.one('telegram')).state.feed, 'behind', 'only the meetings row');
  answer = { outOfCredits: false, waiting: 0, reason: null };
  m = await s.one('meetings');
  assert.equal(m.state.feed, 'behind', 'a minute-fresh answer is kept');
  assert.equal(asked, 1);
  t += 61_000;
  await s.one('meetings');           // refreshed behind the answer
  await new Promise((resolve) => setImmediate(resolve));
  m = await s.one('meetings');
  assert.notEqual(m.state.feed, 'behind');
  assert.equal(asked, 2);
});

test('meetings row: no meetings service, or it fails, never breaks Data health', async () => {
  const health = { ...HEALTH, catalog: [...HEALTH.catalog, { id: 'meetings', label: 'Meetings', status: 'ok', episodes: 40, oldest: '', newest: '2026-11-25T00:00:00Z', how: '' }] };
  const s = new Sources({ dir: dir(), graphs: fakeGraphs({ health }), clock: () => NOW, transcription: async () => { throw new Error('down'); } });
  assert.notEqual((await s.one('meetings')).state.feed, 'behind');
  assert.equal(stateOf({ id: 'meetings', memory: { on: true } }, { spec: LEGACY_SPEC.meetings, now: NOW / 1000, transcription: { outOfCredits: true, waiting: 1 } }).why,
    'Transcription has run out of credits: 1 recording waits and is tried again every hour, so new meetings come in once credits are topped up.');
});

test('WhatsApp behind (2026-12-10): a paused feed says so; a failure ends with one period; a partial import names its phone', async () => {
  const wa = (backup) => dir({ ...STATUS, sources: { ...STATUS.sources, whatsapp: { ...STATUS.sources.whatsapp, backup: { ...STATUS.sources.whatsapp.backup, ...backup } } } });
  const failed = { last: { at: 1, ok: false, running: false, message: 'It stopped with an error.' } };
  const paused = { view: () => ({ state: 'paused', paused_until: NOW / 1000 + 5 * 86_400, paused_reason: 'subscription', continuous: false,
    live: { sending: [] }, sources: [{ id: 'whatsapp', total: 51325, done: 47149 }] }) };
  const one = (d, memoryImport = null) => new Sources({ dir: d, graphs: fakeGraphs(), memoryImport, clock: () => NOW }).one('whatsapp');
  let s = await one(wa(failed), paused);
  assert.equal(s.behind.reason, 'paused', 'the feed waits: that is why memory is behind, not the backup');
  assert.equal(s.behind.text, 'Feeding into memory is paused: this week\'s share of your subscription for memory imports is used up. What is backed up goes in by itself when it resumes.');
  assert.equal(s.behind.until, NOW / 1000 + 5 * 86_400, 'the time goes as a field');
  assert.equal(s.behind.fix, null, 'no button pretends to fix a cap');
  assert.equal(s.state.why, s.behind.text);
  s = await one(wa(failed));
  assert.equal(s.behind.text, 'The last backup failed: It stopped with an error.');
  s = await one(wa({ last: { at: 1, ok: false, running: false, message: 'It failed' } }));
  assert.equal(s.behind.text, 'The last backup failed: It failed.');
  s = await one(wa({ last: { at: 1, ok: false, running: false, message: '' } }));
  assert.equal(s.behind.text, 'The last backup failed.');
  s = await one(wa({ last: { at: 1, ok: true, running: false, message: 'Imported 2 of 3 phones; +0303\'s backup is still uploading from the phone.' } }), paused);
  assert.match(s.behind.text, /^Feeding into memory is paused: .* The last backup: Imported 2 of 3 phones; \+0303's backup is still uploading from the phone\.$/);
  for (const x of [s]) assert.doesNotMatch(x.behind.text, /\.\./);
});

test('Gmail account backup switches require a capable host and preserve other choices', async () => {
  const d = dir();
  const s = new Sources({ dir: d, graphs: fakeGraphs(), clock: () => NOW });
  const put = (label, enabled) => s.update('gmail', { backupAccount: { label, enabled } });
  assert.equal((await s.one('gmail')).backup.accountChoices, undefined);
  await assert.rejects(put('a', false), /linked Gmail/);
  const file = s.file('status.json');
  const st = JSON.parse(fs.readFileSync(file, 'utf8'));
  st.sources.gmail.backup.accountSelection = true;
  st.sources.gmail.backup.accounts.push({ label: 'b', email: 'b@x.org' });
  s.write(file, st);
  await assert.rejects(put('unknown', false), /linked Gmail/);
  await assert.rejects(put('a', 'false'), /linked Gmail/);
  await assert.rejects(s.update('calendar', { backupAccount: { label: 'a', enabled: false } }), /linked Gmail/);
  await put('b', false);
  await put('a', false);
  await s.update('gmail', { backup: false });
  await s.update('gmail', { backup: true });
  const r = await put('a', true);
  assert.deepEqual(r.backup.accountChoices, [{ label: 'a', email: 'a@x.org', enabled: true },
    { label: 'b', email: 'b@x.org', enabled: false }]);
  assert.deepEqual(r.backup.accounts, ['a@x.org', 'b@x.org']);
  assert.equal(r.memory.on, true);
});
