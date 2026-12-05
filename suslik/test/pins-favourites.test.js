// SPDX-License-Identifier: AGPL-3.0-only

// Pins (with their order) and favourites: one truth on the server, on every device of the account at once
//.
import { test } from 'node:test';
import assert from 'node:assert/strict';
import crypto from 'node:crypto';
import fs from 'node:fs';
import os from 'node:os';
import path from 'node:path';
import WebSocket from 'ws';
import { openDb, Store } from '../src/db.js';
import { Auth, totpAt, base32Decode } from '../src/auth.js';
import { Bridge } from '../src/bridge.js';
import { buildServer, buildInternalServer } from '../src/server.js';
import { loadConfig } from './test-config.js';
import { changeTime } from '../src/pins.js';
import { FakeOpenClaw } from './fake-openclaw.js';
import { roundTrip } from './wait.js';

const SECRET = Buffer.from('12345678901234567890');

async function setup (ctx, dbPath = ':memory:') {
  const appDir = fs.mkdtempSync(path.join(os.tmpdir(), 'suslik-pins-'));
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
  const phone = await signIn(app, 'phone');
  // A second device of the owner (a TOTP code signs in once).
  const mac = { authorization: `Bearer ${auth.issueToken('mac').token}` };
  const t = { app, oc, store, bridge, auth, db, phone, mac, sockets: [] };
  // A failed assertion still closes the sockets and the server (else the file never ends).
  ctx.after(async () => { for (const ws of t.sockets) ws.close(); await app.close(); });
  return t;
}

async function signIn (app, deviceName) {
  const r = await app.inject({ method: 'POST', url: '/api/v1/auth/login', payload: { password: 'owner password 123', totp: totpAt(SECRET, Math.floor(Date.now() / 30_000)), deviceName } });
  assert.equal(r.statusCode, 200, r.body);
  return { authorization: `Bearer ${r.json().token}` };
}

async function newChat (t, h = t.phone, text = 'hello') {
  const chat = (await t.app.inject({ method: 'POST', url: '/api/v1/chats', headers: h, payload: {} })).json();
  const sent = await t.app.inject({ method: 'POST', url: `/api/v1/chats/${chat.id}/messages`, headers: h, payload: { clientId: crypto.randomUUID(), text } });
  assert.equal(sent.statusCode, 200, sent.body);
  return { ...chat, messageId: sent.json().id };
}

const pin = (t, h, id, pinned, at) => t.app.inject({ method: 'PUT', url: `/api/v1/pins/${id}`, headers: h, payload: { pinned, ...(at ? { at } : {}) } });
const reorder = (t, h, chatIds, at) => t.app.inject({ method: 'PUT', url: '/api/v1/pins', headers: h, payload: { chatIds, ...(at ? { at } : {}) } });
const pins = async (t, h) => (await t.app.inject({ url: '/api/v1/pins', headers: h })).json().chatIds;
const listed = async (t, h) => (await t.app.inject({ url: '/api/v1/chats', headers: h })).json().chats;
const star = (t, h, chatId, mid, on, at) => t.app.inject({ method: on ? 'POST' : 'DELETE', url: `/api/v1/chats/${chatId}/messages/${mid}/favourite${at ? `?at=${at}` : ''}`, headers: h });
const favourites = async (t, h) => (await t.app.inject({ url: '/api/v1/favourites', headers: h })).json().favourites;

/** A live socket of one device; `next(type)` waits for the next event of that type (`ms` only bounds a wait for
 * what must come). */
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
  await new Promise((resolve) => ws.once('message', resolve));
  const next = async (type, from = got.length, ms = 10_000, ok = () => true) => {
    const deadline = Date.now() + ms;
    for (;;) {
      const e = got.slice(from).find((x) => x.type === type && ok(x));
      if (e) return e;
      if (Date.now() > deadline) return null;
      await new Promise((r) => { waiters.push(r); setTimeout(r, 50); });
    }
  };
  return { ws, got, next };
}

