// SPDX-License-Identifier: AGPL-3.0-only

// The push routes: an iPhone registers its APNs token only while Apple push is configured; the admin test reaches it.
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
import { PushService } from '../src/push.js';
import { loadConfig } from './test-config.js';
import { FakeOpenClaw } from './fake-openclaw.js';

const TOKEN = 'AB'.repeat(32);

async function setup (ctx, { apns = null, fcm = null } = {}) {
  const appDir = fs.mkdtempSync(path.join(os.tmpdir(), 'suslik-push-'));
  const config = loadConfig({ SUSLIK_PACE_MS: '0', SUSLIK_SECRET_KEY: crypto.randomBytes(32).toString('hex'), SUSLIK_APP_DIR: appDir });
  const db = openDb(':memory:');
  const store = new Store(db);
  const auth = new Auth({ db, config });
  const bridge = new Bridge({ store, oc: new FakeOpenClaw(), config });
  const push = new PushService({ db, sender: fcm, apns });
  const app = buildServer({ config, auth, bridge, store, push });
  const issued = auth.issueToken('iPhone');
  const phone = { authorization: `Bearer ${issued.token}` };
  const deviceId = db.prepare('SELECT id FROM devices ORDER BY id DESC LIMIT 1').get().id;
  ctx.after(() => app.close());
  return { app, push, phone, deviceId };
}

const req = (t, method, url, payload) => t.app.inject({ method, url, headers: t.phone, payload });

test('without an Apple key the iPhone is told push is off, and nothing is stored', async (ctx) => {
  const t = await setup(ctx);
  assert.deepEqual((await req(t, 'GET', '/api/v1/push')).json(), { fcm: false, apns: false, registered: false });
  const r = await req(t, 'PUT', '/api/v1/push/apns', { token: TOKEN });
  assert.equal(r.statusCode, 501);
  assert.equal(t.push.hasToken(t.deviceId), false);
  assert.equal((await req(t, 'DELETE', '/api/v1/push/apns')).statusCode, 200, 'forgetting is always fine');
});

test('with an Apple key: a hex token registers (lower-cased), a bad one is refused, delete forgets it', async (ctx) => {
  const sent = [];
  const t = await setup(ctx, { apns: { send: async (tok, d) => { sent.push([tok, d.kind]); return 'sent'; } } });
  assert.deepEqual((await req(t, 'GET', '/api/v1/push')).json(), { fcm: false, apns: true, registered: false });
  for (const bad of ['', 'not hex at all', 'ab'.repeat(10), 42]) assert.equal((await req(t, 'PUT', '/api/v1/push/apns', { token: bad })).statusCode, 400, String(bad));
  assert.equal((await req(t, 'PUT', '/api/v1/push/fcm', { token: 'x' })).statusCode, 501, 'Google stays off');
  assert.deepEqual((await req(t, 'PUT', '/api/v1/push/apns', { token: TOKEN })).json(), { registered: true });
  assert.equal(t.push.tokenFor(t.deviceId), TOKEN.toLowerCase());
  assert.equal(t.push.providerFor(t.deviceId), 'apns');
  assert.equal((await req(t, 'GET', '/api/v1/push')).json().registered, true);

  const out = await t.app.notifyTest(t.deviceId);
  assert.equal(out.apns, 'sent');
  assert.deepEqual(out.paths, ['apns']);
  assert.deepEqual(sent, [[TOKEN.toLowerCase(), 'test']]);

  await req(t, 'DELETE', '/api/v1/push/apns');
  assert.equal(t.push.hasToken(t.deviceId), false);
});
