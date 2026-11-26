// SPDX-License-Identifier: AGPL-3.0-only
import { test } from 'node:test';
import assert from 'node:assert/strict';
import crypto from 'node:crypto';
import fs from 'node:fs';
import os from 'node:os';
import path from 'node:path';
import { cut, previewChars, previewChats, previewInbox } from '../src/previews.js';
import { openDb, Store } from '../src/db.js';
import { Auth, totpAt } from '../src/auth.js';
import { Bridge } from '../src/bridge.js';
import { Inbox } from '../src/inbox.js';
import { buildServer } from '../src/server.js';
import { loadConfig } from './test-config.js';
import { FakeOpenClaw } from './fake-openclaw.js';

test('previewChars: absent or not a number means whole texts; otherwise clamped to 40..2000', () => {
  for (const q of [undefined, null, '', 'abc', 'NaN']) assert.equal(previewChars(q), null, String(q));
  assert.equal(previewChars('200'), 200);
  assert.equal(previewChars('200.9'), 200);
  assert.equal(previewChars('1'), 40);
  assert.equal(previewChars('0'), 40);
  assert.equal(previewChars('-5'), 40);
  assert.equal(previewChars('99999'), 2000);
});

test('cut: only longer texts, never half a character', () => {
  assert.equal(cut('short', 40), null);
  assert.equal(cut('x'.repeat(40), 40), null, 'exactly as long: left whole');
  assert.equal(cut('x'.repeat(41), 40), 'x'.repeat(40));
  const emoji = 'a'.repeat(39) + '😀' + 'tail';  // the emoji's two halves straddle the 40th unit
  assert.equal(cut(emoji, 40), 'a'.repeat(39));
  assert.equal(cut('a'.repeat(38) + '😀tail', 40), 'a'.repeat(38) + '😀');
  assert.equal(cut(undefined, 40), null);
});

test('previewChats and previewInbox cut and flag only the long texts, and leave everything else', () => {
  const chats = [
    { id: 1, title: 'A', lastMessage: { id: 9, text: 'y'.repeat(500), role: 'assistant', card: { k: 1 } } },
    { id: 2, title: 'B', lastMessage: { id: 3, text: 'short' } },
    { id: 3, title: 'C', lastMessage: null },
  ];
  const out = previewChats(chats, 100);
  assert.equal(out[0].lastMessage.text, 'y'.repeat(100));
  assert.equal(out[0].lastMessage.textTruncated, true);
  assert.deepEqual({ ...out[0].lastMessage, text: null, textTruncated: null }, { ...chats[0].lastMessage, text: null, textTruncated: null });
  assert.equal(out[1], chats[1]);
  assert.equal(out[2], chats[2]);
  assert.equal(chats[0].lastMessage.text.length, 500, 'the input is not changed');
  assert.equal(previewChats(chats, null), chats);
  const items = [{ id: 'a', title: 'T', body: 'z'.repeat(300) }, { id: 'b', title: 'U', body: '' }];
  const inb = previewInbox(items, 50);
  assert.equal(inb[0].body, 'z'.repeat(50));
  assert.equal(inb[0].bodyTruncated, true);
  assert.equal(inb[1], items[1]);
  assert.equal(previewInbox(items, null), items);
});

test('the gateway: ?preview= shortens the chat list and the inbox; without it they are whole', async () => {
  const tmp = fs.mkdtempSync(path.join(os.tmpdir(), 'suslik-preview-'));
  const SECRET = Buffer.from('12345678901234567890');
  const config = loadConfig({ SUSLIK_PACE_MS: '0', SUSLIK_SECRET_KEY: crypto.randomBytes(32).toString('hex'), SUSLIK_DATA_DIR: tmp, SUSLIK_BOT_TOKEN: 'x' });
  const db = openDb(':memory:');
  const store = new Store(db);
  const auth = new Auth({ db, config });
  auth.setPassword('owner password 123');
  auth.setTotpSecret(SECRET);
  const oc = new FakeOpenClaw();
  const bridge = new Bridge({ store, oc, config });
  const inbox = new Inbox({ db });
  const app = buildServer({ config, auth, bridge, store, inbox, heartbeatMs: 0 });
  oc.connect();
  try {
    const login = await app.inject({ method: 'POST', url: '/api/v1/auth/login', payload: { password: 'owner password 123', totp: totpAt(SECRET, Math.floor(Date.now() / 30_000)) } });
    const h = { authorization: `Bearer ${login.json().token}` };
    const body = 'An invented notification body. '.repeat(100);
    const item = inbox.create(1, { title: 'Invented', body }).item;
    // Opening it makes a chat whose last message holds the notification.
    assert.equal((await app.inject({ method: 'POST', url: `/api/v1/inbox/${item.id}/open`, headers: h })).statusCode, 200);

    const whole = (await app.inject({ url: '/api/v1/chats', headers: h })).json();
    const full = whole.chats[0].lastMessage.text;
    assert.ok(full.length > 1000);
    assert.equal(whole.chats[0].lastMessage.textTruncated, undefined);
    const short = (await app.inject({ url: '/api/v1/chats?preview=120', headers: h })).json();
    assert.equal(short.chats[0].lastMessage.text, full.slice(0, 120));
    assert.equal(short.chats[0].lastMessage.textTruncated, true);
    assert.equal(short.connected, whole.connected);

    assert.equal((await app.inject({ url: '/api/v1/inbox', headers: h })).json().items[0].body, body);
    const inb = (await app.inject({ url: '/api/v1/inbox?preview=80&limit=5', headers: h })).json();
    assert.equal(inb.items[0].body, body.slice(0, 80));
    assert.equal(inb.items[0].bodyTruncated, true);
    assert.equal((await app.inject({ url: `/api/v1/inbox/${item.id}`, headers: h })).json().body, body, 'the item itself is whole');
  } finally {
    await app.close();
    db.close();
  }
});
