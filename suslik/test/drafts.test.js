// SPDX-License-Identifier: AGPL-3.0-only

// Unsent drafts: one truth on the server, on every device of the account at once.
import { test } from 'node:test';
import assert from 'node:assert/strict';
import crypto from 'node:crypto';
import fs from 'node:fs';
import os from 'node:os';
import path from 'node:path';
import WebSocket from 'ws';
import { openDb, Store } from '../src/db.js';
import { Auth, totpAt } from '../src/auth.js';
import { Bridge } from '../src/bridge.js';
import { buildServer } from '../src/server.js';
import { loadConfig } from './test-config.js';
import { TEXT_MAX, TOMBSTONE_DAYS } from '../src/drafts.js';
import { FakeOpenClaw } from './fake-openclaw.js';
import { roundTrip } from './wait.js';

const SECRET = Buffer.from('12345678901234567890');

async function setup (ctx, dbPath = ':memory:') {
  const appDir = fs.mkdtempSync(path.join(os.tmpdir(), 'suslik-drafts-'));
  const config = loadConfig({ SUSLIK_PACE_MS: '0', SUSLIK_SECRET_KEY: crypto.randomBytes(32).toString('hex'), SUSLIK_APP_DIR: appDir });
  const db = openDb(dbPath);
  const store = new Store(db);
  const auth = new Auth({ db, config });
  auth.setPassword('owner password 123');
  auth.setTotpSecret(SECRET);
  const oc = new FakeOpenClaw();
  const bridge = new Bridge({ store, oc, config });
  const app = buildServer({ config, auth, bridge, store });
  oc.connect();
  await new Promise((r) => setTimeout(r, 10));
  const r = await app.inject({ method: 'POST', url: '/api/v1/auth/login', payload: { password: 'owner password 123', totp: totpAt(SECRET, Math.floor(Date.now() / 30_000)), deviceName: 'Pixel' } });
  assert.equal(r.statusCode, 200, r.body);
  const phone = { authorization: `Bearer ${r.json().token}` };
  const mac = { authorization: `Bearer ${auth.issueToken('MacBook').token}` };
  // Another account (a test user) on the same server.
  const guestId = Number(db.prepare("INSERT INTO users (name, role, created_at) VALUES ('guest', 'test', 0)").run().lastInsertRowid);
  const guest = { authorization: `Bearer ${auth.issueToken('guest phone', guestId).token}` };
  const t = { app, oc, store, bridge, auth, db, phone, mac, guest, sockets: [] };
  ctx.after(async () => { for (const ws of t.sockets) ws.close(); await app.close(); });
  return t;
}

async function newChat (t, h = t.phone, text = 'hello') {
  const chat = (await t.app.inject({ method: 'POST', url: '/api/v1/chats', headers: h, payload: {} })).json();
  const sent = await send(t, h, chat.id, text);
  assert.equal(sent.statusCode, 200, sent.body);
  return { ...chat, messageId: sent.json().id };
}

const send = (t, h, chatId, text, extra = {}) => t.app.inject({ method: 'POST', url: `/api/v1/chats/${chatId}/messages`, headers: h, payload: { clientId: crypto.randomUUID(), text, ...extra } });
const put = (t, h, chatId, draft) => t.app.inject({ method: 'PUT', url: `/api/v1/drafts/${chatId}`, headers: h, payload: draft });
const del = (t, h, chatId, at) => t.app.inject({ method: 'DELETE', url: `/api/v1/drafts/${chatId}${at ? `?at=${at}` : ''}`, headers: h });
const one = async (t, h, chatId) => (await t.app.inject({ url: `/api/v1/drafts/${chatId}`, headers: h })).json();
const all = async (t, h) => (await t.app.inject({ url: '/api/v1/drafts', headers: h })).json().drafts;

/** A live socket of one device; `next(type)` waits for the next event of that type (`ms` only bounds a wait for
 * what must come; a short `ms` checks that nothing comes). */
async function socket (t, h) {
  if (!t.port) { await t.app.listen({ port: 0, host: '127.0.0.1' }); t.port = t.app.server.address().port; }
  const ws = new WebSocket(`ws://127.0.0.1:${t.port}/api/v1/events`, { headers: h });
  t.sockets.push(ws);
  const got = [];
  const waiters = [];
  ws.on('message', (d) => {
    const e = JSON.parse(d);
    e.receivedAt = Date.now();
    got.push(e);
    for (const w of waiters.splice(0)) w();
  });
  await new Promise((resolve, reject) => { ws.once('open', resolve); ws.once('error', reject); });
  const next = async (type, from = 0, ms = 10_000, ok = () => true) => {
    const deadline = Date.now() + ms;
    for (;;) {
      const e = got.slice(from).find((x) => x.type === type && ok(x));
      if (e) return e;
      if (Date.now() > deadline) return null;
      await new Promise((r) => { waiters.push(r); setTimeout(r, 50); });
    }
  };
  await next('hello');
  return { ws, got, next };
}