test('a new pin goes on top; the order is in the chat list, GET /pins and survives unpinning', async (ctx) => {
  const t = await setup(ctx);
  const [a, b, c] = [await newChat(t), await newChat(t), await newChat(t)];
  assert.equal((await pin(t, t.phone, a.id, true)).statusCode, 200);
  await pin(t, t.phone, b.id, true);
  const r = await pin(t, t.phone, c.id, true);
  assert.deepEqual(r.json(), { chatIds: [c.id, b.id, a.id], changed: true });
  assert.deepEqual(await pins(t, t.mac), [c.id, b.id, a.id], 'the other device reads the same order');
  const byId = Object.fromEntries((await listed(t, t.mac)).map((x) => [x.id, x]));
  assert.deepEqual([byId[c.id].pinOrder, byId[b.id].pinOrder, byId[a.id].pinOrder], [1, 2, 3]);
  assert.equal((await pin(t, t.mac, b.id, false)).json().changed, true);
  assert.deepEqual(await pins(t, t.phone), [c.id, a.id]);
  const after = Object.fromEntries((await listed(t, t.phone)).map((x) => [x.id, x]));
  assert.deepEqual([after[c.id].pinOrder, after[a.id].pinOrder, after[b.id].pinOrder, after[b.id].pinned], [1, 2, 0, false]);
  assert.equal((await pin(t, t.phone, a.id, true)).json().changed, false, 'pinning a pinned chat keeps its place');
  assert.deepEqual(await pins(t, t.phone), [c.id, a.id]);
});

test('reorder: the listed pinned chats go on top in that order, others keep theirs after them; never pins', async (ctx) => {
  const t = await setup(ctx);
  const [a, b, c, d] = [await newChat(t), await newChat(t), await newChat(t), await newChat(t)];
  for (const x of [a, b, c]) await pin(t, t.phone, x.id, true);
  assert.deepEqual(await pins(t, t.phone), [c.id, b.id, a.id]);
  const r = await reorder(t, t.phone, [a.id, d.id, b.id]);
  assert.equal(r.statusCode, 200, r.body);
  assert.deepEqual(r.json().chatIds, [a.id, b.id, c.id]);
  assert.equal(t.store.chatById(d.id).pinned, 0, 'reorder never pins');
  assert.equal((await reorder(t, t.phone, 'nope')).statusCode, 400);
  assert.equal((await pin(t, t.phone, a.id, 'yes')).statusCode, 400);
});

test('the PATCH the older apps send pins through the same order and events', async (ctx) => {
  const t = await setup(ctx);
  const [a, b] = [await newChat(t), await newChat(t)];
  await pin(t, t.phone, a.id, true);
  const mac = await socket(t, t.mac);
  const from = mac.got.length;
  const r = await t.app.inject({ method: 'PATCH', url: `/api/v1/chats/${b.id}`, headers: t.phone, payload: { pinned: true } });
  assert.equal(r.json().pinOrder, 1);
  assert.deepEqual(await pins(t, t.mac), [b.id, a.id]);
  const ev = await mac.next('pins', from);
  assert.deepEqual(ev.chatIds, [b.id, a.id]);
});

test('a pin on the phone reaches the Mac at once: chat events, then the whole order', async (ctx) => {
  const t = await setup(ctx);
  const [a, b] = [await newChat(t), await newChat(t)];
  const mac = await socket(t, t.mac);
  const phone = await socket(t, t.phone);
  let from = mac.got.length;
  await pin(t, t.phone, a.id, true);
  await pin(t, t.phone, b.id, true);
  // At once: sent while the pin was handled, so it is in before the pong to a ping sent after the answer (an order,
  // not "within a second" by the clock, which a loaded CI box can miss without anything being late).
  await roundTrip(mac.ws);
  const last = mac.got.slice(from).findLast((e) => e.type === 'pins');
  assert.ok(last, JSON.stringify(mac.got.slice(from)));
  assert.deepEqual(last.chatIds, [b.id, a.id]);
  const chats = mac.got.slice(from).filter((e) => e.type === 'chat').map((e) => [e.chat.id, e.chat.pinned, e.chat.pinOrder]);
  assert.deepEqual(chats.at(-2), [b.id, true, 1]);
  assert.deepEqual(chats.at(-1), [a.id, true, 2], 'a chat pushed down by the new pin is announced with its new place');
  assert.ok(phone.got.some((e) => e.type === 'pins'), 'the device that made the change hears it too');
  // Unpin on the Mac: the phone hears it.
  from = phone.got.length;
  await pin(t, t.mac, b.id, false);
  assert.deepEqual((await phone.next('pins', from, undefined, (e) => e.chatIds.length === 1))?.chatIds, [a.id]);
  // Reorder on the phone (Telegram X's drag): the Mac hears the new order.
  await pin(t, t.phone, b.id, true);
  from = mac.got.length;
  await reorder(t, t.phone, [a.id, b.id]);
  assert.deepEqual((await mac.next('pins', from, undefined, (e) => e.chatIds[0] === a.id && e.chatIds.length === 2))?.chatIds, [a.id, b.id]);
});

