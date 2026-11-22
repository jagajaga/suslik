// SPDX-License-Identifier: AGPL-3.0-only

// Live sockets are pinged; one that stops answering is dropped (owner's Mac, 2026-11-18: a connection that died
// without a close kept "live" on one side and heard nothing: no "Thinking…", no "typing…", no live replies).
import { test } from 'node:test';
import assert from 'node:assert/strict';
import crypto from 'node:crypto';
import fs from 'node:fs';
import os from 'node:os';
import path from 'node:path';
import WebSocket from 'ws';
import { openDb, Store } from '../src/db.js';
import { Auth } from '../src/auth.js';
import { Bridge } from '../src/bridge.js';
import { buildServer } from '../src/server.js';
import { loadConfig } from './test-config.js';
import { FakeOpenClaw } from './fake-openclaw.js';

const BEAT_MS = 100;

async function setup (ctx) {
  const appDir = fs.mkdtempSync(path.join(os.tmpdir(), 'suslik-heartbeat-'));
  const config = loadConfig({ SUSLIK_PACE_MS: '0', SUSLIK_SECRET_KEY: crypto.randomBytes(32).toString('hex'), SUSLIK_APP_DIR: appDir });
  const db = openDb(':memory:');
  const store = new Store(db);
  const auth = new Auth({ db, config });
  const oc = new FakeOpenClaw();
  const bridge = new Bridge({ store, oc, config });
  // Just enough of push.js: which devices have a token, and the server's answer to "is it live?".
  const push = { enabled: true, hasToken: () => true, log: () => {}, onMessage: () => {}, wake: () => {} };
  const app = buildServer({ config, auth, bridge, store, push, heartbeatMs: BEAT_MS });
  oc.connect();
  await app.listen({ port: 0, host: '127.0.0.1' });
  const sockets = [];
  ctx.after(async () => { for (const ws of sockets) ws.terminate(); await app.close(); });
  const device = (name, opts = {}) => {
    const { token, deviceId: id } = auth.issueToken(name);
    const ws = new WebSocket(`ws://127.0.0.1:${app.server.address().port}/api/v1/events`, { headers: { authorization: `Bearer ${token}` }, ...opts });
    sockets.push(ws);
    const got = [];
    let pings = 0;
    let closedAt = null;
    ws.on('message', (d) => got.push(JSON.parse(d).type));
    ws.on('ping', () => { pings++; });
    ws.on('close', () => { closedAt = Date.now(); });
    const open = new Promise((resolve, reject) => { ws.once('open', resolve); ws.once('error', reject); });
    return { ws, id, open, got, pings: () => pings, closedAt: () => closedAt };
  };
  return { app, bridge, push, device };
}

const sleep = (ms) => new Promise((r) => setTimeout(r, ms));

test('a socket that answers pings stays live and keeps hearing events', async (t) => {
  const s = await setup(t);
  const mac = s.device('MacBook');
  await mac.open;
  await sleep(BEAT_MS * 6);
  assert.ok(mac.pings() >= 3, `pinged ${mac.pings()} times`);
  assert.equal(mac.closedAt(), null);
  assert.equal(s.push.isLive(mac.id), true);
  s.bridge.emit('typing', { chatId: 1, active: true }, null);
  await sleep(50);
  assert.ok(mac.got.includes('typing'), mac.got.join(','));
});

test('a socket that stops answering is dropped within two beats, and the device is no longer live', async (t) => {
  const s = await setup(t);
  const t0 = Date.now();
  // A connection gone dead without a close: frames go out, nothing comes back.
  const dead = s.device('MacBook', { autoPong: false });
  const phone = s.device('Pixel');
  await Promise.all([dead.open, phone.open]);
  assert.equal(s.push.isLive(dead.id), true);
  await sleep(BEAT_MS * 4);
  assert.ok(dead.closedAt() !== null, 'the dead socket is still open');
  assert.ok(dead.closedAt() - t0 <= BEAT_MS * 3 + 100, `dropped after ${dead.closedAt() - t0} ms`);
  assert.equal(s.push.isLive(dead.id), false);
  // The other device is untouched.
  assert.equal(phone.closedAt(), null);
  assert.equal(s.push.isLive(phone.id), true);
});
