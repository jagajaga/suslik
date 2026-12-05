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
  next = { approved: true, archiving: { count: 39, done: 0, archived: 0, failed: false, reason: '', text: 'Archiving 39 chats…' } };
  let r = await post({ exclude: [7] });
  assert.equal(r.statusCode, 202);
  assert.equal(r.json().archiving.text, 'Archiving 39 chats…');
  assert.deepEqual(seen.at(-1), { exclude: [7] });
  next = { approved: true, archiving: null, note: { run: 1, count: 39 } };
  r = await post({});
  assert.equal(r.statusCode, 200);
  next = { approved: true, archiving: { count: 39, done: 2, archived: 2, failed: true, reason: 'x', text: 'Archived 2 of 39 chats: x' } };
  r = await post({});
  assert.equal(r.statusCode, 200, 'stopped by a failure: nothing runs');
});
