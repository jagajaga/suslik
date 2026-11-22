// SPDX-License-Identifier: AGPL-3.0-only

// Threads the bot opens for the owner (sessions_spawn visible:true) are real chats in the app.
// Row shapes are the live ones of OpenClaw 2026.10.9 (sessions.list, 2026-11-05).
import { test } from 'node:test';
import assert from 'node:assert/strict';
import { openDb, Store } from '../src/db.js';
import { Bridge } from '../src/bridge.js';
import { loadConfig } from './test-config.js';
import { FakeOpenClaw, row, telegramThread } from './fake-openclaw.js';

const PARENT = 'agent:main:main:thread:1:7';
const KEY = 'agent:main:dashboard:a5422874-3a19-4900-88ce-30ab22dceb27';
const settle = async () => { for (let i = 0; i < 20; i++) await new Promise((r) => setTimeout(r, 0)); };

function setup () {
  const store = new Store(openDb(':memory:'));
  const oc = new FakeOpenClaw();
  const bridge = new Bridge({ store, oc, config: loadConfig({ SUSLIK_PACE_MS: '0' }) });
  return { store, oc, bridge };
}

const thread = (over = {}) => ({
  key: KEY, kind: 'direct', classification: 'direct', chatType: 'direct', createdVia: 'spawn', createdActor: { type: 'agent', id: 'main' },
  spawnedBy: PARENT, parentSessionKey: PARENT, spawnDepth: 1, label: 'Чиним маршрутизацию', sessionId: 'sid-thread', updatedAt: Date.now(), ...over,
});

const notConversations = [
  { key: 'agent:main:subagent:c8717905', kind: 'direct', classification: 'direct', createdVia: 'spawn', createdActor: { type: 'agent', id: 'main' }, spawnedBy: PARENT, label: 'Триаж почты' },
  { key: 'agent:main:cron:66027b12', kind: 'direct', classification: 'cron', createdVia: 'cron', createdActor: { type: 'system' }, label: 'Automation: Memory Dreaming' },
  { key: 'agent:main:explicit:eval-1', kind: 'direct', classification: 'explicit', createdVia: 'run', spawnedBy: PARENT },
  { key: 'agent:main:recovered:0a1', kind: 'direct', classification: 'custom', createdVia: 'run' },
  { key: 'agent:main:dashboard:operator', kind: 'direct', classification: 'direct', createdVia: 'operator', createdActor: { type: 'human' }, parentSessionKey: PARENT },
  { key: 'agent:main:dashboard:not-spawned', kind: 'direct', classification: 'direct', createdVia: 'operator', createdActor: { type: 'agent' }, spawnedBy: PARENT },
  { key: 'agent:main:dashboard:human-spawn', kind: 'direct', classification: 'direct', createdVia: 'spawn', createdActor: { type: 'human' }, spawnedBy: PARENT },
  { key: 'agent:main:dashboard:from-cron', kind: 'direct', classification: 'direct', createdVia: 'spawn', createdActor: { type: 'agent' }, spawnedBy: 'agent:main:cron:66027b12' },
  { key: 'agent:main:dashboard:no-parent', kind: 'direct', classification: 'direct', createdVia: 'spawn', createdActor: { type: 'agent' } },
];

test('only the thread the bot opened from one of his chats becomes a chat, under its label, with its whole history', async () => {
  const { oc, bridge, store } = setup();
  oc.sessions = [telegramThread(7), ...notConversations, thread()];
  oc.histories.set(PARENT, [row('user', 'make a thread', { id: 'p1', ts: 1_000_000 })]);
  oc.histories.set(KEY, Array.from({ length: 150 }, (_, i) => row(i % 2 ? 'assistant' : 'user', `line ${i}`, { id: `m${i}`, ts: 1_000_000 + i * 1000 })));
  oc.connect();
  await settle();
  assert.deepEqual(store.chats().map((c) => c.session_key).sort(), [KEY, PARENT].sort());
  const chat = bridge.listChats().find((c) => store.chatById(c.id).session_key === KEY);
  assert.equal(chat.title, 'Чиним маршрутизацию');
  assert.equal(chat.readOnly, false);
  assert.equal(chat.lastMessage.text, 'line 149');
  assert.equal((await bridge.history(chat.id, 0, 200)).messages.length, 150, 'all of it, not the usual first 60');
  assert.ok(oc.calls.some((c) => c.method === 'sessions.messages.subscribe' && c.params.key === KEY), 'live');
});

test('the label stays the name: automatic naming does not replace it', async () => {
  const { oc, bridge, store } = setup();
  oc.sessions = [telegramThread(7), thread()];
  oc.connect();
  await settle();
  const chat = store.chatByKey(KEY);
  store.updateChat(chat.id, { auto_title: 'Something else' });
  assert.equal(bridge.chatView(store.chatById(chat.id)).title, 'Чиним маршрутизацию');
});

