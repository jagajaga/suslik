// SPDX-License-Identifier: AGPL-3.0-only
import { test } from 'node:test';
import assert from 'node:assert/strict';
import { openDb, Store } from '../src/db.js';
import { Bridge } from '../src/bridge.js';
import { loadConfig } from './test-config.js';
import { chatMarkdown, exportFileName } from '../src/export.js';
import { FakeOpenClaw, row, telegramThread } from './fake-openclaw.js';

const settle = async () => { for (let i = 0; i < 20; i++) await new Promise((r) => setTimeout(r, 0)); };
const NOW = Date.UTC(2026, 9, 31, 22, 30) / 1000;

test('chatMarkdown writes a titled transcript with who, when, text and files', () => {
  const md = chatMarkdown({ title: '  Trip   to Madrid ', origin: 'app' }, [
    { role: 'user', text: 'Plan my trip', date: NOW - 120, attachments: [] },
    { role: 'assistant', text: 'Day 1: **Retiro**\n\n| a | b |\n|---|---|\n| 1 | 2 |', date: NOW - 60, attachments: [{ name: 'map.pdf', size: 2_500_000 }] },
    { role: 'assistant', text: '   ', date: NOW, attachments: [] },
  ], { now: NOW });
  assert.equal(md, [
    '# Trip to Madrid', '',
    '_Exported from Suslik on 2026-10-31 22:30 UTC._', '',
    '---', '', '**You** · 2026-10-31 22:28', '', 'Plan my trip', '',
    '---', '', '**Suslik** · 2026-10-31 22:29', '', 'Day 1: **Retiro**', '', '| a | b |', '|---|---|', '| 1 | 2 |', '',
    '- 📎 map.pdf (2.4 MB)', '',
  ].join('\n'));
});

test('chats that came from Telegram say so', () => {
  const md = chatMarkdown({ title: 'Main', origin: 'telegram' }, [], { now: NOW });
  assert.match(md, /^_Exported from Suslik on 2026-10-31 22:30 UTC\. This conversation was started in Telegram\._$/m);
});

test('exportFileName is safe and dated', () => {
  assert.equal(exportFileName('a/b: "c"?', NOW), 'a b c 2026-10-31.md');
  assert.equal(exportFileName('   ', NOW), 'chat 2026-10-31.md');
  assert.equal(exportFileName('x'.repeat(100), NOW), 'x'.repeat(60) + ' 2026-10-31.md');
});

test('exportChat returns every message oldest first, only to the chat owner', async () => {
  const store = new Store(openDb(':memory:'));
  const oc = new FakeOpenClaw();
  const bridge = new Bridge({ store, oc, config: loadConfig({ SUSLIK_PACE_MS: '0' }) });
  oc.sessions = [telegramThread(7)];
  oc.histories.set('agent:main:main:thread:1:7', [
    row('user', 'Что он хочет от меня?', { id: 'u1', ts: 1_000_000 }),
    row('assistant', 'Он просит **две** вещи', { id: 'a1', runId: 'r1', ts: 1_001_000, blocks: true }),
  ]);
  oc.connect();
  await settle();
  const [chat] = bridge.listChats();
  const out = await bridge.exportChat(chat.id, 1, NOW);
  assert.equal(out.filename, 'Что он хочет от меня 2026-10-31.md');
  assert.ok(out.markdown.indexOf('Что он хочет от меня?\n') < out.markdown.indexOf('Он просит **две** вещи'));
  assert.match(out.markdown, /started in Telegram/);
  await assert.rejects(bridge.exportChat(chat.id, 2, NOW), /Chat not found/);
});

