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
import { FakeOpenClaw } from './fake-openclaw.js';
import { MemoryImport, memoryImportView, NOTHING, parseCap } from '../src/memory-import.js';

const SECRET = Buffer.from('12345678901234567890');
const NOW = 1795620000;
const IMPORTING = {
  state: 'importing', ai: 'api-key', cap: { usd: 5, period: 'day' },
  sources: [{ id: 'telegram', total: 2000, done: 400 }, { id: 'gmail', total: 1000, done: 0 }],
  episodes: { total: 3000, done: 400, left: 2600 }, estimate: { seconds: 2246400, usd: 130 },
  spent: { usd: 1.2, period: 'day' }, paused_until: null, paused_reason: null, stalled_since: null,
  last_episode_at: NOW - 30, next_run: NOW + 3600, continuous: false,
  live: { sending: [{ source: 'telegram', passes: 3, episodes: 41, day: '2026-11-26' }], last_episode_at: NOW - 30,
    per_hour: { last_hour: 52, last_day: 12.5 }, updated: NOW - 20 },
  updated: NOW - 60,
  problem: null,
};

test('the status file is served as written', () => {
  assert.deepEqual(memoryImportView(IMPORTING, NOW), IMPORTING);
});

test('a feeder going on round after round is continuous, with no next run', () => {
  const going = memoryImportView({ ...IMPORTING, continuous: true, next_run: NOW + 3600 }, NOW);
  assert.equal(going.continuous, true);
  assert.equal(going.next_run, null);
  assert.equal(memoryImportView({ ...IMPORTING, continuous: 'yes' }, NOW).continuous, false);
  assert.equal(memoryImportView({ ...IMPORTING, state: 'done', continuous: true }, NOW).continuous, false);
});

test('a pause shows until its time, then reads as importing', () => {
  const paused = { ...IMPORTING, state: 'paused', paused_until: NOW + 3600, paused_reason: 'cap' };
  assert.deepEqual(memoryImportView(paused, NOW), paused);
  const over = memoryImportView(paused, NOW + 3600);
  assert.equal(over.state, 'importing');
  assert.equal(over.paused_until, null);
  assert.equal(over.paused_reason, null);
});

test('a stalled import says since when, and no time left', () => {
  const stalled = { ...IMPORTING, state: 'stalled', stalled_since: NOW - 6 * 86400, estimate: { seconds: null, usd: 130 }, live: null };
  assert.deepEqual(memoryImportView(stalled, NOW), stalled);
  assert.equal(memoryImportView({ ...IMPORTING, stalled_since: NOW - 86400 }, NOW).stalled_since, null);
});

test('the live view carries only sources, counts and days', () => {
  const v = memoryImportView({ ...IMPORTING, live: { sending: [{ source: 'telegram', passes: 1, episodes: 2, day: 'Somebody', chat: 'x' }, { source: '../x' }], per_hour: {} } }, NOW);
  assert.deepEqual(v.live, { sending: [{ source: 'telegram', passes: 1, episodes: 2, day: null }], last_episode_at: null,
    per_hour: { last_hour: 0, last_day: 0 }, updated: null });
});

test('no file, a broken one or unknown fields give nothing to show', () => {
  // nothing to show always says why (3.7: not set up, not counted yet, unreadable are not "nothing to do")
  assert.deepEqual(memoryImportView(null, NOW), { ...NOTHING, problem: 'unreadable' });
  assert.deepEqual(memoryImportView(null, NOW, 'not_counted_yet'), { ...NOTHING, problem: 'not_counted_yet' });
  assert.deepEqual(memoryImportView({ state: 'exploded' }, NOW), { ...NOTHING, problem: 'unreadable' });
  const odd = memoryImportView({ ...IMPORTING, sources: [{ id: '../x', total: 1, done: 1 }, { id: 'gmail', total: 5, done: 9 }],
    cap: { usd: 5, period: 'week' }, paused_reason: 'whim', secret: 'x' }, NOW);
  assert.deepEqual(odd.sources, [{ id: 'gmail', total: 5, done: 5 }]);
  assert.equal(odd.cap, null);
  assert.equal(odd.secret, undefined);
});

