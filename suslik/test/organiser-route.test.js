// SPDX-License-Identifier: AGPL-3.0-only

// POST /api/v1/organiser/approve answers at once: 202 while the chats are archived in the background (the organiser's
// own guards in organiser-guards.js prove approve() does not wait for them), 200 when nothing runs.
import { test } from 'node:test';
import assert from 'node:assert/strict';
import crypto from 'node:crypto';
import fs from 'node:fs';
import os from 'node:os';
import path from 'node:path';
import { openDb, Store } from '../src/db.js';
import { Auth } from '../src/auth.js';
import { Bridge } from '../src/bridge.js';
import { buildServer } from '../src/server.js';
import { loadConfig } from './test-config.js';
import { FakeOpenClaw } from './fake-openclaw.js';

test('approve answers 202 while the archiving runs, 200 when nothing does', async (ctx) => {
  const config = loadConfig({ SUSLIK_PACE_MS: '0', SUSLIK_SECRET_KEY: crypto.randomBytes(32).toString('hex'), SUSLIK_APP_DIR: fs.mkdtempSync(path.join(os.tmpdir(), 'suslik-org-')) });
  const db = openDb(':memory:');
  const store = new Store(db);
  const auth = new Auth({ db, config });
  const bridge = new Bridge({ store, oc: new FakeOpenClaw(), config });
  let next = null;
  const seen = [];
  const organiser = { approve: async (userId, body) => { seen.push(body); return next; }, view: () => ({}) };
  const app = buildServer({ config, auth, bridge, store, organiser });
  ctx.after(() => app.close());
  const headers = { authorization: `Bearer ${auth.issueToken('Pixel').token}` };
  const post = (payload) => app.inject({ method: 'POST', url: '/api/v1/organiser/approve', headers, payload });
  next = { approved: true, archiving: { count: 12, done: 0, archived: 0, failed: false, reason: '', text: 'Archiving 12 chats…' } };
  let r = await post({ exclude: [7] });
  assert.equal(r.statusCode, 202);
  assert.equal(r.json().archiving.text, 'Archiving 12 chats…');
  assert.deepEqual(seen.at(-1), { exclude: [7] });
  next = { approved: true, archiving: null, note: { run: 1, count: 12 } };
  r = await post({});
  assert.equal(r.statusCode, 200);
  next = { approved: true, archiving: { count: 12, done: 2, archived: 2, failed: true, reason: 'x', text: 'Archived 2 of 12 chats: x' } };
  r = await post({});
  assert.equal(r.statusCode, 200, 'stopped by a failure: nothing runs');
});

test('tidy, level, undo of the last job and the dry run reach the organiser', async (ctx) => {
  const config = loadConfig({ SUSLIK_PACE_MS: '0', SUSLIK_SECRET_KEY: crypto.randomBytes(32).toString('hex'), SUSLIK_APP_DIR: fs.mkdtempSync(path.join(os.tmpdir(), 'suslik-org-')) });
  const db = openDb(':memory:');
  const store = new Store(db);
  const auth = new Auth({ db, config });
  const bridge = new Bridge({ store, oc: new FakeOpenClaw(), config });
  const seen = [];
  const organiser = {
    view: () => ({}),
    tidy: async (u) => { seen.push(['tidy', u]); return { preview: { count: 3, manual: true } }; },
    setLevel: (u, level) => { seen.push(['level', level]); return level === 'aggressive' ? { level } : null; },
    undo: async (u, o) => { seen.push(['undo', o]); return {}; },
    dryRun: async (u, level) => { seen.push(['dry', level]); return { level, archive: 0, counts: {} }; },
  };
  const app = buildServer({ config, auth, bridge, store, organiser });
  ctx.after(() => app.close());
  const headers = { authorization: `Bearer ${auth.issueToken('Pixel').token}` };
  let r = await app.inject({ method: 'POST', url: '/api/v1/organiser/tidy', headers });
  assert.equal(r.statusCode, 200);
  assert.equal(r.json().preview.count, 3);
  r = await app.inject({ method: 'PUT', url: '/api/v1/organiser/level', headers, payload: { level: 'aggressive' } });
  assert.equal(r.json().level, 'aggressive');
  r = await app.inject({ method: 'PUT', url: '/api/v1/organiser/level', headers, payload: { level: 'wild' } });
  assert.equal(r.statusCode, 400);
  await app.inject({ method: 'POST', url: '/api/v1/organiser/undo', headers, payload: { job: true } });
  assert.deepEqual(seen.find((s) => s[0] === 'undo')[1], { run: undefined, chatId: undefined, job: true });
  r = await app.inject({ method: 'GET', url: '/api/v1/organiser/dry-run?level=normal', headers });
  assert.equal(r.json().level, 'normal');
});
