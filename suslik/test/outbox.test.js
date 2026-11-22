// SPDX-License-Identifier: AGPL-3.0-only

// Outbox: owner messages stored while OpenClaw is down or restarting are delivered when it is back, in order,
// once per idempotency key, give up after the limit, and survive a gateway restart. OpenClaw is the in-process
// fake; "unreachable" is its socket dropping (disconnect) or chat.send failing like the real client does.
import { test } from 'node:test';
import assert from 'node:assert/strict';
import fs from 'node:fs';
import os from 'node:os';
import path from 'node:path';
import { openDb, Store } from '../src/db.js';
import { Bridge, outboxDelayMs } from '../src/bridge.js';
import { loadConfig } from './test-config.js';
import { FakeOpenClaw } from './fake-openclaw.js';

const tick = () => new Promise((r) => setTimeout(r, 0));
const settle = async () => { for (let i = 0; i < 20; i++) await tick(); };
const sleep = (ms) => new Promise((r) => setTimeout(r, ms));

function setup ({ env = {}, dbPath = ':memory:', oc = new FakeOpenClaw() } = {}) {
  const db = openDb(dbPath);
  const store = new Store(db);
  const bridge = new Bridge({ store, oc, config: loadConfig({ SUSLIK_PACE_MS: '0', ...env }) });
  const events = [];
  bridge.on('message', (e) => events.push(e));
  return { db, store, oc, bridge, events };
}

const sends = (oc) => oc.calls.filter((c) => c.method === 'chat.send');
const texts = async (bridge, chatId) => (await bridge.history(chatId, 0, 50)).messages.map((m) => m.text);

/** A chat that already has its OpenClaw session (one delivered message). */
async function liveChat (bridge, oc, title = 'Chat') {
  const chat = await bridge.createChat(title);
  await bridge.sendText(chat.id, { clientId: `${title}-first`, text: 'first' });
  oc.calls.length = 0;
  return chat;
}

test('OpenClaw down: the message waits (no ⚠️ note), is delivered on reconnect with its client id, the reply streams', async () => {
  const { oc, bridge, events } = setup();
  oc.connect();
  await settle();
  const chat = await liveChat(bridge, oc);
  oc.disconnect();
  const sent = await bridge.sendText(chat.id, { clientId: 'w-1', text: 'while the bot restarts' });
  assert.equal(sent.delivery, 'waiting');
  assert.equal(sends(oc).length, 0);
  assert.ok(events.some((e) => e.clientId === 'w-1' && e.delivery === 'waiting'), 'the app is told it waits');
  assert.deepEqual(await texts(bridge, chat.id), ['first', 'while the bot restarts']);
  assert.ok(!events.some((e) => e.delivery === 'failed' || /⚠️/.test(e.text)));

  oc.connect(); // the reconnect hook
  await settle();
  assert.deepEqual(sends(oc).map((c) => c.params.idempotencyKey), ['w-1']);
  assert.equal(sends(oc)[0].params.message, 'while the bot restarts');
  const delivered = bridge.store.messageByClient(chat.id, 'w-1');
  assert.equal(delivered.delivery, '');
  assert.ok(events.some((e) => e.clientId === 'w-1' && e.delivery === 'sent'), 'the app sees it go through');
  assert.equal(bridge.store.db.prepare('SELECT COUNT(*) AS n FROM outbox').get().n, 0);

  const key = bridge.store.chatById(chat.id).session_key;
  oc.push('chat', { runId: 'w-1', sessionKey: key, state: 'final', message: { role: 'assistant', content: [{ type: 'text', text: 'back and answering' }] } });
  assert.deepEqual(await texts(bridge, chat.id), ['first', 'while the bot restarts', 'back and answering']);
});

