// SPDX-License-Identifier: AGPL-3.0-only
import { test } from 'node:test';
import assert from 'node:assert/strict';
import fs from 'node:fs';
import os from 'node:os';
import path from 'node:path';
import { openDb, Store } from '../src/db.js';
import { Bridge } from '../src/bridge.js';
import { loadConfig } from './test-config.js';
import { TelegramMirror } from '../src/telegram-mirror.js';
import { mdToTelegramHtml, splitForTelegram, visibleLength } from '../src/telegram-format.js';
import { FakeOpenClaw, row, telegramThread } from './fake-openclaw.js';
import { until } from './wait.js';

const OWNER_TG = '1';
const tick = () => new Promise((r) => setTimeout(r, 0));
const settle = async () => { for (let i = 0; i < 20; i++) await tick(); };

/** Bot API stand-in: records calls; topics get ids from 500, messages from 9000. */
class FakeTelegram {
  constructor () {
    this.calls = [];
    this.nextThread = 500;
    this.nextMsg = 9000;
    this.fail = {};
  }

  async call (method, params, file = null) {
    this.calls.push({ method, params, file });
    if (this.fail[method]) throw Object.assign(new Error(this.fail[method]), { status: 400, description: this.fail[method] });
    if (method === 'createForumTopic') return { message_thread_id: this.nextThread++, name: params.name };
    if (method === 'editForumTopic') return true;
    return { message_id: this.nextMsg++ };
  }

  sent (thread) {
    return this.calls.filter((c) => c.method.startsWith('send') && (thread == null || c.params.message_thread_id === thread));
  }
}

function setup ({ env = {}, files = null } = {}) {
  const store = new Store(openDb(':memory:'));
  const oc = new FakeOpenClaw();
  const config = loadConfig({
    SUSLIK_PACE_MS: '0', SUSLIK_TELEGRAM_TOKEN: 'x', SUSLIK_TELEGRAM_CHAT_ID: OWNER_TG,
    SUSLIK_TELEGRAM_SETTLE_MS: '0', SUSLIK_TELEGRAM_RENAME_MS: '0', ...env,
  });
  const bridge = new Bridge({ store, oc, config, files });
  const tg = new FakeTelegram();
  const mirror = new TelegramMirror({ store, files, api: tg, oc, config });
  bridge.mirror = mirror;
  const done = async () => {
    for (let i = 0; i < 5; i++) {
      await settle();
      await new Promise((r) => setTimeout(r, 5));
      await mirror.idle();
    }
  };
  return { store, oc, bridge, tg, mirror, done };
}

const keyOf = (bridge, id) => bridge.store.chatById(id).session_key;
const final = (oc, key, runId, text) => oc.push('chat', { runId, sessionKey: key, state: 'final', message: { role: 'assistant', content: [{ type: 'text', text }] } });

// --- formatting ---

test('markdown becomes Telegram HTML', () => {
  assert.equal(mdToTelegramHtml('**bold** and *it* and _it2_ and ~~gone~~'), '<b>bold</b> and <i>it</i> and <i>it2</i> and <s>gone</s>');
  assert.equal(mdToTelegramHtml('a < b & c > d'), 'a &lt; b &amp; c &gt; d');
  assert.equal(mdToTelegramHtml('snake_case_name and 2*3*4 stay'), 'snake_case_name and 2*3*4 stay');
  assert.equal(mdToTelegramHtml('use `x <y> **z**`'), 'use <code>x &lt;y&gt; **z**</code>');
  assert.equal(mdToTelegramHtml('[site](https://a.b/?q=1&r=2) [bad](javascript:alert(1))'), '<a href="https://a.b/?q=1&amp;r=2">site</a> [bad](javascript:alert(1))');
  assert.equal(mdToTelegramHtml('## Plan\n- one\n- **two**'), '<b>Plan</b>\n• one\n• <b>two</b>');
  assert.equal(mdToTelegramHtml('```js\nif (a < b) **x**\n```'), '<pre><code class="language-js">if (a &lt; b) **x**</code></pre>');
  assert.equal(mdToTelegramHtml('> quoted *line*\n> two'), '<blockquote>quoted <i>line</i>\ntwo</blockquote>');
  assert.equal(mdToTelegramHtml('| a | b |\n|---|---|\n| 1 | 2 |'), '<pre>| a | b |\n| 1 | 2 |</pre>');
});

