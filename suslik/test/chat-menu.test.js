// SPDX-License-Identifier: AGPL-3.0-only

// The chat list's long-press menu on the server: mute, mark as unread, pin, archive (PATCH /api/v1/chats/:id).
import { test } from 'node:test';
import assert from 'node:assert/strict';
import crypto from 'node:crypto';
import fs from 'node:fs';
import os from 'node:os';
import path from 'node:path';
import { openDb, Store } from '../src/db.js';
import { Auth, totpAt } from '../src/auth.js';
import { Bridge } from '../src/bridge.js';
import { buildServer } from '../src/server.js';
import { loadConfig } from './test-config.js';
import { PushService } from '../src/push.js';
import { FakeOpenClaw } from './fake-openclaw.js';
import { until } from './wait.js';

const SECRET = Buffer.from('12345678901234567890');

async function setup (dbPath = ':memory:') {
  const appDir = fs.mkdtempSync(path.join(os.tmpdir(), 'suslik-menu-'));
  const config = loadConfig({ SUSLIK_PACE_MS: '0', SUSLIK_SECRET_KEY: crypto.randomBytes(32).toString('hex'), SUSLIK_APP_DIR: appDir });
  const db = openDb(dbPath);
  const store = new Store(db);
  const auth = new Auth({ db, config });
  auth.setPassword('owner password 123');
  auth.setTotpSecret(SECRET);
  const oc = new FakeOpenClaw();
  const bridge = new Bridge({ store, oc, config });
  const sent = [];
  const push = new PushService({ db, sender: { send: async (t, d) => { sent.push(d); return 'sent'; } } });
  const app = buildServer({ config, auth, bridge, store, push });
  oc.connect();
  await new Promise((r) => setTimeout(r, 10));
  const login = await app.inject({ method: 'POST', url: '/api/v1/auth/login', payload: { password: 'owner password 123', totp: totpAt(SECRET, Math.floor(Date.now() / 30_000)), deviceName: 'phone' } });
  assert.equal(login.statusCode, 200, login.body);
  const { token, device } = login.json();
  const h = { authorization: `Bearer ${token}` };
  return { app, oc, store, bridge, push, sent, h, deviceId: device?.id, db };
}

async function newChat (t, text = 'hello') {
  const made = await t.app.inject({ method: 'POST', url: '/api/v1/chats', headers: t.h, payload: {} });
  assert.equal(made.statusCode, 200, made.body);
  const chat = made.json();
  const sent = await t.app.inject({ method: 'POST', url: `/api/v1/chats/${chat.id}/messages`, headers: t.h, payload: { clientId: crypto.randomUUID(), text } });
  assert.equal(sent.statusCode, 200, sent.body);
  return t.store.chatById(chat.id);
}

/** A fresh finished bot reply in the chat, as OpenClaw reports it. */
async function botReply (t, chatId, text) {
  const row = t.store.chatById(chatId);
  t.oc.push('chat', { runId: `r-${crypto.randomUUID()}`, sessionKey: row.session_key, state: 'final', message: { role: 'assistant', content: [{ type: 'text', text }] } });
  await until(() => t.store.messagesAfter(chatId, 0, 1000).some((m) => m.role === 'assistant' && m.text === text), { what: `the reply "${text}" stored` });
}

const patch = (t, id, payload) => t.app.inject({ method: 'PATCH', url: `/api/v1/chats/${id}`, headers: t.h, payload });
const listed = async (t, id) => (await t.app.inject({ url: '/api/v1/chats', headers: t.h })).json().chats.find((c) => c.id === id);

test('a new chat is neither muted nor marked; the flags are in the list and in the answer', async () => {
  const t = await setup();
  const chat = await newChat(t);
  const before = await listed(t, chat.id);
  assert.equal(before.muted, false);
  assert.equal(before.markedUnread, false);
  const r = await patch(t, chat.id, { muted: true, markedUnread: true });
  assert.equal(r.statusCode, 200, r.body);
  assert.equal(r.json().muted, true);
  assert.equal(r.json().markedUnread, true);
  const after = await listed(t, chat.id);
  assert.equal(after.muted, true);
  assert.equal(after.markedUnread, true);
  const back = await patch(t, chat.id, { muted: false, markedUnread: false });
  assert.equal(back.json().muted, false);
  assert.equal(back.json().markedUnread, false);
});

test('one flag does not touch the others, and a non-boolean changes nothing', async () => {
  const t = await setup();
  const chat = await newChat(t);
  await patch(t, chat.id, { pinned: true, muted: true });
  const r = await patch(t, chat.id, { markedUnread: true });
  assert.deepEqual([r.json().pinned, r.json().muted, r.json().markedUnread, r.json().archived], [true, true, true, false]);
  await patch(t, chat.id, { muted: false, markedUnread: false });
  const bad = await patch(t, chat.id, { muted: 'yes', markedUnread: 1 });
  assert.deepEqual([bad.json().muted, bad.json().markedUnread], [false, false]);
});