test('connection lost mid-send (the owner\'s case): waits, then goes on reconnect; a first message in a new chat too', async () => {
  const { oc, bridge } = setup();
  oc.connect();
  await settle();
  const chat = await liveChat(bridge, oc);
  oc.failSend = 'OpenClaw connection lost';
  oc.failSendCode = 'DISCONNECTED';
  const sent = await bridge.sendText(chat.id, { clientId: 'm-1', text: 'mid restart' });
  assert.equal(sent.delivery, 'waiting');
  oc.failSend = null;
  oc.disconnect();
  // A brand-new chat while the bot is away: its session is made when it is back.
  const fresh = await bridge.createChat('');
  const draft = await bridge.sendText(fresh.id, { clientId: 'm-2', text: 'new chat while away' });
  assert.equal(draft.delivery, 'waiting');
  assert.ok(bridge.store.chatById(fresh.id).session_key.startsWith('draft:'));
  oc.connect();
  await settle();
  assert.deepEqual(sends(oc).map((c) => c.params.idempotencyKey).sort(), ['m-1', 'm-1', 'm-2'], 'the failed attempt, then one delivery each');
  assert.ok(!bridge.store.chatById(fresh.id).session_key.startsWith('draft:'));
  assert.equal(bridge.store.messageByClient(chat.id, 'm-1').delivery, '');
  assert.equal(bridge.store.messageByClient(fresh.id, 'm-2').delivery, '');
});

test('ordering: one chat\'s waiting messages go oldest first, one at a time; a new send never overtakes them', async () => {
  const { oc, bridge } = setup();
  oc.connect();
  await settle();
  const chat = await liveChat(bridge, oc, 'A');
  const other = await liveChat(bridge, oc, 'B');
  oc.disconnect();
  for (const n of [1, 2, 3]) await bridge.sendText(chat.id, { clientId: `o-${n}`, text: `message ${n}` });
  await bridge.sendText(other.id, { clientId: 'x-1', text: 'other chat' });

  // On reconnect the first send is slow: everything else in that chat waits for it.
  let release;
  let inFlight = 0;
  let maxInFlight = 0;
  oc.onSend = async (p) => {
    inFlight++;
    maxInFlight = Math.max(maxInFlight, inFlight);
    if (p.idempotencyKey === 'o-1') await new Promise((r) => { release = r; });
    inFlight--;
  };
  oc.connect();
  await settle();
  // Sent meanwhile while connected: must queue behind o-1..o-3, not go first.
  const late = bridge.sendText(chat.id, { clientId: 'o-4', text: 'message 4' });
  await settle();
  assert.deepEqual(sends(oc).filter((c) => c.params.idempotencyKey.startsWith('o-')).map((c) => c.params.idempotencyKey), ['o-1']);
  release();
  assert.equal((await late).delivery, 'sent');
  await settle();
  const order = sends(oc).map((c) => c.params.idempotencyKey);
  assert.deepEqual(order.filter((k) => k.startsWith('o-')), ['o-1', 'o-2', 'o-3', 'o-4']);
  assert.ok(order.includes('x-1'), 'the other chat is delivered too');

  // Head in backoff while connected (OpenClaw busy): the next message still does not overtake it.
  oc.calls.length = 0;
  oc.failSend = 'busy';
  oc.failSendCode = 'UNAVAILABLE';
  assert.equal((await bridge.sendText(chat.id, { clientId: 'o-5', text: 'message 5' })).delivery, 'waiting');
  oc.failSend = null;
  oc.onSend = null;
  const row5 = bridge.outboxRow(chat.id, bridge.store.messageByClient(chat.id, 'o-5').id);
  assert.ok(row5.next_at > Date.now(), 'backoff scheduled');
  bridge.store.db.prepare('UPDATE outbox SET next_at = ? WHERE message_id = ?').run(Date.now() + 60_000, row5.message_id);
  await bridge.pumpOutbox(chat.id); // a sweep before the backoff ran out: nothing goes
  const sixth = await bridge.sendText(chat.id, { clientId: 'o-6', text: 'message 6' }); // the owner sends again: kicks the head first
  assert.equal(sixth.delivery, 'sent');
  assert.deepEqual(sends(oc).map((c) => c.params.idempotencyKey), ['o-5', 'o-5', 'o-6']);
  bridge.stopOutbox();
});

