// SPDX-License-Identifier: AGPL-3.0-only
import { test } from 'node:test';
import assert from 'node:assert/strict';
import crypto from 'node:crypto';
import fs from 'node:fs';
import os from 'node:os';
import path from 'node:path';
import { fileURLToPath } from 'node:url';
import { openDb, Store } from '../src/db.js';
import { Auth, totpAt } from '../src/auth.js';
import { Bridge } from '../src/bridge.js';
import { buildServer } from '../src/server.js';
import { ADDON_CHAT_TITLE, ADDON_CONTEXT, ADDON_GREETING } from '../src/addon-chat.js';
import { loadConfig } from './test-config.js';
import { FakeOpenClaw } from './fake-openclaw.js';

const SECRET = Buffer.from('12345678901234567890');
const settle = async () => { for (let i = 0; i < 20; i++) await new Promise((r) => setTimeout(r, 0)); };
const ROUTE = '/api/v1/addons/chat';

async function setup () {
  const config = loadConfig({ SUSLIK_PACE_MS: '0', SUSLIK_SECRET_KEY: crypto.randomBytes(32).toString('hex'), SUSLIK_DATA_DIR: fs.mkdtempSync(path.join(os.tmpdir(), 'suslik-addon-')) });
  const db = openDb(':memory:');
  const store = new Store(db);
  const auth = new Auth({ db, config });
  auth.setPassword('owner password 123');
  auth.setTotpSecret(SECRET);
  const oc = new FakeOpenClaw();
  const bridge = new Bridge({ store, oc, config });
  const app = buildServer({ config, auth, bridge, store });
  const r = await app.inject({ method: 'POST', url: '/api/v1/auth/login', payload: { password: 'owner password 123', totp: totpAt(SECRET, Math.floor(Date.now() / 30_000)) } });
  const h = { authorization: `Bearer ${r.json().token}` };
  const probe = auth.createTestUser('t');
  const testToken = auth.issueToken('probe', probe.id, { account: 't', method: 'password' }).token;
  return { app, h, testToken, oc, store, bridge };
}

test('the greeting is the one the apps were promised, word for word', () => {
  assert.equal(ADDON_GREETING, "Hey! Describe what you want, and I'll make it an add-on: maybe a new connection, maybe a new function.");
  assert.equal(ADDON_CHAT_TITLE, 'New add-on');
});

test('POST /api/v1/addons/chat: a new chat "New add-on" that opens with Suslik\'s greeting, listed, with chatId', async () => {
  const { app, h } = await setup();
  const r = await app.inject({ method: 'POST', url: ROUTE, headers: h });
  assert.equal(r.statusCode, 200, r.body);
  const chat = r.json();
  assert.equal(typeof chat.chatId, 'number');
  assert.equal(chat.chatId, chat.id);
  assert.equal(chat.title, 'New add-on');
  assert.equal(chat.lastMessage.text, ADDON_GREETING);
  assert.equal(chat.lastMessage.role, 'assistant');
  assert.equal(chat.unreadCount ?? 0, 0, 'his own tap: the greeting is not unread');
  const hist = await app.inject({ method: 'GET', url: `/api/v1/chats/${chat.chatId}/messages`, headers: h });
  assert.deepEqual(hist.json().messages.map((m) => [m.role, m.text]), [['assistant', ADDON_GREETING]]);
  const list = await app.inject({ method: 'GET', url: '/api/v1/chats', headers: h });
  assert.ok(list.json().chats.some((c) => c.id === chat.chatId), 'shown in the chats list');
  const again = await app.inject({ method: 'POST', url: ROUTE, headers: h });
  assert.notEqual(again.json().chatId, chat.chatId, 'another tap: another chat');
});

test('POST /api/v1/addons/chat: signed in only, the owner only, and a retry with its Idempotency-Key makes one chat', async () => {
  const { app, h, testToken } = await setup();
  assert.equal((await app.inject({ method: 'POST', url: ROUTE })).statusCode, 401);
  assert.equal((await app.inject({ method: 'POST', url: ROUTE, headers: { authorization: `Bearer ${testToken}` } })).statusCode, 403);
  const key = { ...h, 'idempotency-key': crypto.randomUUID() };
  const a = await app.inject({ method: 'POST', url: ROUTE, headers: key });
  const b = await app.inject({ method: 'POST', url: ROUTE, headers: key });
  assert.equal(b.json().chatId, a.json().chatId);
});

test('his first message there reaches the bot as an add-on request, once; later ones go as they are', async () => {
  const { app, h, oc, store, bridge } = await setup();
  oc.connect();
  await settle();
  const { chatId } = (await app.inject({ method: 'POST', url: ROUTE, headers: h })).json();
  await bridge.sendText(chatId, { clientId: 'c1', text: 'save every email from my bank to a folder' });
  await settle();
  const first = oc.calls.filter((c) => c.method === 'chat.send').pop().params.message;
  assert.ok(first.includes(ADDON_CONTEXT), 'the add-on preface goes with it');
  assert.match(first, /addons skill[\s\S]*connectors skill/);
  assert.match(first, /save every email from my bank to a folder$/);
  assert.equal(store.chatById(chatId).meeting_context, '', 'sent once: then it is in the session');
  await bridge.sendText(chatId, { clientId: 'c2', text: 'daily' });
  await settle();
  const second = oc.calls.filter((c) => c.method === 'chat.send').pop().params.message;
  assert.equal(second.includes('Add your add-on'), false);
});

test('the greeting is written in one place: src/addon-chat.js', () => {
  const src = path.join(path.dirname(fileURLToPath(import.meta.url)), '..', 'src');
  const holders = fs.readdirSync(src, { recursive: true }).filter((f) => /\.(js|mjs|json)$/.test(f))
    .filter((f) => fs.readFileSync(path.join(src, f), 'utf8').includes('Describe what you want, and I'));
  assert.deepEqual(holders, ['addon-chat.js']);
});