test('every device hears the change as a chat event', async () => {
  const t = await setup();
  const chat = await newChat(t);
  const events = [];
  t.bridge.on('chat', (c) => events.push(c));
  await patch(t, chat.id, { markedUnread: true });
  await patch(t, chat.id, { muted: true });
  assert.deepEqual(events.filter((c) => c.id === chat.id).map((c) => [c.markedUnread, c.muted]), [[true, false], [true, true]]);
});

test('reading the chat takes the mark back, even with nothing new to read', async () => {
  const t = await setup();
  const chat = await newChat(t);
  await botReply(t, chat.id, 'an answer');
  const last = (await listed(t, chat.id)).lastMessage.id;
  await t.app.inject({ method: 'POST', url: `/api/v1/chats/${chat.id}/read`, headers: t.h, payload: { messageId: last } });
  await patch(t, chat.id, { markedUnread: true });
  const events = [];
  t.bridge.on('chat', (c) => events.push(c));
  const r = await t.app.inject({ method: 'POST', url: `/api/v1/chats/${chat.id}/read`, headers: t.h, payload: { messageId: last } });
  assert.equal(r.statusCode, 200, r.body);
  assert.equal((await listed(t, chat.id)).markedUnread, false);
  assert.equal(events.at(-1)?.markedUnread, false, 'the other devices hear it');
});

test('reading further keeps moving the read position with the mark on or off', async () => {
  const t = await setup();
  const chat = await newChat(t);
  await botReply(t, chat.id, 'one');
  const last = (await listed(t, chat.id)).lastMessage.id;
  assert.equal((await listed(t, chat.id)).unreadCount, 1);
  await t.app.inject({ method: 'POST', url: `/api/v1/chats/${chat.id}/read`, headers: t.h, payload: { messageId: last } });
  const after = await listed(t, chat.id);
  assert.equal(after.unreadCount, 0);
  assert.equal(after.lastReadId, last);
});

test('a muted chat sends no Google push; unmuting restores it; other chats are not affected', async () => {
  const t = await setup();
  const device = t.store.db.prepare('SELECT id FROM devices ORDER BY id DESC LIMIT 1').get().id;
  t.push.register(device, 'token-1');
  const a = await newChat(t, 'a');
  const b = await newChat(t, 'b');
  await patch(t, a.id, { muted: true });
  await botReply(t, a.id, 'muted reply');
  await botReply(t, b.id, 'other reply');
  const chats = () => t.sent.filter((d) => d.kind === 'message').map((d) => Number(d.chatId));
  // The push of the later reply is waited for: the muted chat's, had there been one, would have come before it.
  await until(() => chats().includes(b.id), { what: 'the push for the chat that is not muted' });
  assert.deepEqual(chats(), [b.id], 'only the chat that is not muted woke the phone');
  await patch(t, a.id, { muted: false });
  await botReply(t, a.id, 'after unmute');
  await until(() => chats().length > 1, { what: 'the push after unmuting' });
  assert.deepEqual(chats(), [b.id, a.id], 'unmuted: the next reply pushes again');
});

test('flags, pin and archive survive a gateway restart; the migration leaves old rows off', async () => {
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), 'suslik-menu-db-'));
  const file = path.join(dir, 'x.sqlite');
  const t = await setup(file);
  const chat = await newChat(t);
  await patch(t, chat.id, { muted: true, markedUnread: true, pinned: true, archived: true });
  t.db.close();
  // Same file, schema of a release without the columns: they are added, off.
  const old = openDb(file);
  const row = new Store(old).chatById(chat.id);
  assert.deepEqual([row.muted, row.marked_unread, row.pinned, row.archived], [1, 1, 1, 1]);
  old.exec('ALTER TABLE chats DROP COLUMN muted');
  old.exec('ALTER TABLE chats DROP COLUMN marked_unread');
  old.close();
  const migrated = openDb(file);
  const again = new Store(migrated).chatById(chat.id);
  assert.deepEqual([again.muted, again.marked_unread, again.pinned, again.archived], [0, 0, 1, 1]);
  migrated.close();
});

test("another account's chat stays out of reach", async () => {
  const t = await setup();
  const chat = await newChat(t);
  t.store.updateChat(chat.id, { user_id: 99 });
  const r = await patch(t, chat.id, { muted: true });
  assert.equal(r.statusCode, 404);
  assert.equal(t.store.chatById(chat.id).muted, 0);
});