test('long replies split within Telegram limits, code blocks stay balanced', () => {
  const para = (i) => `Paragraph ${i} ` + 'word '.repeat(150).trim() + '.';
  const md = Array.from({ length: 12 }, (_, i) => para(i)).join('\n\n');
  const parts = splitForTelegram(md);
  assert.ok(parts.length >= 3);
  for (const p of parts) assert.ok(visibleLength(p) <= 4096, `part of ${visibleLength(p)} chars`);
  const words = (s) => s.replace(/<[^>]+>/g, '').split(/\s+/).filter(Boolean);
  assert.deepEqual(parts.flatMap(words), words(md), 'nothing lost or repeated');
  assert.ok(parts.every((p) => /^Paragraph \d+/.test(p)), 'cut between paragraphs');

  const code = '```py\n' + Array.from({ length: 400 }, (_, i) => `print(${i})  # line`).join('\n') + '\n```';
  const cparts = splitForTelegram('Here:\n\n' + code);
  assert.ok(cparts.length >= 2);
  for (const p of cparts) {
    assert.ok(visibleLength(p) <= 4096);
    assert.equal((p.match(/<pre>/g) || []).length, (p.match(/<\/pre>/g) || []).length, 'every part closes its code block');
  }
  assert.match(cparts[1], /^<pre><code class="language-py">/, 'reopened with its language');
  assert.deepEqual(splitForTelegram('  '), []);
});

// --- topics and sessions ---

test('a new chat gets a topic whose Telegram session it shares; message and final reply are copied once', async () => {
  const { oc, bridge, tg, done } = setup();
  oc.connect();
  await settle();
  const chat = await bridge.createChat('');
  await bridge.sendText(chat.id, { clientId: 'c1', text: 'Plan my trip to Madrid' });
  const topic = tg.calls.find((c) => c.method === 'createForumTopic');
  assert.deepEqual(topic.params, { chat_id: OWNER_TG, name: 'Plan my trip to Madrid' });
  const key = keyOf(bridge, chat.id);
  assert.equal(key, 'agent:main:main:thread:1:500', 'the chat IS the topic\'s Telegram session');
  assert.equal(oc.calls.find((c) => c.method === 'sessions.create').params.key, key);
  await done();
  let sent = tg.sent(500);
  assert.equal(sent.length, 1);
  assert.equal(sent[0].params.text, '📱 Plan my trip to Madrid', 'marked as sent from the app');

  // Streaming: nothing reaches Telegram until the run ends.
  oc.push('chat', { runId: 'c1', sessionKey: key, state: 'delta', deltaText: 'Day 1', message: { role: 'assistant', content: [{ type: 'text', text: 'Day 1' }] } });
  oc.push('chat', { runId: 'c1', sessionKey: key, state: 'delta', deltaText: ': **Retiro**', message: { role: 'assistant', content: [{ type: 'text', text: 'Day 1: **Retiro**' }] } });
  await done();
  assert.equal(tg.sent(500).length, 1, 'no partial chunks');
  final(oc, key, 'c1', 'Day 1: **Retiro**, then Prado');
  await done();
  sent = tg.sent(500);
  assert.equal(sent.length, 2);
  assert.equal(sent[1].params.text, 'Day 1: <b>Retiro</b>, then Prado');
  assert.equal(sent[1].params.parse_mode, 'HTML');

  // The transcript row of the same reply, a replayed final, a resync: no second copy.
  oc.push('session.message', { sessionKey: key, message: row('assistant', 'Day 1: **Retiro**, then Prado', { id: 'oc-a1', runId: 'c1' }) });
  final(oc, key, 'c1', 'Day 1: **Retiro**, then Prado');
  oc.histories.set(key, [row('user', 'Plan my trip to Madrid', { id: 'oc-u', idempotencyKey: 'c1:user' }), row('assistant', 'Day 1: **Retiro**, then Prado', { id: 'oc-a1', runId: 'c1' })]);
  await bridge.syncChat(bridge.store.chatById(chat.id));
  await done();
  assert.equal(tg.sent(500).length, 2);
  assert.equal((await bridge.history(chat.id, 0, 50)).messages.length, 2);
});