test('idempotency: every attempt and app retry uses the same key; OpenClaw taking it before the answer got lost runs it once', async () => {
  const { oc, bridge } = setup();
  oc.connect();
  await settle();
  const chat = await liveChat(bridge, oc);
  // OpenClaw accepts the message, then the socket drops before the answer arrives.
  oc.onSend = async () => { oc.onSend = null; oc.disconnect(); throw Object.assign(new Error('OpenClaw connection lost'), { code: 'DISCONNECTED' }); };
  oc.sentKeys = new Map([['i-1', 'taken']]); // already admitted on the OpenClaw side
  const sent = await bridge.sendText(chat.id, { clientId: 'i-1', text: 'only once please' });
  assert.equal(sent.delivery, 'waiting');
  // The phone retries while the bot is away: same message, nothing new stored.
  const retry = await bridge.sendText(chat.id, { clientId: 'i-1', text: 'only once please' });
  assert.equal(retry.id, sent.id);
  assert.equal(retry.delivery, 'waiting');
  oc.connect();
  await settle();
  const keys = sends(oc).map((c) => c.params.idempotencyKey);
  assert.ok(keys.length >= 2 && keys.every((k) => k === 'i-1'), `same key every time: ${keys}`);
  assert.equal(oc.sentKeys.size, 1, 'OpenClaw saw one turn');
  assert.equal(bridge.store.messageByClient(chat.id, 'i-1').delivery, '');
  assert.equal((await texts(bridge, chat.id)).filter((t) => t === 'only once please').length, 1);

  // Without a client id the key is made once and kept across attempts.
  oc.failSend = 'down';
  await bridge.sendText(chat.id, { text: 'no client id' });
  const k1 = sends(oc).at(-1).params.idempotencyKey;
  oc.failSend = null;
  await bridge.pumpOutbox(chat.id, { now: true });
  assert.equal(sends(oc).at(-1).params.idempotencyKey, k1);
  bridge.stopOutbox();
});

test('the transcript showing a waiting message (OpenClaw took it) marks it delivered without sending it again', async () => {
  const { oc, bridge } = setup();
  oc.connect();
  await settle();
  const chat = await liveChat(bridge, oc);
  oc.disconnect();
  const sent = await bridge.sendText(chat.id, { clientId: 't-1', text: 'was it taken?' });
  const key = bridge.store.chatById(chat.id).session_key;
  oc.push('session.message', { sessionKey: key, message: { role: 'user', content: 'was it taken?', idempotencyKey: 't-1:user', __openclaw: { id: 'oc-t1' } } });
  assert.equal(bridge.store.message(chat.id, sent.id).delivery, '');
  oc.connect();
  await settle();
  assert.equal(sends(oc).length, 0);

  // The same found by a history resync after reconnecting (inside its transaction).
  oc.disconnect();
  const second = await bridge.sendText(chat.id, { clientId: 't-2', text: 'and this one?' });
  oc.histories.set(key, [{ role: 'user', content: 'and this one?', idempotencyKey: 't-2:user', __openclaw: { id: 'oc-t2' } }]);
  oc.ready = true;
  await bridge.syncChat(bridge.store.chatById(chat.id));
  assert.equal(bridge.store.message(chat.id, second.id).delivery, '');
  assert.equal(bridge.outboxRow(chat.id, second.id), undefined);
});

