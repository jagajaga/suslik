// SPDX-License-Identifier: AGPL-3.0-only

// Replies: an owner message that answers an earlier message of the chat (Telegram-style reply, optionally quoting a
// part of it). Stored with the message and returned to the app; the bot gets OpenClaw's own reply metadata
// (chat.send `replyToId` = the target's transcript row) or, when OpenClaw cannot resolve it or a part was quoted, a
// one-line quote before the text; the Telegram copy is a Telegram reply to the copy of the target.
import { test } from 'node:test';
import assert from 'node:assert/strict';
import { openDb, Store } from '../src/db.js';
import { Bridge, BridgeError, displayText, parseReplyTo, replyPreface, replyTime } from '../src/bridge.js';
import { loadConfig } from './test-config.js';
import { TelegramMirror } from '../src/telegram-mirror.js';
import { FakeOpenClaw, row } from './fake-openclaw.js';

const tick = () => new Promise((r) => setTimeout(r, 0));
const settle = async () => { for (let i = 0; i < 20; i++) await tick(); };

function setup ({ env = {} } = {}) {
  const store = new Store(openDb(':memory:'));
  const oc = new FakeOpenClaw();
  const bridge = new Bridge({ store, oc, config: loadConfig({ SUSLIK_PACE_MS: '0', ...env }) });
  return { store, oc, bridge };
}

const sends = (oc) => oc.calls.filter((c) => c.method === 'chat.send');
const keyOf = (bridge, id) => bridge.store.chatById(id).session_key;
const final = (oc, key, runId, text) => oc.push('chat', { runId, sessionKey: key, state: 'final', message: { role: 'assistant', content: [{ type: 'text', text }] } });

/** A chat with one owner message and the bot's reply to it (mapped to transcript row `oc-bot`). */
async function chatWithReply (bridge, oc, botText = 'Take bus 27 before 8, then walk down to Retiro.') {
  const chat = await bridge.createChat('Madrid');
  await bridge.sendText(chat.id, { clientId: 'q1', text: 'How do I get to Retiro?' });
  const key = keyOf(bridge, chat.id);
  final(oc, key, 'q1', botText);
  await settle();
  oc.histories.set(key, [row('user', 'How do I get to Retiro?', { id: 'oc-user', idempotencyKey: 'q1:user' }), row('assistant', botText, { id: 'oc-bot', runId: 'q1' })]);
  await bridge.syncChat(bridge.store.chatById(chat.id));
  const msgs = (await bridge.history(chat.id, 0, 50)).messages;
  oc.calls.length = 0;
  return { chat, key, mine: msgs.find((m) => m.role === 'user'), bot: msgs.find((m) => m.role === 'assistant') };
}

test('replyTo is parsed from an object or a bare id; malformed ids are a 400, quotes are trimmed and capped', () => {
  assert.equal(parseReplyTo(null), null);
  assert.equal(parseReplyTo(undefined), null);
  assert.deepEqual(parseReplyTo(7), { messageId: 7, quote: '' });
  assert.deepEqual(parseReplyTo({ messageId: '7', quote: '  bus 27 ' }), { messageId: 7, quote: 'bus 27' });
  assert.equal(parseReplyTo({ messageId: 3, quote: 'x'.repeat(5000) }).quote.length, 1024);
  for (const bad of [-1, 1.5, 'abc', { quote: 'q' }, { messageId: 0 }]) {
    assert.throws(() => parseReplyTo(bad), (e) => e instanceof BridgeError && e.status === 400, JSON.stringify(bad));
  }
});

test('a reply to a bot message: stored, returned (also in history), and the bot gets OpenClaw\'s replyToId', async () => {
  const { oc, bridge } = setup();
  oc.connect();
  await settle();
  const { chat, bot } = await chatWithReply(bridge, oc);
  const sent = await bridge.sendText(chat.id, { clientId: 'r1', text: 'what did you mean here?', replyTo: { messageId: bot.id } });
  assert.deepEqual(sent.replyTo, { messageId: bot.id });
  assert.equal(sent.text, 'what did you mean here?', 'the app shows only what he wrote');
  const [send] = sends(oc);
  assert.equal(send.params.replyToId, 'oc-bot', 'OpenClaw resolves the target from the session itself');
  assert.equal(send.params.message, 'what did you mean here?', 'no quote line when OpenClaw has the target');
  const again = (await bridge.history(chat.id, 0, 50)).messages.find((m) => m.clientId === 'r1');
  assert.deepEqual(again.replyTo, { messageId: bot.id }, 'after a reload the app still knows what it answers');
  const plain = (await bridge.history(chat.id, 0, 50)).messages.find((m) => m.clientId === 'q1');
  assert.equal(plain.replyTo, undefined, 'messages that are no reply carry no replyTo');
});