test('a star on the Mac reaches the phone as a favourite event with the whole list item; unstar too', async (ctx) => {
  const t = await setup(ctx);
  const chat = await newChat(t, t.mac, 'the hotel booking');
  const phone = await socket(t, t.phone);
  let from = phone.got.length;
  assert.equal((await star(t, t.mac, chat.id, chat.messageId, true)).statusCode, 200);
  await roundTrip(phone.ws); // at once: in before the pong to a ping sent after the answer
  const ev = phone.got.slice(from).find((e) => e.type === 'favourite');
  assert.ok(ev, JSON.stringify(phone.got.slice(from)));
  assert.equal(ev.favourite, true);
  assert.equal(ev.entry.message.text, 'the hotel booking');
  assert.deepEqual([ev.chatId, ev.messageId, ev.entry.chatId, ev.entry.message.favourite], [chat.id, chat.messageId, chat.id, true]);
  assert.deepEqual((await favourites(t, t.phone)).map((f) => f.message.id), [chat.messageId]);
  assert.ok(phone.got.slice(from).some((e) => e.type === 'message' && e.message.favourite), 'the message itself updates too');
  from = phone.got.length;
  await star(t, t.mac, chat.id, chat.messageId, false);
  const off = await phone.next('favourite', from);
  assert.deepEqual([off.favourite, off.entry], [false, undefined]);
  assert.deepEqual(await favourites(t, t.phone), []);
});

test('last write wins per item: a change queued offline never undoes a newer one; deletes propagate', async (ctx) => {
  const t = await setup(ctx);
  const [a, b] = [await newChat(t), await newChat(t)];
  const now = Date.now();
  // The phone unpinned at now-5000 while offline; the Mac pinned at now-1000. The phone's change arrives last.
  assert.equal((await pin(t, t.mac, a.id, true, now - 1000)).json().changed, true);
  assert.equal((await pin(t, t.phone, a.id, false, now - 5000)).json().changed, false);
  assert.deepEqual(await pins(t, t.mac), [a.id], 'the newer pin holds');
  // A newer unpin wins over the pin, and reaches the list.
  assert.equal((await pin(t, t.phone, a.id, false, now - 500)).json().changed, true);
  assert.deepEqual(await pins(t, t.mac), []);
  // Same for stars.
  const m = a.messageId;
  await star(t, t.mac, a.id, m, true, now - 1000);
  await star(t, t.phone, a.id, m, false, now - 3000);
  assert.equal((await favourites(t, t.phone)).length, 1, 'the older unstar lost');
  await star(t, t.phone, a.id, m, false, now - 200);
  assert.equal((await favourites(t, t.mac)).length, 0, 'the newer unstar won');
  await star(t, t.mac, a.id, m, true, now - 150);
  await star(t, t.phone, a.id, m, true, now - 100);
  await star(t, t.mac, a.id, m, false, now - 120);
  assert.equal((await favourites(t, t.mac)).length, 1, 'starring a starred message counts as the newest change');
  // Re-asserting the current state still counts as the newest change: an older opposite one stays out.
  await pin(t, t.mac, b.id, true, now - 100);
  await pin(t, t.phone, b.id, true, now - 50);
  assert.equal((await pin(t, t.mac, b.id, false, now - 80)).json().changed, false);
  // A stale reorder does not move a chat changed after it.
  await pin(t, t.phone, a.id, true, now - 10);
  assert.deepEqual(await pins(t, t.phone), [a.id, b.id]);
  await reorder(t, t.mac, [b.id, a.id], now - 30);
  assert.deepEqual(await pins(t, t.phone), [b.id, a.id], 'b (changed at now-50) is older than the reorder: it moves; a (now-10) is not taken');
  await reorder(t, t.mac, [a.id, b.id], now - 70);
  assert.deepEqual(await pins(t, t.phone), [b.id, a.id], 'the older reorder lost');
});

