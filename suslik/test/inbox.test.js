// SPDX-License-Identifier: AGPL-3.0-only
import { test } from 'node:test';
import assert from 'node:assert/strict';
import crypto from 'node:crypto';
import fs from 'node:fs';
import os from 'node:os';
import path from 'node:path';
import { openDb, Store } from '../src/db.js';
import { Auth, totpAt } from '../src/auth.js';
import { Bridge } from '../src/bridge.js';
import { Inbox } from '../src/inbox.js';
import { buildServer, buildBotServer } from '../src/server.js';
import { loadConfig } from './test-config.js';
import { FakeOpenClaw } from './fake-openclaw.js';

const SECRET = Buffer.from('12345678901234567890');
const settle = async () => { for (let i = 0; i < 20; i++) await new Promise((r) => setTimeout(r, 0)); };

test('inbox validates, dedupes and rate-limits', () => {
  let now = 1_800_000_000_000;
  const inbox = new Inbox({ db: openDb(':memory:'), clock: () => now, limits: { minute: 3, hour: 5 } });
  assert.throws(() => inbox.create(1, {}), /title/);
  assert.throws(() => inbox.create(1, { title: 'x', target: 'javascript:alert(1)' }), /target/);
  assert.throws(() => inbox.create(1, { title: 'x', actions: [{ id: 'a' }] }), /label/);
  assert.throws(() => inbox.create(1, { title: 'x', expiresAt: now / 1000 - 5 }), /future/);
  const a = inbox.create(1, { title: 'Summary ready', body: 'The **sync**', kind: 'meeting', target: 'suslik://meeting/rec-1', dedupeKey: 'sum-rec-1' });
  assert.equal(a.created, true);
  const again = inbox.create(1, { title: 'Summary ready (again)', dedupeKey: 'sum-rec-1' });
  assert.equal(again.created, false);
  assert.equal(again.item.id, a.item.id, 'same dedupeKey: the same notification, no second push');
  inbox.create(1, { title: 'b' });
  inbox.create(1, { title: 'c' });
  assert.throws(() => inbox.create(1, { title: 'd' }), /too many/, 'per-minute limit');
  now += 61_000;
  inbox.create(1, { title: 'd' });
  inbox.create(1, { title: 'e' });
  assert.throws(() => inbox.create(1, { title: 'f' }), /too many/, 'per-hour limit');
  const list = inbox.list(1);
  assert.equal(list.items.length, 5);
  assert.equal(list.unread, 5);
  assert.equal(list.items[0].title, 'e', 'newest first');
  inbox.markRead(1, a.item.id);
  inbox.dismiss(1, list.items[0].id);
  assert.equal(inbox.list(1).items.length, 4);
  assert.equal(inbox.list(1).unread, 3);
  assert.throws(() => inbox.get(2, a.item.id), /not found/, 'per account');
});

test('bot endpoint: secret required; a new notification is delivered once', async () => {
  const inbox = new Inbox({ db: openDb(':memory:') });
  const delivered = [];
  const bot = buildBotServer({ inbox, token: 'bot-secret', deliver: async (u, item) => { delivered.push([u, item.id]); } });
  assert.equal((await bot.inject({ method: 'POST', url: '/internal/notify', payload: { title: 'x' } })).statusCode, 401);
  assert.equal((await bot.inject({ method: 'POST', url: '/internal/notify', headers: { authorization: 'Bearer nope' }, payload: { title: 'x' } })).statusCode, 401);
  const h = { authorization: 'Bearer bot-secret' };
  const r = await bot.inject({ method: 'POST', url: '/internal/notify', headers: h, payload: { title: 'Test: proactive', dedupeKey: 'k' } });
  assert.equal(r.statusCode, 200);
  assert.equal(r.json().created, true);
  const dup = await bot.inject({ method: 'POST', url: '/internal/notify', headers: h, payload: { title: 'Test: proactive', dedupeKey: 'k' } });
  assert.equal(dup.json().created, false);
  assert.deepEqual(delivered, [[1, r.json().id]], 'no second push for a duplicate');
  assert.equal((await bot.inject({ method: 'POST', url: '/internal/notify', headers: h, payload: { title: '' } })).statusCode, 400);
});