test('give-up: after the limit the waiting messages fail with the app\'s error shape; Resend delivers with the same key', async () => {
  const { oc, bridge, events } = setup({ env: { SUSLIK_OUTBOX_GIVE_UP_MIN: '0.001' } }); // 60 ms
  oc.connect();
  await settle();
  const chat = await liveChat(bridge, oc);
  oc.disconnect();
  await bridge.sendText(chat.id, { clientId: 'g-1', text: 'one' });
  await bridge.sendText(chat.id, { clientId: 'g-2', text: 'two' });
  await bridge.pumpAllOutbox();
  assert.equal(bridge.store.messageByClient(chat.id, 'g-1').delivery, 'waiting', 'not before the limit');
  await sleep(80);
  await bridge.pumpAllOutbox(); // the health sweep, OpenClaw still away
  for (const cid of ['g-1', 'g-2']) {
    const m = (await bridge.history(chat.id, 0, 50)).messages.find((x) => x.clientId === cid);
    assert.equal(m.delivery, 'failed');
    assert.equal(m.deliveryError.status, 503);
    assert.match(m.deliveryError.error, /not reachable/);
    assert.ok(events.some((e) => e.clientId === cid && e.delivery === 'failed'));
  }
  assert.ok(!(await texts(bridge, chat.id)).some((t) => /⚠️/.test(t)));
  oc.connect();
  await settle();
  assert.equal(sends(oc).length, 0, 'a failed message is not sent behind the owner\'s back');
  // Resend (the app posts the same client id): back in the queue and delivered now.
  const resent = await bridge.sendText(chat.id, { clientId: 'g-1', text: 'one' });
  assert.equal(resent.delivery, 'sent');
  assert.deepEqual(sends(oc).map((c) => c.params.idempotencyKey), ['g-1']);
  assert.equal(bridge.store.messageByClient(chat.id, 'g-2').delivery, 'failed');
});

test('restart persistence: messages waiting when the gateway stopped are delivered in order after it starts again', async () => {
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), 'outbox-'));
  const dbPath = path.join(dir, 'suslik.sqlite');
  const a = setup({ dbPath });
  a.oc.connect();
  await settle();
  const chat = await liveChat(a.bridge, a.oc);
  a.oc.disconnect();
  for (const n of [1, 2]) await a.bridge.sendText(chat.id, { clientId: `p-${n}`, text: `persist ${n}` });
  a.bridge.stopOutbox();
  a.db.close(); // gateway stopped

  const b = setup({ dbPath }); // gateway started again, OpenClaw not yet ready
  await b.bridge.startOutbox();
  assert.deepEqual((await b.bridge.history(chat.id, 0, 50)).messages.map((m) => m.delivery), ['sent', 'waiting', 'waiting']);
  b.oc.connect();
  await settle();
  assert.deepEqual(sends(b.oc).map((c) => c.params.idempotencyKey), ['p-1', 'p-2']);
  assert.deepEqual((await b.bridge.history(chat.id, 0, 50)).messages.map((m) => m.delivery), ['sent', 'sent', 'sent']);
  b.bridge.stopOutbox();
  b.db.close();
  fs.rmSync(dir, { recursive: true, force: true });
});

test('telegram mirror copies a queued message only once it is delivered; a deleted waiting message is never sent', async () => {
  const { oc, bridge } = setup();
  const copied = [];
  bridge.mirror = {
    sessionKeyForNewChat: async () => null, markOneWay () {}, attach: async (c) => c, noteAppRun () {},
    userMessage: (c, m) => copied.push(m.client_id), chatChanged () {}, runFinished () {}, isForkedRow: () => false,
  };
  oc.connect();
  await settle();
  const chat = await liveChat(bridge, oc);
  copied.length = 0;
  oc.disconnect();
  await bridge.sendText(chat.id, { clientId: 'tg-1', text: 'mirror me later' });
  const gone = await bridge.sendText(chat.id, { clientId: 'tg-2', text: 'deleted while waiting' });
  bridge.deleteMessages(chat.id, [gone.id]);
  assert.deepEqual(copied, [], 'nothing copied while waiting');
  oc.connect();
  await settle();
  assert.deepEqual(copied, ['tg-1']);
  assert.deepEqual(sends(oc).map((c) => c.params.idempotencyKey), ['tg-1']);
});

test('backoff while connected: 2, 4, 8 … capped at 60 s, honours retryAfterMs', () => {
  assert.deepEqual([1, 2, 3, 4, 5, 6, 7, 12].map((n) => outboxDelayMs(n)), [2000, 4000, 8000, 16000, 32000, 60000, 60000, 60000]);
  assert.equal(outboxDelayMs(1, 35_000), 35_000);
});