test('@-mentions in the copy: bold, and not taken by Telegram for a @username; the bot still gets its context block', async () => {
  const { oc, bridge, tg, done } = setup();
  oc.connect();
  await settle();
  const chat = await bridge.createChat('Prep');
  await bridge.sendText(chat.id, { clientId: 'm1', text: 'Ask @Gregory about it', mentions: [{ ref: `chat:${chat.id}`, label: 'Gregory', offset: 4, length: 8 }] });
  await done();
  assert.deepEqual(tg.sent(500).map((c) => c.params.text), ['📱 Ask <b>@\u2060Gregory</b> about it']);
  assert.match(oc.calls.filter((c) => c.method === 'chat.send').at(-1).params.message, /\[Suslik mentions: /);
});

test('a turn written in the Telegram topic shows in the app and is never copied back', async () => {
  const { oc, bridge, tg, done } = setup();
  oc.connect();
  await settle();
  const chat = await bridge.createChat('');
  await bridge.sendText(chat.id, { clientId: 'c1', text: 'hi' });
  const key = keyOf(bridge, chat.id);
  final(oc, key, 'c1', 'hello');
  await done();
  const before = tg.sent().length;
  // The owner writes in the topic: OpenClaw runs the same session and answers in Telegram itself.
  oc.push('session.message', { sessionKey: key, message: row('user', 'and from telegram', { id: 'tg-u', runId: 'tg-run' }) });
  oc.push('chat', { runId: 'tg-run', sessionKey: key, state: 'delta', deltaText: 'tg answer', message: { role: 'assistant', content: [{ type: 'text', text: 'tg answer' }] } });
  final(oc, key, 'tg-run', 'tg answer');
  oc.push('session.message', { sessionKey: key, message: row('assistant', 'tg answer', { id: 'tg-a', runId: 'tg-run' }) });
  await done();
  assert.equal(tg.sent().length, before, 'Telegram-origin turn not copied (OpenClaw delivered it)');
  const texts = (await bridge.history(chat.id, 0, 50)).messages.map((m) => m.text);
  assert.deepEqual(texts, ['hi', 'hello', 'and from telegram', 'tg answer'], 'both directions in the app chat');
  assert.equal(bridge.listChats().length, 1, 'no second (Telegram) chat for the shared session');
  oc.push('sessions.changed', { sessionKey: key, session: { channel: 'telegram', kind: 'direct', classification: 'thread', lastChannel: 'telegram' } });
  assert.equal(bridge.listChats().length, 1);
});

test('writing from the app into a Telegram-origin chat copies the message and its reply into that topic (or the DM) once', async () => {
  const { oc, bridge, tg, mirror, done } = setup();
  const mainKey = 'agent:main:main';
  oc.sessions = [telegramThread(7), { key: mainKey, kind: 'direct', classification: 'main', channel: 'telegram', sessionId: 'sid-main', updatedAt: Date.now() }];
  oc.connect();
  await settle();
  const topicChat = bridge.store.chatByKey('agent:main:main:thread:1:7');
  const mainChat = bridge.store.chatByKey(mainKey);
  assert.equal(topicChat.origin, 'telegram');
  assert.equal(mainChat.origin, 'telegram');

  // A turn started in Telegram (before): OpenClaw delivered it there, never copied.
  oc.push('session.message', { sessionKey: topicChat.session_key, message: row('user', 'telegram q', { id: 'q', runId: 'r-tg' }) });
  final(oc, topicChat.session_key, 'r-tg', 'telegram a');
  await done();
  assert.equal(tg.sent().length, 0);

  await bridge.sendText(topicChat.id, { clientId: 'app-1', text: 'from the app' });
  assert.equal(oc.calls.filter((c) => c.method === 'chat.send').at(-1).params.sessionKey, 'agent:main:main:thread:1:7');
  await done();
  assert.deepEqual(tg.sent(7).map((c) => c.params.text), ['📱 from the app'], 'into its own topic, marked as from the app');
  final(oc, topicChat.session_key, 'app-1', 'the **answer**');
  await done();
  assert.deepEqual(tg.sent(7).map((c) => c.params.text), ['📱 from the app', 'the <b>answer</b>']);
  // The transcript rows of the same turn, a replayed final, a retried send, a resync: nothing again.
  oc.push('session.message', { sessionKey: topicChat.session_key, message: row('user', 'from the app', { id: 'oc-u', idempotencyKey: 'app-1:user' }) });
  oc.push('session.message', { sessionKey: topicChat.session_key, message: row('assistant', 'the **answer**', { id: 'oc-a', runId: 'app-1' }) });
  final(oc, topicChat.session_key, 'app-1', 'the **answer**');
  await bridge.sendText(topicChat.id, { clientId: 'app-1', text: 'from the app' });
  await bridge.syncChat(bridge.store.chatById(topicChat.id));
  await done();
  assert.equal(tg.sent().length, 2, 'each copied once');
  assert.ok(!tg.calls.some((c) => c.method === 'createForumTopic' || c.method === 'editForumTopic'), 'his topic is neither made nor renamed');
  assert.equal(keyOf(bridge, topicChat.id), 'agent:main:main:thread:1:7', 'no fork: the same session');

  // A later Telegram turn in the same chat is still OpenClaw's to deliver.
  oc.push('session.message', { sessionKey: topicChat.session_key, message: row('user', 'telegram again', { id: 'q2', runId: 'r-tg2' }) });
  final(oc, topicChat.session_key, 'r-tg2', 'telegram b');
  await done();
  assert.equal(tg.sent().length, 2);

  // The main DM session: the DM root, no topic.
  await bridge.sendText(mainChat.id, { clientId: 'app-m', text: 'main from the app' });
  final(oc, mainKey, 'app-m', 'main answer');
  await done();
  const root = tg.sent().slice(2);
  assert.deepEqual(root.map((c) => c.params.text), ['📱 main from the app', 'main answer']);
  assert.ok(root.every((c) => !('message_thread_id' in c.params) && c.params.chat_id === OWNER_TG), 'DM root');

  // Switched off: written, not copied.
  mirror.setOn(1, false);
  await bridge.sendText(topicChat.id, { clientId: 'app-off', text: 'quiet' });
  final(oc, topicChat.session_key, 'app-off', 'quiet answer');
  await done();
  assert.equal(tg.sent().length, 4);
});

test('Telegram chats, test accounts and the switched-off mirror are not copied', async () => {
  const { oc, bridge, tg, mirror, done } = setup();
  oc.sessions = [telegramThread(7)];
  oc.connect();
  await settle();
  const tgChat = bridge.listChats().find((c) => c.origin === 'telegram') || bridge.store.chats().find((c) => c.origin === 'telegram');
  oc.push('session.message', { sessionKey: tgChat.sessionKey ?? tgChat.session_key, message: row('user', 'telegram q', { id: 'q', runId: 'r7' }) });
  final(oc, tgChat.sessionKey ?? tgChat.session_key, 'r7', 'telegram a');
  const test = await bridge.createChat('', 2);
  await bridge.sendText(test.id, { clientId: 't1', text: 'ping' }, 2);
  assert.match(keyOf(bridge, test.id), /dashboard/, 'test accounts keep ordinary sessions');
  mirror.setOn(1, false);
  const off = await bridge.createChat('');
  await bridge.sendText(off.id, { clientId: 'o1', text: 'quiet' });
  final(oc, keyOf(bridge, off.id), 'o1', 'ok');
  assert.match(keyOf(bridge, off.id), /dashboard/);
  await done();
  assert.equal(tg.calls.length, 0);
  assert.deepEqual(mirror.settingsJson(1), { available: true, enabled: false });
  assert.deepEqual(mirror.settingsJson(2), { available: false, enabled: false });
});

test('a thread the bot opened: nothing in Telegram until he writes; then its topic, under its label, one conversation; never imported twice', async () => {
  const { oc, bridge, store, tg, done } = setup();
  const key = 'agent:main:dashboard:a5422874';
  const row0 = { key, kind: 'direct', classification: 'direct', createdVia: 'spawn', createdActor: { type: 'agent', id: 'main' }, spawnedBy: 'agent:main:main:thread:1:7', label: 'Чиним маршрутизацию', sessionId: 'sid-t', updatedAt: Date.now() };
  oc.sessions = [{ key: 'agent:main:main:thread:1:7', kind: 'direct', classification: 'thread', channel: 'telegram', sessionId: 's7', updatedAt: Date.now() }, row0];
  oc.histories.set(key, [row('user', 'the task', { id: 'u1', ts: 1_000_000 }), row('assistant', 'done', { id: 'a1', runId: 'r0', ts: 1_001_000 })]);
  oc.connect();
  await done();
  const chat = store.chatByKey(key);
  assert.equal(tg.calls.length, 0, 'importing it posts nothing');

  await bridge.sendText(chat.id, { clientId: 'c1', text: 'how is it going?' });
  await done();
  assert.equal(tg.calls.find((c) => c.method === 'createForumTopic').params.name, 'Чиним маршрутизацию');
  const moved = store.chatById(chat.id).session_key;
  assert.equal(moved, 'agent:main:main:thread:1:500', 'forked into the topic session like any app chat');
  assert.equal(oc.calls.find((c) => c.method === 'chat.send').params.sessionKey, moved);
  assert.equal(tg.sent(500).at(-1).params.text, '📱 how is it going?');

  // The dashboard session is still in OpenClaw's list: it must not come back as a second chat.
  const count = bridge.listChats().length;
  await bridge.syncRoster();
  oc.push('sessions.changed', { sessionKey: key, session: row0 });
  await done();
  assert.equal(store.chatByKey(key), undefined);
  assert.equal(bridge.listChats().length, count);
  assert.deepEqual((await bridge.history(chat.id, 0, 10)).messages.map((m) => m.text), ['the task', 'done', 'how is it going?']);
});

test('topic follows the chat name', async () => {
  const { oc, bridge, tg, store, done } = setup();
  oc.connect();
  await settle();
  const chat = await bridge.createChat('');
  await bridge.sendText(chat.id, { clientId: 'c1', text: 'first words' });
  await done();
  // The namer's title, then the owner's own.
  bridge.emitChat(store.updateChat(chat.id, { auto_title: 'Madrid trip' }));
  await done();
  await bridge.updateChat(chat.id, { title: 'Holidays' }, 1);
  await done();
  const edits = tg.calls.filter((c) => c.method === 'editForumTopic').map((c) => c.params);
  assert.deepEqual(edits, [{ chat_id: OWNER_TG, message_thread_id: 500, name: 'Madrid trip' }, { chat_id: OWNER_TG, message_thread_id: 500, name: 'Holidays' }]);
  bridge.emitChat(store.chatById(chat.id));
  await done();
  assert.equal(tg.calls.filter((c) => c.method === 'editForumTopic').length, 2, 'unchanged name: no call');
});

test('an existing chat is forked into its topic session on its next message, without duplicates', async () => {
  const { oc, bridge, tg, store, mirror, done } = setup();
  mirror.setOn(1, false);
  oc.connect();
  await settle();
  const chat = await bridge.createChat('Old chat');
  await bridge.sendText(chat.id, { clientId: 'c1', text: 'old question' });
  const oldKey = keyOf(bridge, chat.id);
  oc.push('session.message', { sessionKey: oldKey, message: row('user', 'old question', { id: 'u1', idempotencyKey: 'c1:user', ts: 1_000_000 }) });
  final(oc, oldKey, 'c1', 'old answer');
  oc.push('session.message', { sessionKey: oldKey, message: row('assistant', 'old answer', { id: 'a1', runId: 'c1', ts: 1_001_000 }) });
  oc.histories.set(oldKey, [row('user', 'old question', { id: 'u1', idempotencyKey: 'c1:user', ts: 1_000_000 }), row('assistant', 'old answer', { id: 'a1', runId: 'c1', ts: 1_001_000 })]);
  await done();
  assert.equal(tg.calls.length, 0);

  mirror.setOn(1, true);
  await bridge.sendText(chat.id, { clientId: 'c2', text: 'new question' });
  const fork = oc.calls.filter((c) => c.method === 'sessions.create').pop().params;
  assert.deepEqual(fork, { agentId: 'main', key: 'agent:main:main:thread:1:500', parentSessionKey: oldKey, fork: true });
  const key = keyOf(bridge, chat.id);
  assert.equal(key, 'agent:main:main:thread:1:500');
  assert.equal(oc.calls.filter((c) => c.method === 'chat.send').pop().params.sessionKey, key, 'sent into the forked session');
  await done();
  const sent = tg.sent(500);
  assert.match(sent[0].params.text, /Mirroring started.*«Old chat».*continue here/s, 'one line instead of a backfill');
  assert.equal(sent[1].params.text, '📱 new question');
  assert.equal(sent.length, 2, 'history is not backfilled');
  // The forked transcript (copied rows under new ids) does not duplicate what the app shows.
  oc.histories.get(key).push(row('user', 'new question', { id: 'u2', idempotencyKey: 'c2:user' }));
  await bridge.syncChat(store.chatById(chat.id));
  assert.deepEqual((await bridge.history(chat.id, 0, 50)).messages.map((m) => m.text), ['old question', 'old answer', 'new question']);
  final(oc, key, 'c2', 'new answer');
  await done();
  assert.equal(tg.sent(500).pop().params.text, 'new answer');
});

/** Meetings service stand-in for meeting chats: records calls; topics bound with thread_id. */
function meetingServer (calls) {
  return async (method, path, body) => {
    calls.push([method, path, body]);
    if (path === '/v1/discussions') return { start_payload: `d_${calls.length}`, recordings: body.recording_ids.map((id) => ({ id, title: `T ${id.slice(-1)}` })) };
    if (path.startsWith('/v1/discussions/threads/')) return { recordings: [] };
    if (/\/detail$/.test(path)) return { transcript: { utterances: [] } };
    return { thread_id: body?.thread_id, created: false };
  };
}
const bound = (calls) => calls.filter((c) => /\/thread$/.test(c[1])).map((c) => c[2].thread_id);

test('a meeting chat is its topic\'s session: the topic is bound to the recordings, a Telegram turn continues the chat', async () => {
  const { oc, bridge, tg, store, done } = setup();
  oc.connect();
  await settle();
  const calls = [];
  const chat = await bridge.discussMeetings(['rec-00000001', 'rec-00000002'], 1, meetingServer(calls), { lang: 'en' });
  const key = keyOf(bridge, chat.id);
  assert.equal(key, 'agent:main:main:thread:1:500', 'the topic\'s own Telegram session, as for any app chat');
  assert.equal(oc.calls.filter((c) => c.method === 'sessions.create').at(-1).params.key, key);
  assert.ok(bound(calls).includes(500), 'the meetings service knows topic 500 is about the recordings (the hook looks it up by topic)');
  assert.deepEqual(tg.calls.find((c) => c.method === 'createForumTopic').params, { chat_id: OWNER_TG, name: 'T 1 + T 2' });
  await done();
  const opening = tg.sent(500).map((c) => c.params.text);
  assert.equal(opening.length, 1, 'the context line opens the topic');
  assert.match(opening[0], /Context: 2 meetings/);
  assert.ok(!/suslik:\/\//.test(opening[0]) && !/\]\(/.test(opening[0]), 'app links become their labels');

  await bridge.sendText(chat.id, { clientId: 'm1', text: 'what did we decide?' });
  const sent = oc.calls.filter((c) => c.method === 'chat.send').at(-1).params;
  assert.equal(sent.sessionKey, key);
  assert.match(sent.message, /^\[Suslik meeting context/, 'the meetings\' context goes with the first message, into the shared session');
  assert.equal(store.chatById(chat.id).meeting_context, '');

  // The owner replies in the topic (to a mirrored post): OpenClaw runs the SAME session, which holds the context.
  oc.push('sessions.changed', { sessionKey: key, session: { channel: 'telegram', kind: 'direct', classification: 'thread', lastChannel: 'telegram' } });
  oc.push('session.message', { sessionKey: key, message: row('user', 'and the budget?', { id: 'tg-u', runId: 'tg-run' }) });
  final(oc, key, 'tg-run', 'Budget stays');
  oc.push('session.message', { sessionKey: key, message: row('assistant', 'Budget stays', { id: 'tg-a', runId: 'tg-run' }) });
  await done();
  const texts = (await bridge.history(chat.id, 0, 50)).messages.map((m) => m.text);
  assert.deepEqual(texts.slice(-3), ['what did we decide?', 'and the budget?', 'Budget stays'], 'continued in the same app chat');
  assert.equal(bridge.listChats(1).length, 1, 'no separate "Untitled" Telegram chat');
});

test('meeting chats without the mirror keep a Suslik meeting key bound the same way', async () => {
  const { oc, bridge, mirror } = setup();
  mirror.setOn(1, false);
  oc.connect();
  await settle();
  const calls = [];
  const chat = await bridge.discussMeetings(['rec-00000001'], 1, meetingServer(calls));
  assert.equal(keyOf(bridge, chat.id), `agent:main:suslik:meeting:${2_000_000_000 + chat.id}`);
  assert.deepEqual(bound(calls), [2_000_000_000 + chat.id]);
});

/** A meeting chat as made before this change: its own meeting session, its topic copied one way. */
async function oldMeetingChat ({ oc, bridge, store, tg, done }) {
  const chat = await bridge.createChat('2 meetings');
  const meetingKey = `agent:main:suslik:meeting:${2_000_000_000 + chat.id}`;
  store.updateChat(chat.id, { session_key: meetingKey, synced: 1, meeting_ids: JSON.stringify(['rec-00000001', 'rec-00000002']) });
  bridge.mirror.cfg.fork = false; // the old gateway never forked meeting chats
  await bridge.sendText(chat.id, { clientId: 'm1', text: 'what did we decide?' });
  final(oc, meetingKey, 'm1', 'Ship on Friday');
  oc.histories.set(meetingKey, [row('user', 'ctx + what did we decide?', { id: 'u1', idempotencyKey: 'm1:user', ts: 1_000_000 }), row('assistant', 'Ship on Friday', { id: 'a1', runId: 'm1', ts: 1_001_000 })]);
  oc.push('session.message', { sessionKey: meetingKey, message: row('assistant', 'Ship on Friday', { id: 'a1', runId: 'm1', ts: 1_001_000 }) });
  await done();
  bridge.mirror.cfg.fork = true;
  assert.equal(store.chatById(chat.id).session_key, meetingKey);
  assert.equal(bridge.mirror.topic(chat.id).shared, 0);
  assert.match(tg.sent(500)[0].params.text, /separate conversation/);
  return { chat, meetingKey };
}

test('an old one-way meeting chat is bound and forked into its topic on its next message', async () => {
  const s = setup();
  const { oc, bridge, store, tg, done } = s;
  const calls = [];
  bridge.meetingsApi = meetingServer(calls);
  oc.connect();
  await settle();
  const { chat, meetingKey } = await oldMeetingChat(s);
  await bridge.sendText(chat.id, { clientId: 'm2', text: 'and the budget?' });
  assert.deepEqual(bound(calls), [500], 'topic bound to the recordings before the fork');
  const fork = oc.calls.filter((c) => c.method === 'sessions.create').pop().params;
  assert.deepEqual(fork, { agentId: 'main', key: 'agent:main:main:thread:1:500', parentSessionKey: meetingKey, fork: true });
  assert.equal(keyOf(bridge, chat.id), 'agent:main:main:thread:1:500');
  assert.equal(oc.calls.filter((c) => c.method === 'chat.send').at(-1).params.sessionKey, 'agent:main:main:thread:1:500');
  assert.equal(store.chatById(chat.id).mirror_since > 0, true);
  await done();
  assert.ok(tg.sent(500).some((c) => /now continues the Suslik chat «2 meetings»/.test(c.params.text)));
  assert.equal(tg.sent(500).at(-1).params.text, '📱 and the budget?');
});

test('a one-way meeting chat the owner wrote in from Telegram: no separate chat; it is forked and merged when the gateway connects', async () => {
  const s = setup({ env: { SUSLIK_TELEGRAM_ADOPT_MS: '0' } });
  const { oc, bridge, store, tg, done } = s;
  const calls = [];
  bridge.meetingsApi = meetingServer(calls);
  oc.connect();
  await settle();
  const { chat, meetingKey } = await oldMeetingChat(s);
  const topicKey = 'agent:main:main:thread:1:500';
  // As the old gateway did: the topic's own session showed up as a chat of its own ("Untitled", origin telegram).
  const dup = store.createChat({ sessionKey: topicKey, title: 'Untitled', origin: 'telegram' });
  store.addMessage(dup.id, { role: 'user', text: 'https://habr.com/x', date: 1_002 });
  store.addMessage(dup.id, { role: 'assistant', text: 'About that article', date: 1_003 });
  oc.histories.set(topicKey, [row('user', 'https://habr.com/x', { id: 't1' }), row('assistant', 'About that article', { id: 't2' })]);
  const deleted = [];
  bridge.on('chat.deleted', (e) => deleted.push(e.chatId));

  oc.disconnect();
  oc.connect(); // the deployed gateway connecting: one-way topics become the chats' sessions
  await done();
  assert.equal(keyOf(bridge, chat.id), topicKey, 'the app chat now IS the topic\'s session');
  assert.deepEqual(oc.calls.filter((c) => c.method === 'sessions.create' && c.params.fork).map((c) => c.params.parentSessionKey), [meetingKey]);
  assert.deepEqual(bound(calls), [500]);
  assert.equal(store.chatById(dup.id), undefined, 'the separate Telegram chat is hidden (deleted)');
  assert.deepEqual(deleted, [dup.id]);
  const texts = (await bridge.history(chat.id, 0, 50)).messages.map((m) => m.text);
  assert.deepEqual(texts.slice(-2), ['https://habr.com/x', 'About that article'], 'its messages moved into the app chat');
  assert.deepEqual(bridge.listChats(1).map((c) => c.id), [chat.id]);
  assert.ok(!tg.sent(500).some((c) => /now continues/.test(c.params.text)), 'a background pass posts nothing in Telegram');
  // Again (reconnect): nothing more happens.
  oc.disconnect();
  oc.connect();
  await done();
  assert.equal(oc.calls.filter((c) => c.method === 'sessions.create' && c.params.fork).length, 1);
  // From now on a Telegram turn lands in the app chat.
  oc.push('session.message', { sessionKey: topicKey, message: row('user', 'next from telegram', { id: 't3', runId: 'tg2' }) });
  await done();
  assert.equal((await bridge.history(chat.id, 0, 50)).messages.at(-1).text, 'next from telegram');
  assert.ok(tg.calls.length > 0);
});

test('a Telegram session of a one-way topic is not shown as its own chat; its app chat is forked into it once quiet', async () => {
  const s = setup({ env: { SUSLIK_TELEGRAM_ADOPT_MS: '20' } });
  const { oc, bridge, store, done } = s;
  bridge.meetingsApi = meetingServer([]);
  oc.connect();
  await settle();
  const { chat, meetingKey } = await oldMeetingChat(s);
  const before = oc.calls.length;
  // The owner writes in the topic: OpenClaw makes the topic's own session.
  oc.push('sessions.changed', { sessionKey: 'agent:main:main:thread:1:500', session: { channel: 'telegram', kind: 'direct', classification: 'thread', lastChannel: 'telegram', updatedAt: Date.now() } });
  assert.deepEqual(bridge.listChats(1).map((c) => c.id), [chat.id], 'no "Untitled" chat for it');
  assert.equal(oc.calls.slice(before).filter((c) => c.method === 'sessions.create').length, 0, 'not forked under a running turn');
  // Forked once quiet (20 ms here): waited for, not slept on.
  await until(async () => { await done(); return keyOf(bridge, chat.id) === 'agent:main:main:thread:1:500'; }, { what: 'the chat forked into the topic' });
  assert.equal(oc.calls.filter((c) => c.method === 'sessions.create' && c.params.fork).at(-1).params.parentSessionKey, meetingKey);
  assert.equal(store.chats().filter((c) => !c.deleted).length, 1);
  // Other Telegram threads still show as their own (read-only) chats.
  oc.push('sessions.changed', { sessionKey: 'agent:main:main:thread:1:777', session: { channel: 'telegram', kind: 'direct', classification: 'thread', lastChannel: 'telegram' } });
  assert.equal(store.chatByKey('agent:main:main:thread:1:777')?.origin, 'telegram');
});

test('Telegram down: the chat still works with an ordinary session', async () => {
  const { oc, bridge, tg, done } = setup();
  oc.connect();
  await settle();
  tg.fail.createForumTopic = 'Bad Request: chat not found';
  const chat = await bridge.createChat('');
  const sent = await bridge.sendText(chat.id, { clientId: 'c1', text: 'hello' });
  assert.equal(sent.text, 'hello');
  assert.match(keyOf(bridge, chat.id), /dashboard/);
  assert.equal(oc.calls.filter((c) => c.method === 'chat.send').length, 1);
  await done();
  assert.equal(tg.sent().length, 0);
});

test('the topic session refused: one-way topic, ordinary session', async () => {
  const { oc, bridge, tg, mirror, done } = setup();
  oc.connect();
  await settle();
  oc.failCreateKey = 'invalid key';
  const chat = await bridge.createChat('');
  await bridge.sendText(chat.id, { clientId: 'c1', text: 'hello' });
  assert.match(keyOf(bridge, chat.id), /dashboard/);
  assert.equal(mirror.topic(chat.id).shared, 0);
  final(oc, keyOf(bridge, chat.id), 'c1', 'hi');
  await done();
  assert.deepEqual(tg.sent(500).map((c) => c.params.text), ['📱 hello', 'hi']);
});

test('a new chat whose first send waited for the bot keeps its one topic session and is copied only once delivered', async () => {
  const { oc, bridge, tg, mirror, done } = setup();
  oc.connect();
  await settle();
  oc.failCreateKey = 'restarting';
  oc.failCreateCode = 'UNAVAILABLE'; // OpenClaw going down right as the topic's session is made
  const chat = await bridge.createChat('');
  const sent = await bridge.sendText(chat.id, { clientId: 'c1', text: 'hello' });
  assert.equal(sent.delivery, 'waiting');
  await done();
  assert.equal(tg.calls.filter((c) => c.method === 'createForumTopic').length, 1);
  assert.equal(mirror.topic(chat.id).shared, 1, 'still the chat\'s own session');
  assert.equal(tg.sent().length, 0, 'nothing copied before the bot has it');
  oc.failCreateKey = null;
  await bridge.pumpOutbox(chat.id, { now: true });
  assert.equal(keyOf(bridge, chat.id), 'agent:main:main:thread:1:500');
  assert.equal(tg.calls.filter((c) => c.method === 'createForumTopic').length, 1);
  await done();
  assert.deepEqual(tg.sent(500).map((c) => c.params.text), ['📱 hello']);
  bridge.stopOutbox();
});

test('long replies go out in parts; markup Telegram refuses goes out as plain text', async () => {
  const { oc, bridge, tg, done } = setup();
  oc.connect();
  await settle();
  const chat = await bridge.createChat('');
  await bridge.sendText(chat.id, { clientId: 'c1', text: 'essay please' });
  const long = Array.from({ length: 10 }, (_, i) => `Part ${i} ` + 'text '.repeat(200)).join('\n\n');
  final(oc, keyOf(bridge, chat.id), 'c1', long);
  await done();
  const parts = tg.sent(500).slice(1);
  assert.ok(parts.length >= 3);
  assert.ok(parts.every((p) => p.params.text.length <= 4096));

  const orig = tg.call.bind(tg);
  tg.call = async (method, params, file) => {
    if (method === 'sendMessage' && params.parse_mode) { tg.calls.push({ method, params }); throw Object.assign(new Error('x'), { status: 400, description: "Bad Request: can't parse entities" }); }
    return orig(method, params, file);
  };
  await bridge.sendText(chat.id, { clientId: 'c2', text: 'a & b' });
  await done();
  const last = tg.calls.filter((c) => c.method === 'sendMessage').pop();
  assert.equal(last.params.text, '📱 a & b');
  assert.equal(last.params.parse_mode, undefined);
});

test('files and voice notes go to Telegram as files', async () => {
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), 'tgm-'));
  const rows = {
    f1: { id: 'f1', name: 'voice.ogg', mime: 'audio/ogg', size: 3, origin: 'upload', rel_path: 'voice.ogg' },
    f2: { id: 'f2', name: 'plan.pdf', mime: 'application/pdf', size: 3, origin: 'upload', rel_path: 'plan.pdf' },
    f3: { id: 'f3', name: 'huge.mov', mime: 'video/quicktime', size: 60 * 2 ** 20, origin: 'upload', rel_path: 'huge.mov' },
  };
  for (const r of Object.values(rows)) fs.writeFileSync(path.join(dir, r.rel_path), 'abc');
  const files = {
    row: (id) => rows[id],
    absPath: (r) => path.join(dir, r.rel_path),
    completed: (ids) => ids.map((id) => rows[id]),
    readBase64: () => 'YWJj',
    agentPath: (r) => '/agent/' + r.rel_path,
  };
  const { oc, bridge, tg, done } = setup({ files });
  oc.connect();
  await settle();
  const chat = await bridge.createChat('');
  await bridge.sendText(chat.id, { clientId: 'c1', text: 'listen to *this*', attachments: ['f1', 'f2', 'f3'] });
  await done();
  const sent = tg.sent(500);
  assert.deepEqual(sent.map((c) => c.method), ['sendVoice', 'sendDocument', 'sendMessage']);
  assert.equal(sent[0].params.caption, '📱 listen to <i>this</i>', 'short text rides as the caption');
  assert.equal(sent[0].file.path, path.join(dir, 'voice.ogg'));
  assert.equal(sent[1].params.caption, undefined);
  assert.match(sent[2].params.text, /huge\.mov \(too large for Telegram/);
  fs.rmSync(dir, { recursive: true, force: true });
});

test('comments on selected text: the topic gets the numbered list, only the bot gets the prompt', async () => {
  const { oc, bridge, tg, done } = setup();
  oc.connect();
  await settle();
  const chat = await bridge.createChat('Madrid');
  await bridge.sendText(chat.id, { clientId: 'c', text: '1. *«bus 27»* → crowded?\n2. *«Retiro»* → by bike?\n\nBe brief', prompt: '[Suslik text comments] exact fragments' });
  await done();
  const copies = tg.sent().filter((c) => String(c.params.text || '').startsWith('📱 1.'));
  assert.equal(copies.length, 1);
  const text = copies[0].params.text;
  assert.ok(text.includes('1. <i>«bus 27»</i> → crowded?') && text.includes('2. <i>«Retiro»</i> → by bike?') && text.includes('Be brief'), text);
  assert.ok(!tg.sent().some((c) => String(c.params.text || '').includes('[Suslik text comments]')));
  assert.equal(oc.calls.find((c) => c.method === 'chat.send').params.message, '[Suslik text comments] exact fragments');
});
