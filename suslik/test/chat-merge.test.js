// SPDX-License-Identifier: AGPL-3.0-only
import { test } from 'node:test';
import assert from 'node:assert/strict';
import { openDb, Store } from '../src/db.js';
import { Bridge } from '../src/bridge.js';
import { loadConfig } from './test-config.js';
import { FakeOpenClaw } from './fake-openclaw.js';
import { buildChatsContext, mergedTitle, turnLine, BOT_MAX } from '../src/chat-merge.js';

const m = (role, text, date = 1794000000, attachments = '[]') => ({ role, text, date, attachments });
const tick = () => new Promise((r) => setTimeout(r, 0));
const settle = async () => { for (let i = 0; i < 20; i++) await tick(); };

test('a turn is a line: who, text, files named; a long answer is clipped', () => {
  assert.equal(turnLine(m('user', 'hi')), 'Owner: hi');
  assert.equal(turnLine(m('assistant', '', 1, JSON.stringify([{ name: 'r.pdf' }]))), 'Bot: [files: r.pdf]');
  const long = turnLine(m('assistant', 'x'.repeat(BOT_MAX + 500)));
  assert.ok(long.length < BOT_MAX + 20 && long.endsWith('[…]'));
  assert.equal(turnLine(m('assistant', '  ')), null);
});

test('the title names the first two chats and counts the rest', () => {
  assert.equal(mergedTitle(['A', 'B']), 'A + B');
  assert.equal(mergedTitle(['A', 'B', 'C', 'D']), 'A + B + 2 more');
  assert.equal(mergedTitle(['A', 'B', 'C'], 'ru'), 'A + B + ещё 1');
});

test('everything fits: every chat whole, the visible line links each chat, nothing said about cuts', () => {
  const r = buildChatsContext([
    { id: 7, title: 'Axolt', origin: 'app', messages: [m('user', 'order?'), m('assistant', 'done')] },
    { id: 9, title: 'Haskell', origin: 'telegram', messages: [m('user', 'board?')] },
  ]);
  assert.match(r.prompt, /## Chat "Axolt" — 2 messages/);
  assert.match(r.prompt, /## Chat "Haskell" \(a Telegram chat\) — 1 messages/);
  assert.match(r.prompt, /Owner: order\?\nBot: done/);
  assert.match(r.message, /1\. \[Axolt\]\(suslik:\/\/chat\/7\)\n2\. \[Haskell\]\(suslik:\/\/chat\/9\)/);
  assert.equal(r.trimmed, false);
  assert.doesNotMatch(r.message, /shortened/);
});

test('over budget: the long chat keeps its newest turns, the short one stays whole, the cut is said', () => {
  const longChat = Array.from({ length: 400 }, (_, i) => m(i % 2 ? 'assistant' : 'user', `turn ${i} ${'y'.repeat(200)}`));
  const r = buildChatsContext([
    { id: 1, title: 'Long', origin: 'app', messages: longChat },
    { id: 2, title: 'Short', origin: 'app', messages: [m('user', 'just this')] },
  ], { budget: 20_000 });
  assert.ok(r.prompt.length <= 20_000, `prompt ${r.prompt.length}`);
  assert.match(r.prompt, /Owner: just this/);
  assert.match(r.prompt, /turn 399 /);
  assert.doesNotMatch(r.prompt, /turn 0 /);
  assert.match(r.prompt, /earlier messages left out to fit/);
  assert.equal(r.trimmed, true);
  assert.match(r.message, /shortened/);
});

function setup () {
  const store = new Store(openDb(':memory:'));
  const oc = new FakeOpenClaw();
  const bridge = new Bridge({ store, oc, config: loadConfig({ SUSLIK_PACE_MS: '0' }) });
  return { store, oc, bridge };
}

async function chatWith (bridge, store, title, lines) {
  const c = await bridge.createChat('', 1);
  store.updateChat(c.id, { title });
  for (const [role, text] of lines) store.addMessage(c.id, { role, text });
  return c.id;
}

test('merge: a new chat titled from the sources, its first line links them, the context goes with his first message', async () => {
  const { store, oc, bridge } = setup();
  oc.connect();
  await settle();
  const a = await chatWith(bridge, store, 'Axolt order', [['user', 'order the box'], ['assistant', 'Ordered #8RWZ']]);
  const b = await chatWith(bridge, store, 'Project A', [['user', 'market size?'], ['assistant', 'about $2B']]);
  const r = await bridge.mergeChats([a, b], 1, { clientKey: 'k1' });
  assert.equal(r.title, 'Axolt order + Project A');
  assert.deepEqual(r.sourceChatIds, [a, b]);
  const h = await bridge.history(r.id, 0, 50);
  assert.equal(h.messages.length, 1);
  assert.match(h.messages[0].text, new RegExp(`suslik://chat/${a}\\)[\\s\\S]*suslik://chat/${b}\\)`));
  assert.equal((await bridge.mergeChats([a, b], 1, { clientKey: 'k1' })).id, r.id, 'the same tap again: the same chat');
  await bridge.sendText(r.id, { clientId: 'c1', text: 'what links them?' });
  await settle();
  const sent = oc.calls.filter((c) => c.method === 'chat.send').pop();
  assert.match(sent.params.message, /Ordered #8RWZ[\s\S]*about \$2B[\s\S]*what links them\?/);
  assert.equal(store.chatById(r.id).meeting_context, '', 'sent once: then it is in the session');
});

test('merge: fewer than two, more than ten, or someone else\'s chat is refused', async () => {
  const { store, bridge } = setup();
  const a = await chatWith(bridge, store, 'A', [['user', 'x']]);
  const b = await chatWith(bridge, store, 'B', [['user', 'y']]);
  await assert.rejects(bridge.mergeChats([a], 1), /Pick 2 to 10/);
  await assert.rejects(bridge.mergeChats(Array.from({ length: 11 }, (_, i) => i + 1), 1), /Pick 2 to 10/);
  await assert.rejects(bridge.mergeChats([a, b], 2), /not found/);
});