test('a thread without a label is named from its first message', async () => {
  const { oc, bridge, store } = setup();
  oc.sessions = [telegramThread(7), thread({ label: undefined })];
  oc.histories.set(PARENT, [row('user', 'make a thread', { id: 'p1', ts: 1_000_000 })]);
  oc.histories.set(KEY, [row('user', 'Разобраться с почтой\nдальше', { id: 'u1', ts: 1_000_000 })]);
  oc.connect();
  await settle();
  const c = store.chatByKey(KEY);
  assert.equal(c.title, 'Разобраться с почтой');
  assert.equal(c.title_locked, 0);
  assert.equal(bridge.listChats().length, 2);
});

test('a label set after the thread appeared becomes its name', async () => {
  const { oc, store } = setup();
  oc.sessions = [telegramThread(7), thread({ label: undefined })];
  oc.connect();
  await settle();
  assert.equal(store.chatByKey(KEY).title, 'Untitled');
  oc.push('sessions.changed', { sessionKey: KEY, session: thread({ label: 'Later' }) });
  await settle();
  assert.equal(store.chatByKey(KEY).title, 'Later');
});

test('a thread listed before the chat it was spawned from still appears, also one spawned from a thread', async () => {
  const { oc, store } = setup();
  const nested = thread({ key: 'agent:main:dashboard:nested', spawnedBy: KEY, label: 'Nested' });
  oc.sessions = [nested, thread(), telegramThread(7)];
  oc.connect();
  await settle();
  assert.equal(store.chatByKey(KEY).origin, 'app');
  assert.equal(store.chatByKey(nested.key).title, 'Nested');
});

test('appears live, with its history, and new rows arrive as the bot writes', async () => {
  const { oc, bridge, store } = setup();
  oc.sessions = [telegramThread(7)];
  oc.connect();
  await settle();
  const before = oc.calls.length;
  oc.histories.set(KEY, [row('user', 'the task', { id: 'u1', ts: 1_000_000 })]);
  oc.push('sessions.changed', { sessionKey: KEY, session: thread() });
  await settle();
  const chat = store.chatByKey(KEY);
  assert.ok(chat, 'imported from the event');
  assert.ok(oc.calls.slice(before).some((c) => c.method === 'chat.history' && c.params.sessionKey === KEY && c.params.limit === 1000));
  oc.push('session.message', { sessionKey: KEY, message: row('assistant', 'working on it', { id: 'a1', runId: 'r1', ts: 1_001_000 }) });
  await settle();
  assert.deepEqual((await bridge.history(chat.id, 0, 10)).messages.map((m) => m.text), ['the task', 'working on it']);
});

test('he can write in it: the message goes to that session', async () => {
  const { oc, bridge, store } = setup();
  oc.sessions = [telegramThread(7), thread()];
  oc.connect();
  await settle();
  const sent = await bridge.sendText(store.chatByKey(KEY).id, { clientId: 'c1', text: 'how is it going?' });
  assert.equal(sent.delivery, 'sent');
  assert.equal(oc.calls.find((c) => c.method === 'chat.send').params.sessionKey, KEY);
});

test('belongs to whoever owns the chat it came from', async () => {
  const { oc, store } = setup();
  store.db.prepare("INSERT INTO users (id, name) VALUES (5, 'test')").run();
  store.createChat({ sessionKey: 'agent:main:dashboard:app-chat', origin: 'app', userId: 5 });
  oc.sessions = [thread({ spawnedBy: 'agent:main:dashboard:app-chat' })];
  oc.connect();
  await settle();
  assert.equal(store.chatByKey(KEY).user_id, 5);
});

test('deleted: stays gone; a thread of a deleted chat is not imported', async () => {
  const { oc, bridge, store } = setup();
  oc.sessions = [telegramThread(7), thread()];
  oc.connect();
  await settle();
  await bridge.deleteChat(store.chatByKey(KEY).id, 1);
  await bridge.syncRoster();
  assert.ok(!bridge.listChats().some((c) => c.title === 'Чиним маршрутизацию'));

  store.updateChat(store.chatByKey(PARENT).id, { deleted: 1 });
  const other = thread({ key: 'agent:main:dashboard:other' });
  oc.push('sessions.changed', { sessionKey: other.key, session: other });
  await settle();
  assert.equal(store.chatByKey(other.key), undefined);
});

test('the hourly cleanup of empty app chats leaves a thread alone', async () => {
  const { oc, bridge, store } = setup();
  oc.sessions = [telegramThread(7), thread()];
  oc.connect();
  await settle();
  const chat = store.chatByKey(KEY);
  store.updateChat(chat.id, { created_at: 1000 });
  await bridge.cleanupEmptyAppChats();
  assert.equal(store.chatById(chat.id).deleted, 0);
  assert.ok(!oc.calls.some((c) => c.method === 'sessions.delete'));
});