test('a draft typed on the phone reaches the Mac over a real socket at once, with mentions, reply and comments', async (ctx) => {
  const t = await setup(ctx);
  const c = await newChat(t);
  const mac = await socket(t, t.mac);
  const from = mac.got.length;
  const text = 'ask @Greg about it';
  const sentAt = Date.now();
  const r = await put(t, t.phone, c.id, {
    text,
    mentions: [{ ref: 'person:p_1', label: 'Greg', offset: 4, length: 5 }],
    replyTo: { messageId: c.messageId, quote: 'hel' },
    comments: [{ id: 'k1', messageId: c.messageId, quote: 'hello', text: 'why?', start: 0, end: 5, fromBot: false, messageDate: 1_700_000_000 }],
    attachments: [{ name: 'plan.pdf', size: 1234 }],
    at: sentAt,
  });
  assert.equal(r.statusCode, 200, r.body);
  assert.equal(r.json().changed, true);
  // At once: pushed while the PUT was handled, so it is on the wire before the pong to a ping sent after the answer.
  // (Not "within a second" by the clock: a loaded CI box took longer than that to read its own socket.)
  await roundTrip(mac.ws);
  const ev = mac.got.slice(from).find((x) => x.type === 'draft');
  assert.ok(ev, `the Mac heard the draft before its next round trip: ${JSON.stringify(mac.got.slice(from))}`);
  const d = ev.draft;
  assert.equal(d.chatId, c.id);
  assert.equal(d.text, text);
  assert.deepEqual(d.mentions.map(({ ref, label, offset, length }) => ({ ref, label, offset, length })), [{ ref: 'person:p_1', label: 'Greg', offset: 4, length: 5 }]);
  assert.equal(d.mentions[0].type, 'person');
  assert.deepEqual(d.replyTo, { messageId: c.messageId, quote: 'hel' });
  assert.deepEqual(d.comments, [{ id: 'k1', messageId: c.messageId, quote: 'hello', text: 'why?', start: 0, end: 5, messageDate: 1_700_000_000, fromBot: false }]);
  assert.deepEqual(d.attachments, [{ name: 'plan.pdf', size: 1234 }]);
  assert.equal(d.device, 'Pixel', 'which device has the picked files');
  assert.equal(d.updatedAt, sentAt);
  assert.equal(d.empty, false);
  assert.deepEqual(await one(t, t.mac, c.id), d, 'GET one is the same');
  assert.deepEqual(await all(t, t.mac), [d], 'GET all is the same');
});

test('snapshot on connect: every draft, cleared ones flagged empty', async (ctx) => {
  const t = await setup(ctx);
  const [a, b] = [await newChat(t), await newChat(t)];
  const base = Date.now() - 10_000;
  await put(t, t.phone, a.id, { text: 'one', at: base + 1000 });
  await put(t, t.phone, b.id, { text: 'two', at: base + 2000 });
  await del(t, t.phone, a.id, base + 3000);
  const mac = await socket(t, t.mac);
  const snap = await mac.next('drafts');
  assert.ok(snap, 'snapshot sent on connect');
  assert.deepEqual(snap.drafts.map((d) => [d.chatId, d.text, d.empty, d.updatedAt]), [[a.id, '', true, base + 3000], [b.id, 'two', false, base + 2000]]);
  const hello = mac.got.findIndex((e) => e.type === 'hello');
  assert.ok(hello >= 0 && hello < mac.got.indexOf(snap), 'after hello');
});

test('last write wins by `at`: an older offline draft never undoes a newer one; the clock is limited to now', async (ctx) => {
  const t = await setup(ctx);
  const c = await newChat(t);
  const now = Date.now();
  assert.equal((await put(t, t.mac, c.id, { text: 'newer from the Mac', at: now - 1000 })).json().changed, true);
  const late = await put(t, t.phone, c.id, { text: 'older, queued offline on the phone', at: now - 5000 });
  assert.equal(late.statusCode, 200);
  assert.equal(late.json().changed, false);
  assert.equal(late.json().draft.text, 'newer from the Mac', 'answers with the draft that holds');
  assert.equal((await del(t, t.phone, c.id, now - 4000)).json().changed, false, 'an older clear loses too');
  assert.equal((await one(t, t.phone, c.id)).text, 'newer from the Mac');
  // A device clock far in the future counts as now: it cannot freeze the draft.
  const future = await put(t, t.phone, c.id, { text: 'from a fast clock', at: Date.now() + 3_600_000 });
  assert.ok(future.json().draft.updatedAt <= Date.now());
  assert.equal((await put(t, t.mac, c.id, { text: 'typed after it' })).json().changed, true, 'a change made after it still wins');
  // A cleared draft stays cleared against older drafts (tombstone).
  const clearAt = Date.now();
  await del(t, t.mac, c.id, clearAt);
  assert.equal((await put(t, t.phone, c.id, { text: 'stale', at: clearAt - 1 })).json().changed, false);
  assert.equal((await one(t, t.phone, c.id)).empty, true);
});