async function setup (dir, capFile = '', ai = '') {
  const config = loadConfig({ SUSLIK_PACE_MS: '0', SUSLIK_SECRET_KEY: crypto.randomBytes(32).toString('hex'), SUSLIK_MEMORY_IMPORT_DIR: dir });
  const db = openDb(':memory:');
  const store = new Store(db);
  const auth = new Auth({ db, config });
  auth.setPassword('owner password 123');
  auth.setTotpSecret(SECRET);
  const bridge = new Bridge({ store, oc: new FakeOpenClaw(), config });
  const app = buildServer({ config, auth, bridge, store, memoryImport: new MemoryImport({ dir, capFile, ai, clock: () => NOW * 1000 }) });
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

test('GET /api/v1/memory-import: the owner only, never cached', async () => {
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), 'mi-'));
  const { app, owner, tester } = await setup(dir);
  let r = await app.inject({ url: '/api/v1/memory-import', headers: owner });
  assert.equal(r.statusCode, 200);
  assert.deepEqual(r.json(), { ...NOTHING, problem: 'not_counted_yet' });   // nothing written yet: nothing, and why
  fs.writeFileSync(path.join(dir, 'status.json'), JSON.stringify(IMPORTING));
  r = await app.inject({ url: '/api/v1/memory-import', headers: owner });
  assert.deepEqual(r.json(), IMPORTING);
  assert.equal(r.headers['cache-control'], 'private, no-cache', 'kept by the apps, asked again before use (conditional.js)');
  assert.equal((await app.inject({ url: '/api/v1/memory-import', headers: { ...owner, 'if-none-match': r.headers.etag } })).statusCode, 304);
  assert.equal((await app.inject({ url: '/api/v1/memory-import', headers: tester })).statusCode, 403);
  assert.equal((await app.inject({ url: '/api/v1/memory-import' })).statusCode, 401);
});

test('the cap: owner only, off without its file, then read and set by the kind of AI, checked', async () => {
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), 'mi-'));
  const off = await setup(dir);
  assert.equal((await off.app.inject({ url: '/api/v1/memory-import/cap', headers: off.owner })).statusCode, 501);
  const capFile = path.join(dir, 'owner-cap.json');
  const { app, owner, tester } = await setup(dir, capFile, 'subscription');
  const get = () => app.inject({ url: '/api/v1/memory-import/cap', headers: owner });
  const put = (payload, who = owner) => app.inject({ method: 'PUT', url: '/api/v1/memory-import/cap', headers: who, payload });
  assert.equal((await app.inject({ url: '/api/v1/memory-import/cap' })).statusCode, 401);
  assert.equal((await app.inject({ url: '/api/v1/memory-import/cap', headers: tester })).statusCode, 403);
  assert.equal((await put({ share: 0.35 }, tester)).statusCode, 403);
  // a subscription, nothing counted yet, nothing set: the setup's default share, the setup page's choices
  let v = (await get()).json();
  assert.equal(v.mode, 'subscription');
  assert.deepEqual(v.cap, { share: 0.2 });
  assert.equal(v.source, 'default');
  assert.deepEqual(v.choices.shares, [0.1, 0.2, 0.35, 0.5]);
  for (const bad of [{ share: 0 }, { share: 1 }, { share: 0.355 }, { share: 'x' }, { usd: 5, period: 'day' }]) {
    const r = await put(bad);
    assert.equal(r.statusCode, 400, JSON.stringify(bad));
    assert.match(r.json().error, /1 to 99 %/);
  }
  assert.ok(!fs.existsSync(capFile), 'nothing written by a refusal');
  let r = await put({ share: 0.35 });
  assert.equal(r.statusCode, 200, r.body);
  assert.deepEqual(r.json().cap, { share: 0.35 });
  assert.equal(r.json().source, 'owner');
  const written = JSON.parse(fs.readFileSync(capFile, 'utf8'));
  assert.equal(written.cap, '35%');          // what memory_import.py and subscription_cap.py read
  assert.deepEqual(parseCap(written.cap), { share: 0.35 });
  // an API key: dollars a day or a month; the status says which AI, and the estimate it counted comes with the cap
  fs.writeFileSync(path.join(dir, 'status.json'), JSON.stringify(IMPORTING));
  v = (await get()).json();
  assert.equal(v.mode, 'api-key');
  assert.deepEqual(v.cap, { usd: 5, period: 'day' }, 'a share is no cap for an API key: the setup\'s');
  assert.equal(v.source, 'setup');
  assert.deepEqual(v.estimate, { seconds: 2246400, usd: 130, cap: { usd: 5, period: 'day' } });
  assert.equal(v.episodesLeft, 2600);
  for (const bad of [{ usd: 0, period: 'day' }, { usd: 2.5, period: 'day' }, { usd: 5, period: 'week' }, { share: 0.2 }]) {
    assert.equal((await put(bad)).statusCode, 400, JSON.stringify(bad));
  }
  r = await put({ usd: 40, period: 'month' });
  assert.deepEqual(r.json().cap, { usd: 40, period: 'month' });
  assert.equal(JSON.parse(fs.readFileSync(capFile, 'utf8')).cap, '40/month');
});