test('a reply quoting a part: the quote is stored and the bot reads it in a quote line, with the linkage', async () => {
  const { oc, bridge } = setup();
  oc.connect();
  await settle();
  const { chat, bot } = await chatWithReply(bridge, oc);
  const sent = await bridge.sendText(chat.id, { clientId: 'r2', text: 'why before 8?', replyTo: { messageId: bot.id, quote: 'before 8' } });
  assert.deepEqual(sent.replyTo, { messageId: bot.id, quote: 'before 8' });
  const [send] = sends(oc);
  assert.equal(send.params.replyToId, 'oc-bot');
  assert.match(send.params.message, /^> \[replying to your message of \d\d:\d\d UTC, quoting this part\]: "before 8"\n\nwhy before 8\?$/);
});

test('a reply to a message OpenClaw has no row for yet, to his own message, to a card and to a file: a quote line', async () => {
  const { oc, bridge, store } = setup();
  oc.connect();
  await settle();
  const chat = await bridge.createChat('Mail');
  await bridge.sendText(chat.id, { clientId: 'a', text: 'Clean my inbox' });
  const key = keyOf(bridge, chat.id);
  final(oc, key, 'a', 'Found 6 newsletters.\n\nArchive them?');
  await settle();
  const msgs = (await bridge.history(chat.id, 0, 50)).messages;
  const mine = msgs.find((m) => m.role === 'user');
  const bot = msgs.find((m) => m.role === 'assistant');
  store.updateMessage(chat.id, bot.id, { card: JSON.stringify({ id: 'c1', kind: 'checklist', title: 'Archive these emails?', state: 'open' }) });
  oc.calls.length = 0;

  await bridge.sendText(chat.id, { clientId: 'b', text: 'only the first two', replyTo: bot.id });
  let send = sends(oc).at(-1);
  assert.equal(send.params.replyToId, undefined, 'no transcript row known: nothing OpenClaw could resolve');
  assert.match(send.params.message, /^> \[replying to your message of \d\d:\d\d UTC\]: Found 6 newsletters\. Archive them\? \[card: Archive these emails\?\]\n\nonly the first two$/);

  await bridge.sendText(chat.id, { clientId: 'c', text: 'and this too', replyTo: { messageId: mine.id } });
  send = sends(oc).at(-1);
  assert.match(send.params.message, /^> \[replying to my own message of \d\d:\d\d UTC\]: Clean my inbox\n\nand this too$/);

  // The quote line is never shown, even where a transcript row comes back with it.
  assert.equal(displayText(send.params.message), 'and this too');
  oc.histories.set(key, [row('user', send.params.message, { id: 'oc-c', idempotencyKey: 'c:user' })]);
  await bridge.syncChat(bridge.store.chatById(chat.id));
  oc.histories.set(key, [row('user', send.params.message, { id: 'oc-c', idempotencyKey: 'c:user' })]);
  await bridge.syncChat(bridge.store.chatById(chat.id));
  assert.equal(bridge.store.messageByClient(chat.id, 'c').text, 'and this too', 'a resync keeps what he wrote');
  // Whatever else the bot got (a card answer's structured prompt): the bubble keeps his text after every resync.
  await bridge.sendText(chat.id, { clientId: 'd', text: '✓ Archive 2 of 6', prompt: '[Suslik card answer] ✓ Archive 2 of 6\n{"card":"c1"}' });
  for (let i = 0; i < 2; i++) {
    oc.histories.set(key, [row('user', '[Suslik card answer] ✓ Archive 2 of 6\n{"card":"c1"}', { id: 'oc-d', idempotencyKey: 'd:user' })]);
    await bridge.syncChat(bridge.store.chatById(chat.id));
  }
  assert.equal(bridge.store.messageByClient(chat.id, 'd').text, '✓ Archive 2 of 6');

  const file = replyPreface({ role: 'assistant', text: '', date: 0, attachments: JSON.stringify([{ fileId: 'f', name: 'report.pdf' }]) }, '', 'UTC', 0);
  assert.equal(file, '> [replying to your message of 00:00 UTC]: [file: report.pdf]');
});

test('the quote line keeps ~500 characters of a long message on one line', () => {
  const long = 'Line one.\n\n' + 'word '.repeat(300);
  const p = replyPreface({ role: 'assistant', text: long, date: 1_700_000_000 }, '', 'UTC', 1_700_000_000_000);
  const body = p.replace(/^> \[[^\]]*\]: /, '');
  assert.ok(!p.includes('\n'), 'one line');
  assert.equal(body.length, 500);
  assert.ok(body.startsWith('Line one. word word'));
  assert.ok(body.endsWith('…'));
});

test('times: the configured zone, the day when not today', () => {
  const at = Date.UTC(2026, 10, 3, 12, 6) / 1000;
  assert.equal(replyTime(at, 'UTC', Date.UTC(2026, 10, 3, 20, 0)), '12:06 UTC');
  assert.equal(replyTime(at, 'UTC', Date.UTC(2026, 10, 5, 9, 0)), '3 Nov 12:06 UTC');
  assert.equal(replyTime(at, 'Europe/Lisbon', Date.UTC(2026, 10, 3, 20, 0)), '12:06');
  assert.equal(replyTime(at, 'Asia/Tbilisi', Date.UTC(2026, 10, 3, 18, 0)), '16:06');
  assert.equal(replyTime(at, 'Asia/Tbilisi', Date.UTC(2026, 10, 3, 20, 30)), '3 Nov 16:06', 'already the next day there');
});