test('sending a text from either device clears the draft everywhere; a draft typed after the send stays; voice alone keeps it', async (ctx) => {
  const t = await setup(ctx);
  const c = await newChat(t);
  const phone = await socket(t, t.phone);
  await put(t, t.phone, c.id, { text: 'half a thought', replyTo: { messageId: c.messageId } });
  const from = phone.got.length;
  const sent = await send(t, t.mac, c.id, 'the whole thought');
  assert.equal(sent.statusCode, 200, sent.body);
  const ev = await phone.next('draft', from, undefined, (e) => e.draft.empty);
  assert.ok(ev, 'the phone heard the clear');
  assert.equal(ev.draft.empty, true);
  assert.equal(ev.draft.device, 'MacBook');
  assert.equal((await one(t, t.phone, c.id)).empty, true);
  // A send made (offline) before a draft typed since on the other device leaves that draft.
  const typed = Date.now();
  await put(t, t.phone, c.id, { text: 'next question', at: typed });
  await send(t, t.mac, c.id, 'queued while offline', { draftAt: typed - 60_000 });
  assert.equal((await one(t, t.mac, c.id)).text, 'next question');
  // A message with no text (a voice note, files) leaves the typed text, as Telegram.
  t.bridge.files = { completed: (ids) => ids.map((id) => ({ id, name: 'voice.ogg', mime: 'audio/ogg', size: 10, origin: 'upload' })) };
  const voice = await send(t, t.mac, c.id, '', { attachments: ['f1'] });
  assert.equal(voice.statusCode, 200, voice.body);
  assert.equal((await one(t, t.mac, c.id)).text, 'next question');
  // A retried send (same clientId) does not clear a draft typed after the first try.
  const clientId = crypto.randomUUID();
  await send(t, t.mac, c.id, 'first try', { clientId });
  await put(t, t.phone, c.id, { text: 'after it' });
  await send(t, t.mac, c.id, 'first try', { clientId });
  assert.equal((await one(t, t.mac, c.id)).text, 'after it');
});

test('a card answer the bot asked for does not clear the typed draft', async (ctx) => {
  const t = await setup(ctx);
  const c = await newChat(t);
  await put(t, t.phone, c.id, { text: 'still typing' });
  await t.bridge.sendText(c.id, { clientId: 'card-1', text: 'Yes', prompt: '[card answer]' }, 1);
  assert.equal((await one(t, t.phone, c.id)).text, 'still typing');
});

test('clearing the field clears it everywhere (empty PUT or DELETE)', async (ctx) => {
  const t = await setup(ctx);
  const c = await newChat(t);
  const mac = await socket(t, t.mac);
  await put(t, t.phone, c.id, { text: 'x' });
  let from = mac.got.length;
  const r = await put(t, t.phone, c.id, { text: '  ', mentions: [], comments: [], attachments: [] });
  assert.equal(r.json().changed, true);
  assert.ok(await mac.next('draft', from, undefined, (e) => e.draft.empty));
  await put(t, t.phone, c.id, { text: 'y' });
  assert.ok(await mac.next('draft', from, undefined, (e) => e.draft.text === 'y'));
  from = mac.got.length;
  assert.equal((await del(t, t.phone, c.id)).json().changed, true);
  assert.ok(await mac.next('draft', from, undefined, (e) => e.draft.empty));
  // Clearing what is already clear tells nobody.
  from = mac.got.length;
  assert.equal((await del(t, t.phone, c.id)).json().changed, false);
  assert.equal(await mac.next('draft', from, 200), null);
});

test('per-account isolation: another account never sees, sets or hears the owner\'s drafts', async (ctx) => {
  const t = await setup(ctx);
  const c = await newChat(t);
  const guestSocket = await socket(t, t.guest);
  const from = guestSocket.got.length;
  await put(t, t.phone, c.id, { text: 'private' });
  assert.equal((await put(t, t.guest, c.id, { text: 'intruder' })).statusCode, 404);
  assert.equal((await del(t, t.guest, c.id)).statusCode, 404);
  assert.equal((await t.app.inject({ url: `/api/v1/drafts/${c.id}`, headers: t.guest })).statusCode, 404);
  assert.deepEqual(await all(t, t.guest), []);
  assert.equal(await guestSocket.next('draft', from, 300), null, 'no event to the other account');
  assert.deepEqual((await guestSocket.next('drafts')).drafts, [], 'its snapshot is empty');
  assert.equal((await one(t, t.mac, c.id)).text, 'private');
  assert.equal((await t.app.inject({ url: '/api/v1/drafts' })).statusCode, 401, 'signed in only');
});