test('app: open with a target, or a chat seeded with the notification that gives the bot its context', async () => {
  const tmp = fs.mkdtempSync(path.join(os.tmpdir(), 'suslik-inbox-'));
  const config = loadConfig({ SUSLIK_PACE_MS: '0', SUSLIK_SECRET_KEY: crypto.randomBytes(32).toString('hex'), SUSLIK_DATA_DIR: tmp, SUSLIK_BOT_TOKEN: 'x' });
  const db = openDb(':memory:');
  const store = new Store(db);
  const auth = new Auth({ db, config });
  auth.setPassword('owner password 123');
  auth.setTotpSecret(SECRET);
  const oc = new FakeOpenClaw();
  const bridge = new Bridge({ store, oc, config });
  const inbox = new Inbox({ db });
  const app = buildServer({ config, auth, bridge, store, inbox });
  oc.connect();
  await settle();
  const login = await app.inject({ method: 'POST', url: '/api/v1/auth/login', payload: { password: 'owner password 123', totp: totpAt(SECRET, Math.floor(Date.now() / 30_000)) } });
  const h = { authorization: `Bearer ${login.json().token}` };

  const withTarget = inbox.create(1, { title: 'Voice to name', target: 'suslik://person/p_1' }).item;
  const o1 = await app.inject({ method: 'POST', url: `/api/v1/inbox/${withTarget.id}/open`, headers: h });
  assert.deepEqual(o1.json(), { target: 'suslik://person/p_1' });
  // a settings page (Telegram signed the server out: Settings ▸ Connections, connect.js checkSignins)
  const toSettings = inbox.create(1, { title: 'Sign in again', target: 'suslik://settings/connections' }).item;
  assert.deepEqual((await app.inject({ method: 'POST', url: `/api/v1/inbox/${toSettings.id}/open`, headers: h })).json(), { target: 'suslik://settings/connections' });
  assert.throws(() => inbox.create(1, { title: 'x', target: 'suslik://settings/../../etc' }), /target/);

  const plain = inbox.create(1, { title: 'Your flight is tomorrow', body: 'Check in opens at 10:00.', actions: [{ id: 'snooze', label: 'Snooze 1h' }] }).item;
  const o2 = (await app.inject({ method: 'POST', url: `/api/v1/inbox/${plain.id}/open`, headers: h })).json();
  assert.ok(o2.chatId);
  const chat = bridge.listChats(1).find((c) => c.id === o2.chatId);
  assert.match(chat.lastMessage.text, /Your flight is tomorrow/);
  assert.equal(chat.lastMessage.role, 'assistant');
  assert.equal((await app.inject({ method: 'POST', url: `/api/v1/inbox/${plain.id}/open`, headers: h })).json().chatId, o2.chatId, 'the same chat every time');
  assert.equal(inbox.get(1, plain.id).read, true);

  const reply = await app.inject({ method: 'POST', url: `/api/v1/inbox/${plain.id}/reply`, headers: h, payload: { text: 'Remind me at 9' } });
  assert.equal(reply.statusCode, 200, reply.body);
  const sends = oc.calls.filter((c) => c.method === 'chat.send');
  assert.match(sends.at(-1).params.message, /notification[\s\S]*Your flight is tomorrow[\s\S]*Remind me at 9/, 'the bot gets the notification as context');
  const action = await app.inject({ method: 'POST', url: `/api/v1/inbox/${plain.id}/action`, headers: h, payload: { actionId: 'snooze' } });
  assert.equal(action.statusCode, 200, action.body);
  const last = oc.calls.filter((c) => c.method === 'chat.send').at(-1).params.message;
  assert.equal(last, '[action: Snooze 1h]', 'later messages are plain (context was given once)');
  assert.equal((await app.inject({ method: 'POST', url: `/api/v1/inbox/${plain.id}/action`, headers: h, payload: { actionId: 'nope' } })).statusCode, 400);

  const listed = (await app.inject({ method: 'GET', url: '/api/v1/inbox', headers: h })).json();
  assert.equal(listed.items.length, 3);
});