test('a reply to a message that is not in this chat is refused; a resend with the same clientId is not', async () => {
  const { oc, bridge } = setup();
  oc.connect();
  await settle();
  const { chat, bot } = await chatWithReply(bridge, oc);
  await assert.rejects(bridge.sendText(chat.id, { clientId: 'x', text: 'hm', replyTo: { messageId: 999 } }), (e) => e.status === 400);
  const other = await bridge.createChat('Other');
  await assert.rejects(bridge.sendText(other.id, { clientId: 'y', text: 'hm', replyTo: { messageId: bot.id } }), (e) => e.status === 400);
  const first = await bridge.sendText(chat.id, { clientId: 'z', text: 'ok', replyTo: { messageId: bot.id } });
  const second = await bridge.sendText(chat.id, { clientId: 'z', text: 'ok', replyTo: { messageId: bot.id } });
  assert.equal(first.id, second.id);
  assert.equal(sends(oc).length, 1, 'the bot hears it once');
});

test('a reply waiting for the bot keeps its target and goes with it once OpenClaw is back', async () => {
  const { oc, bridge } = setup();
  oc.connect();
  await settle();
  const { chat, bot } = await chatWithReply(bridge, oc);
  oc.disconnect();
  const sent = await bridge.sendText(chat.id, { clientId: 'w', text: 'and later?', replyTo: { messageId: bot.id } });
  assert.equal(sent.delivery, 'waiting');
  assert.deepEqual(sent.replyTo, { messageId: bot.id });
  oc.connect();
  await settle();
  const [send] = sends(oc);
  assert.equal(send.params.idempotencyKey, 'w');
  assert.equal(send.params.replyToId, 'oc-bot');
});

test('Telegram copy: the 📱 message is a Telegram reply to the copy of its target, only when that copy is known', async () => {
  const store = new Store(openDb(':memory:'));
  const oc = new FakeOpenClaw();
  const config = loadConfig({ SUSLIK_PACE_MS: '0', SUSLIK_TELEGRAM_TOKEN: 'x', SUSLIK_TELEGRAM_CHAT_ID: '1', SUSLIK_TELEGRAM_SETTLE_MS: '0', SUSLIK_TELEGRAM_RENAME_MS: '0' });
  const bridge = new Bridge({ store, oc, config });
  const calls = [];
  let next = 9000;
  const api = { call: async (method, params) => { calls.push({ method, params }); return method === 'createForumTopic' ? { message_thread_id: 500 } : { message_id: next++ }; } };
  const mirror = new TelegramMirror({ store, api, oc, config });
  bridge.mirror = mirror;
  const done = async () => { for (let i = 0; i < 5; i++) { await settle(); await new Promise((r) => setTimeout(r, 5)); await mirror.idle(); } };
  oc.connect();
  await settle();
  const chat = await bridge.createChat('');
  await bridge.sendText(chat.id, { clientId: 'c1', text: 'Plan my trip' });
  const key = keyOf(bridge, chat.id);
  final(oc, key, 'c1', 'Day 1: Retiro');
  await done();
  const sent = () => calls.filter((c) => c.method === 'sendMessage');
  assert.equal(sent().length, 2);
  const botCopy = 9001;
  const msgs = (await bridge.history(chat.id, 0, 50)).messages;
  const bot = msgs.find((m) => m.role === 'assistant');
  const mine = msgs.find((m) => m.role === 'user');

  await bridge.sendText(chat.id, { clientId: 'c2', text: 'why Retiro first?', replyTo: { messageId: bot.id } });
  await done();
  const reply = sent().at(-1);
  assert.equal(reply.params.text, '📱 why Retiro first?');
  assert.deepEqual(reply.params.reply_parameters, { message_id: botCopy, allow_sending_without_reply: true });

  await bridge.sendText(chat.id, { clientId: 'c3', text: 'and my own one', replyTo: { messageId: mine.id } });
  await done();
  assert.deepEqual(sent().at(-1).params.reply_parameters, { message_id: 9000, allow_sending_without_reply: true });

  // A target that never went to Telegram: an ordinary message, no reply.
  store.db.prepare('DELETE FROM tg_posts WHERE chat_id = ? AND message_id = ?').run(chat.id, bot.id);
  await bridge.sendText(chat.id, { clientId: 'c4', text: 'once more', replyTo: { messageId: bot.id } });
  await done();
  assert.equal(sent().at(-1).params.text, '📱 once more');
  assert.equal(sent().at(-1).params.reply_parameters, undefined);
  assert.equal(sent().filter((c) => c.params.reply_parameters).length, 2, 'bot replies are not Telegram replies');
});