test('checked like a send: mentions re-anchored or dropped, replies and comments only to messages of this chat', async (ctx) => {
  const t = await setup(ctx);
  const c = await newChat(t);
  const other = { messageId: 999 }; // no such message in this chat
  const r = await put(t, t.phone, c.id, {
    text: 'see @Ann and @Bob',
    mentions: [{ ref: 'person:p_2', label: 'Ann', offset: 0, length: 4 }, { ref: 'person:p_3', label: 'Nobody', offset: 13, length: 4 }],
    replyTo: { messageId: other.messageId },
    comments: [{ id: 'x', messageId: other.messageId, quote: 'q', text: 't' }, { id: 'y', messageId: c.messageId, quote: 'hello', text: 'ok' }],
  });
  const d = r.json().draft;
  assert.deepEqual(d.mentions.map((m) => [m.label, m.offset]), [['Ann', 4]], 'moved to its @label; one that is not in the text dropped');
  assert.equal(d.replyTo, null, 'a reply to another chat\'s message is dropped');
  assert.deepEqual(d.comments.map((x) => x.id), ['y']);
  assert.equal((await put(t, t.phone, c.id, { text: 'x', mentions: [{ ref: 'bogus', label: 'x', offset: 0, length: 1 }] })).statusCode, 400);
  assert.equal((await put(t, t.phone, c.id, { text: 5 })).statusCode, 400);
  assert.equal((await put(t, t.phone, c.id, { text: 'x', comments: 'nope' })).statusCode, 400);
  assert.equal((await put(t, t.phone, 999_999, { text: 'x' })).statusCode, 404);
});

test('size cap: too long a text, too many comments or files → 413, the draft as it was', async (ctx) => {
  const t = await setup(ctx);
  const c = await newChat(t);
  await put(t, t.phone, c.id, { text: 'kept' });
  assert.equal((await put(t, t.phone, c.id, { text: 'a'.repeat(TEXT_MAX + 1) })).statusCode, 413);
  assert.equal((await put(t, t.phone, c.id, { text: 'x', comments: Array.from({ length: 101 }, (_, i) => ({ id: `${i}`, messageId: c.messageId, quote: 'h', text: 'c' })) })).statusCode, 413);
  assert.equal((await put(t, t.phone, c.id, { text: 'x', attachments: Array.from({ length: 21 }, (_, i) => ({ name: `f${i}` })) })).statusCode, 413);
  assert.equal((await put(t, t.phone, c.id, { text: 'x', comments: [{ id: 'z', messageId: c.messageId, quote: 'q'.repeat(4001), text: '' }] })).statusCode, 413);
  assert.equal((await put(t, t.phone, c.id, { text: 'a'.repeat(TEXT_MAX) })).statusCode, 200, 'the limit itself is fine');
});

test('a deleted chat takes its draft with it; tombstones are forgotten after a month', async (ctx) => {
  const t = await setup(ctx);
  const [a, b] = [await newChat(t), await newChat(t)];
  await put(t, t.phone, a.id, { text: 'gone soon' });
  assert.equal((await t.app.inject({ method: 'DELETE', url: `/api/v1/chats/${a.id}`, headers: t.phone })).statusCode, 200);
  assert.deepEqual(await all(t, t.phone), []);
  const old = Date.now() - (TOMBSTONE_DAYS + 1) * 86_400_000;
  await put(t, t.phone, b.id, { text: 'x', at: old - 10 });
  await del(t, t.phone, b.id, old);
  assert.deepEqual(await all(t, t.phone), [], 'a clear older than a month is not listed');
});

test('drafts survive a gateway restart (the sqlite file)', async (ctx) => {
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), 'suslik-drafts-db-'));
  const file = path.join(dir, 'suslik.sqlite');
  const t = await setup(ctx, file);
  const c = await newChat(t);
  await put(t, t.phone, c.id, { text: 'still here', at: 12345 });
  const db = openDb(file);
  const bridge = new Bridge({ store: new Store(db), oc: new FakeOpenClaw(), config: loadConfig({ SUSLIK_SECRET_KEY: crypto.randomBytes(32).toString('hex'), SUSLIK_APP_DIR: dir }) });
  assert.deepEqual(bridge.drafts(1).drafts.map((d) => [d.chatId, d.text, d.updatedAt]), [[c.id, 'still here', 12345]]);
});