test('a device clock in the future cannot freeze an item', () => {
  assert.equal(changeTime(Date.now() + 3_600_000, 1000), 1000);
  assert.equal(changeTime('nope', 1000), 1000);
  assert.equal(changeTime(500, 1000), 500);
});

test("per-account: another account's pins and stars, lists and events stay out of reach", async (ctx) => {
  const t = await setup(ctx);
  const mine = await newChat(t);
  await pin(t, t.phone, mine.id, true);
  await star(t, t.phone, mine.id, mine.messageId, true);
  const internal = buildInternalServer({ auth: t.auth, bridge: t.bridge });
  const acct = (await internal.inject({ method: 'POST', url: '/internal/test-users', payload: { name: 'ci' } })).json();
  const tl = await t.app.inject({ method: 'POST', url: '/api/v1/auth/login', payload: { password: acct.password, totp: totpAt(base32Decode(acct.totpSecret), Math.floor(Date.now() / 30_000)) } });
  const other = { authorization: `Bearer ${tl.json().token}` };
  assert.deepEqual(await pins(t, other), []);
  assert.deepEqual(await favourites(t, other), []);
  assert.equal((await pin(t, other, mine.id, false)).statusCode, 404);
  assert.equal((await reorder(t, other, [mine.id])).json().changed, false);
  assert.equal((await star(t, other, mine.id, mine.messageId, false)).statusCode, 404);
  assert.deepEqual(await pins(t, t.mac), [mine.id]);
  const theirs = await newChat(t, other);
  const otherWs = await socket(t, other);
  const owner = await socket(t, t.mac);
  const from = owner.got.length;
  await pin(t, other, theirs.id, true);
  await star(t, other, theirs.id, theirs.messageId, true);
  assert.ok(await otherWs.next('pins'), 'the account itself hears it');
  await new Promise((r) => setTimeout(r, 100));
  assert.deepEqual(owner.got.slice(from).filter((e) => ['pins', 'favourite', 'chat'].includes(e.type)), [], "the owner's devices hear nothing");
  assert.deepEqual(await pins(t, t.mac), [mine.id]);
  assert.deepEqual(await pins(t, other), [theirs.id]);
});

test('migration: chats pinned before there was an order keep the order the apps showed (last activity first)', () => {
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), 'suslik-pins-db-'));
  const file = path.join(dir, 'x.sqlite');
  const db = openDb(file);
  const store = new Store(db);
  const mk = (key, updated, pinned, user = 1) => {
    const c = store.createChat({ sessionKey: key, at: updated, userId: user });
    store.updateChat(c.id, { pinned });
    return c.id;
  };
  const old = mk('a', 100, 1);
  const newest = mk('b', 300, 1);
  const unpinned = mk('c', 400, 0);
  const middle = mk('d', 200, 1);
  db.prepare("INSERT INTO users (id, name) VALUES (7, 'test')").run();
  const othersOnly = mk('e', 50, 1, 7);
  db.close();
  // A database of the release before: no order columns.
  const raw = openDb(file);
  raw.exec('ALTER TABLE chats DROP COLUMN pin_rank');
  raw.exec('ALTER TABLE chats DROP COLUMN pin_at');
  raw.exec('ALTER TABLE messages DROP COLUMN favourite_changed_at');
  raw.close();
  const migrated = new Store(openDb(file));
  const rank = (id) => migrated.db.prepare('SELECT pin_rank FROM chats WHERE id = ?').get(id).pin_rank;
  assert.deepEqual([rank(newest), rank(middle), rank(old), rank(unpinned), rank(othersOnly)], [1, 2, 3, 0, 1]);
  // Opening again changes nothing.
  migrated.db.prepare('UPDATE chats SET pin_rank = 9 WHERE id = ?').run(old);
  migrated.db.close();
  assert.equal(new Store(openDb(file)).chatById(old).pin_rank, 9);
});