test('exportChat pages through long chats without losing or reordering messages', async () => {
  const store = new Store(openDb(':memory:'));
  const bridge = new Bridge({ store, oc: new FakeOpenClaw(), config: loadConfig({ SUSLIK_PACE_MS: '0' }) });
  const chat = store.createChat({ sessionKey: 'agent:main:app:x', title: 'Long', origin: 'app' });
  store.updateChat(chat.id, { synced: 1 });
  for (let i = 1; i <= 1100; i++) store.addMessage(chat.id, { role: i % 2 ? 'user' : 'assistant', text: `m${i}`, date: NOW });
  const { markdown } = await bridge.exportChat(chat.id, 1, NOW);
  const seen = [...markdown.matchAll(/^m(\d+)$/gm)].map((m) => Number(m[1]));
  assert.equal(seen.length, 1100);
  assert.deepEqual(seen, Array.from({ length: 1100 }, (_, i) => i + 1));
});

test('deleted messages disappear everywhere in Suslik and stay deleted', async () => {
  const store = new Store(openDb(':memory:'));
  const bridge = new Bridge({ store, oc: new FakeOpenClaw(), config: loadConfig({ SUSLIK_PACE_MS: '0' }) });
  const events = [];
  bridge.on('messages.deleted', (e, u) => events.push([e, u]));
  const chat = store.createChat({ sessionKey: 'agent:main:app:d', title: 'D', origin: 'app' });
  store.updateChat(chat.id, { synced: 1 });
  for (let i = 1; i <= 4; i++) store.addMessage(chat.id, { role: i % 2 ? 'user' : 'assistant', text: `m${i}`, date: NOW });
  assert.deepEqual(bridge.deleteMessages(chat.id, [2, 4, 4, 'x', 99], 1), { deleted: [2, 4] });
  assert.deepEqual(events, [[{ chatId: chat.id, messageIds: [2, 4] }, 1]]);
  const h = await bridge.history(chat.id, 0, 50, 1);
  assert.deepEqual(h.messages.map((m) => m.text), ['m1', 'm3']);
  assert.equal(bridge.listChats(1)[0].lastMessage.text, 'm3');
  assert.equal(bridge.listChats(1)[0].unreadCount, 0, 'deleted replies are not unread');
  assert.equal(bridge.search(1, 'm4').messages.length, 0);
  assert.deepEqual(bridge.deleteMessages(chat.id, [2], 1), { deleted: [] }, 'idempotent');
  assert.throws(() => bridge.deleteMessages(chat.id, [1], 2), /Chat not found/);
});

test('Discuss on recordings: a chat whose session carries the discussion topic, seeded with what it is about', async () => {
  const store = new Store(openDb(':memory:'));
  const oc = new FakeOpenClaw();
  const bridge = new Bridge({ store, oc, config: loadConfig({ SUSLIK_PACE_MS: '0' }) });
  oc.connect();
  await settle();
  const calls = [];
  const ms = async (method, path, body) => {
    calls.push([method, path, body]);
    if (path === '/v1/discussions') return { start_payload: 'discuss-h1', recordings: [{ id: 'rec-00000001', title: 'Weekly sync' }] };
    return { remembered: true };
  };
  const chat = await bridge.discussMeetings(['rec-00000001', 'rec-00000001', '../x'], 1, ms);
  const topic = 2_000_000_000 + chat.id;
  assert.ok(topic < 2 ** 31, 'the meetings service takes topic ids below 2^31');
  assert.deepEqual(calls[0], ['POST', '/v1/discussions', { recording_ids: ['rec-00000001'] }]);
  assert.deepEqual(calls[1], ['POST', '/v1/discussions/discuss-h1/thread', { thread_id: topic }]);
  const created = oc.calls.find((c) => c.method === 'sessions.create');
  assert.equal(created.params.key, `agent:main:suslik:meeting:${topic}`, 'the hook finds the topic in the session key');
  assert.equal(chat.title, 'Weekly sync');
  assert.deepEqual(chat.meetingIds, ['rec-00000001']);
  assert.match(chat.lastMessage.text, /Weekly sync/);
  assert.equal(chat.unreadCount, 0);
  assert.ok(bridge.listChats(1).some((c) => c.id === chat.id), 'listed (it has its first line)');
  await assert.rejects(bridge.discussMeetings(['rec-00000001'], 2, ms), /owner/);
  await assert.rejects(bridge.discussMeetings([], 1, ms), /recordingIds/);
});