test('the overview reflects a saved cap before the next count and invalidates the old ETag', async (t) => {
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), 'mi-'));
  t.after(() => fs.rmSync(dir, { recursive: true, force: true }));
  const { app, owner } = await setup(dir, path.join(dir, 'owner-cap.json'));
  const url = '/api/v1/memory-import';
  const status = path.join(dir, 'status.json');
  const paused = {
    ...IMPORTING, state: 'paused', ai: 'subscription', cap: { share: 0.30 }, spent: { share: 0.30 },
    paused_reason: 'subscription', paused_until: NOW + 3600, estimate: { seconds: 5822, usd: null }, live: null,
  };
  fs.writeFileSync(status, JSON.stringify(paused));
  const first = await app.inject({ url, headers: owner });
  assert.equal(first.json().state, 'paused');
  const changed = await app.inject({ method: 'PUT', url: url + '/cap', headers: owner, payload: { share: 0.85 } });
  assert.equal(changed.statusCode, 200);
  assert.deepEqual(changed.json().estimate, { ...paused.estimate, cap: paused.cap });
  const result = await app.inject({ url, headers: { ...owner, 'if-none-match': first.headers.etag } });
  assert.equal(result.statusCode, 200);
  assert.deepEqual(result.json(), {
    ...paused, cap: { share: 0.85 }, state: 'waiting', paused_until: null, paused_reason: null, next_run: null,
    estimate: { seconds: null, usd: null },
  });
  assert.deepEqual(JSON.parse(fs.readFileSync(status)), paused);
  // A separate stop set by the provider should remain visible.
  fs.writeFileSync(status, JSON.stringify({ ...paused, spent: { share: 0.1 } }));
  assert.equal((await app.inject({ url, headers: owner })).json().state, 'paused');
  fs.writeFileSync(status, JSON.stringify(IMPORTING));
  assert.deepEqual((await app.inject({ url, headers: owner })).json(), IMPORTING);
});

test('changing dollar periods hides stale spend and retains an independent monthly limit', (t) => {
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), 'mi-'));
  t.after(() => fs.rmSync(dir, { recursive: true, force: true }));
  const mi = new MemoryImport({ dir, capFile: path.join(dir, 'owner-cap.json'), clock: () => NOW * 1000 });
  const snapshot = { ...IMPORTING, state: 'paused', paused_reason: 'monthly-limit', paused_until: NOW + 3600 };
  fs.writeFileSync(path.join(dir, 'status.json'), JSON.stringify(snapshot));
  mi.setCap({ usd: 45, period: 'month' });
  assert.deepEqual(mi.view(), {
    ...snapshot, cap: { usd: 45, period: 'month' }, spent: null, estimate: { seconds: null, usd: 130 },
  });
  assert.deepEqual(mi.capView().estimate, { ...IMPORTING.estimate, cap: IMPORTING.cap });
});
