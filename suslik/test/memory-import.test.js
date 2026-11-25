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
import { MemoryImport, memoryImportView, NOTHING } from '../src/memory-import.js';

const SECRET = Buffer.from('12345678901234567890');
const NOW = 1795620000;
const IMPORTING = {
  state: 'importing', ai: 'api-key', cap: { usd: 5, period: 'day' },
  sources: [{ id: 'telegram', total: 2000, done: 400 }, { id: 'gmail', total: 1000, done: 0 }],
  episodes: { total: 3000, done: 400, left: 2600 }, estimate: { seconds: 2246400, usd: 130 },
  spent: { usd: 1.2, period: 'day' }, paused_until: null, paused_reason: null, updated: NOW - 60,
};

test('the status file is served as written', () => {
  assert.deepEqual(memoryImportView(IMPORTING, NOW), IMPORTING);
});

test('a pause shows until its time, then reads as importing', () => {
  const paused = { ...IMPORTING, state: 'paused', paused_until: NOW + 3600, paused_reason: 'cap' };
  assert.deepEqual(memoryImportView(paused, NOW), paused);
  const over = memoryImportView(paused, NOW + 3600);
  assert.equal(over.state, 'importing');
  assert.equal(over.paused_until, null);
  assert.equal(over.paused_reason, null);
});

test('no file, a broken one or unknown fields give nothing to show', () => {
  assert.deepEqual(memoryImportView(null, NOW), NOTHING);
  assert.deepEqual(memoryImportView({ state: 'exploded' }, NOW), NOTHING);
  const odd = memoryImportView({ ...IMPORTING, sources: [{ id: '../x', total: 1, done: 1 }, { id: 'gmail', total: 5, done: 9 }],
    cap: { usd: 5, period: 'week' }, paused_reason: 'whim', secret: 'x' }, NOW);
  assert.deepEqual(odd.sources, [{ id: 'gmail', total: 5, done: 5 }]);
  assert.equal(odd.cap, null);
  assert.equal(odd.secret, undefined);
});

async function setup (dir) {
  const config = loadConfig({ SUSLIK_PACE_MS: '0', SUSLIK_SECRET_KEY: crypto.randomBytes(32).toString('hex'), SUSLIK_MEMORY_IMPORT_DIR: dir });
  const db = openDb(':memory:');
  const store = new Store(db);
  const auth = new Auth({ db, config });
  auth.setPassword('owner password 123');
  auth.setTotpSecret(SECRET);
  const bridge = new Bridge({ store, oc: new FakeOpenClaw(), config });
  const app = buildServer({ config, auth, bridge, store, memoryImport: new MemoryImport({ dir, clock: () => NOW * 1000 }) });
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
  assert.deepEqual(r.json(), NOTHING);                       // nothing written yet: the apps show nothing
  fs.writeFileSync(path.join(dir, 'status.json'), JSON.stringify(IMPORTING));
  r = await app.inject({ url: '/api/v1/memory-import', headers: owner });
  assert.deepEqual(r.json(), IMPORTING);
  assert.equal(r.headers['cache-control'], 'no-store');
  assert.equal((await app.inject({ url: '/api/v1/memory-import', headers: tester })).statusCode, 403);
  assert.equal((await app.inject({ url: '/api/v1/memory-import' })).statusCode, 401);
});
