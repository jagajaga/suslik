// SPDX-License-Identifier: AGPL-3.0-only
import { test } from 'node:test';
import assert from 'node:assert/strict';
import { openDb, Store, messageJson } from '../src/db.js';
import { Bridge } from '../src/bridge.js';
import { loadConfig } from './test-config.js';
import { TelegramMirror } from '../src/telegram-mirror.js';
import { Cards, normalizeCard, validateAnswer, answerSummary, answerPrompt, telegramView, parseCallback, cardLang } from '../src/cards.js';
import { FakeOpenClaw } from './fake-openclaw.js';

const OWNER_TG = '1';
const tick = () => new Promise((r) => setTimeout(r, 0));
const settle = async () => { for (let i = 0; i < 20; i++) await tick(); };

class FakeTelegram {
  constructor () { this.calls = []; this.nextThread = 500; this.nextMsg = 9000; }
  async call (method, params) {
    this.calls.push({ method, params });
    if (method === 'createForumTopic') return { message_thread_id: this.nextThread++, name: params.name };
    if (method === 'editForumTopic' || method === 'editMessageText') return true;
    return { message_id: this.nextMsg++ };
  }
}

function setup ({ mirror: withMirror = true, fallbackMs = 90_000 } = {}) {
  const store = new Store(openDb(':memory:'));
  const oc = new FakeOpenClaw();
  const config = loadConfig({ SUSLIK_PACE_MS: '0', SUSLIK_TELEGRAM_TOKEN: 'x', SUSLIK_TELEGRAM_CHAT_ID: OWNER_TG, SUSLIK_TELEGRAM_SETTLE_MS: '0', SUSLIK_TELEGRAM_RENAME_MS: '0' });
  const bridge = new Bridge({ store, oc, config });
  const tg = new FakeTelegram();
  let mirror = null;
  if (withMirror) {
    mirror = new TelegramMirror({ store, api: tg, oc, config });
    mirror.cfg = { ...mirror.cfg, cardDelayMs: 0 };
    bridge.mirror = mirror;
  }
  const cards = new Cards({ store, bridge, ownerTelegramId: OWNER_TG, fallbackMs });
  const events = [];
  bridge.on('message', (m) => events.push(m));
  const done = async () => {
    for (let i = 0; i < 6; i++) {
      await settle();
      await new Promise((r) => setTimeout(r, 5));
      await mirror?.idle();
    }
  };
  return { store, oc, bridge, tg, mirror, cards, events, done };
}

const TRIAGE = {
  kind: 'checklist', title: 'Archive these emails?', submit: 'Archive',
  items: [
    { id: 'm1', label: 'Medium Daily Digest', detail: 'Stories picked for you', meta: '09:12', checked: true },
    { id: 'm2', label: 'Person B', detail: 'Re: deck and metrics', meta: '08:05' },
    { id: 'm3', label: 'LinkedIn', detail: 'You appeared in 14 searches', checked: true },
  ],
};

/** A chat whose run (r1) makes a card with the bot's tool, then replies and ends. */
async function runWithCard (env, spec = TRIAGE, { text = 'Three new emails. I ticked two.' } = {}) {
  const { oc, bridge, cards, done } = env;
  oc.connect();
  await settle();
  const chat = await bridge.createChat('');
  await bridge.sendText(chat.id, { clientId: 'q1', text: 'Archive the junk' });
  const key = env.store.chatById(chat.id).session_key;
  oc.push('chat', { runId: 'q1', sessionKey: key, state: 'status' });
  const made = cards.create({ sessionKey: key, toolCallId: 'call-1', card: spec });
  oc.push('chat', { runId: 'q1', sessionKey: key, state: 'delta', deltaText: text, message: { role: 'assistant', content: [{ type: 'text', text }] } });
  oc.push('chat', { runId: 'q1', sessionKey: key, state: 'final', message: { role: 'assistant', content: [{ type: 'text', text }] } });
  await done();
  return { chat, key, id: made.id };
}

// --- the card shape ---

test('cards are checked and reduced to the documented shape, with errors the bot can act on', () => {
  const c = normalizeCard(TRIAGE);
  assert.equal(c.kind, 'checklist');
  assert.equal(c.submit, 'Archive');
  assert.deepEqual(c.items.map((i) => i.checked), [true, false, true]);
  assert.equal(c.minSelect, undefined);

  const yn = normalizeCard({ kind: 'buttons', title: 'Send it?', options: ['Yes', 'No', { label: 'Open', url: 'https://x.example/' }] });
  assert.deepEqual(yn.options.map((o) => o.id), ['o1', 'o2', 'o3']);
  assert.equal(yn.options[2].url, 'https://x.example/');
  assert.equal(yn.submit, undefined);
  assert.equal(normalizeCard({ kind: 'confirm', title: 'Delete 214 emails?', submit: 'Delete 214', danger: true }).cancel, 'Cancel');
  assert.equal(normalizeCard({ kind: 'form', title: 'Table', fields: [{ id: 'n', type: 'number', label: 'Guests', value: '4', min: 1 }] }).fields[0].value, 4);

  const err = (spec, re) => assert.throws(() => normalizeCard(spec), (e) => e.status === 400 && re.test(e.message));
  err({ kind: 'poll', title: 'x' }, /kind must be one of/);
  err({ kind: 'buttons', options: ['a'] }, /title is required/);
  err({ kind: 'buttons', title: 'x', options: [] }, /1-8 options/);
  err({ kind: 'choice', title: 'x', options: ['only'] }, /2-12 options/);
  err({ kind: 'buttons', title: 'x', options: [{ label: 'a', url: 'javascript:alert(1)' }] }, /url must be/);
  err({ kind: 'buttons', title: 'x', options: [{ label: 'a', url: 'https://a.b' }] }, /at least one option must be an answer/);
  err({ kind: 'checklist', title: 'x', items: [{ id: 'a', label: 'A' }, { id: 'a', label: 'B' }] }, /used twice/);
  err({ kind: 'checklist', title: 'x', items: Array.from({ length: 91 }, (_, i) => `e${i}`) }, /1-90 items/);
  err({ kind: 'checklist', title: 'x', items: ['a'], minSelect: 2, maxSelect: 1 }, /minSelect/);
  err({ kind: 'form', title: 'x', fields: [{ type: 'color', label: 'c' }] }, /type must be one of/);
  err({ kind: 'form', title: 'x', fields: [{ type: 'date', label: 'When', value: 'Thursday' }] }, /YYYY-MM-DD/);
  err({ kind: 'buttons', title: 'x'.repeat(121), options: ['a'] }, /longer than 120/);
});

test('answers are checked against the card; the summary and the bot prompt say what was chosen', () => {
  const c = normalizeCard({ ...TRIAGE, minSelect: 1 });
  const a = validateAnswer(c, { action: 'submit', selected: ['m3', 'm1', 'm1'] });
  assert.deepEqual(a.selected, ['m1', 'm3'], 'deduplicated, in the card order');
  assert.equal(answerSummary(c, a), '✓ Archive 2 of 3');
  const p = answerPrompt('c_abc123456789', c, a);
  assert.match(p, /^\[Suslik card answer\] ✓ Archive 2 of 3\n/);
  assert.deepEqual(JSON.parse(p.split('\n')[1]), { card: 'c_abc123456789', kind: 'checklist', title: 'Archive these emails?', action: 'submit', selected: ['m1', 'm3'], count: 2, total: 3 });
  assert.throws(() => validateAnswer(c, { action: 'submit', selected: [] }), /Pick 1-3/);
  assert.throws(() => validateAnswer(c, { action: 'submit', selected: ['zzz'] }), /Unknown item/);
  assert.throws(() => validateAnswer(c, { action: 'cancel' }), /no cancel/);

  const yn = normalizeCard({ kind: 'buttons', title: 'Send?', options: [{ id: 'yes', label: 'Yes' }, { id: 'no', label: 'No' }, { label: 'Docs', url: 'https://d.example' }] });
  assert.equal(answerSummary(yn, validateAnswer(yn, { action: 'option', option: 'no' })), 'No');
  assert.throws(() => validateAnswer(yn, { action: 'option', option: 'o3' }), /Unknown option/, 'a link is not an answer');
  assert.throws(() => validateAnswer(yn, { action: 'submit' }), /answered with an option/);

  const form = normalizeCard({ kind: 'form', title: 'Table', submit: 'Book', cancel: 'Not now', fields: [
    { id: 'name', label: 'Name', required: true }, { id: 'guests', type: 'number', label: 'Guests', min: 1, max: 12 },
    { id: 'at', type: 'datetime', label: 'When' }, { id: 'terrace', type: 'toggle', label: 'Terrace', value: true }] });
  const fa = validateAnswer(form, { action: 'submit', values: { name: 'A', guests: '4', at: '2026-11-06T20:30' } });
  assert.deepEqual(fa.values, { name: 'A', guests: 4, at: '2026-11-06T20:30', terrace: true });
  assert.equal(answerSummary(form, fa), '✓ Book');
  assert.equal(answerSummary(form, validateAnswer(form, { action: 'cancel' })), '✕ Not now');
  assert.throws(() => validateAnswer(form, { action: 'submit', values: { guests: 4 } }), /Name is required/);
  assert.throws(() => validateAnswer(form, { action: 'submit', values: { name: 'A', guests: 40 } }), /at most 12/);
});

test("a card's own words are in its language: \"✓ Набросать 4 из 24\", the answer's JSON unchanged", () => {
  // The morning digest's pick (an answered card once said "Набросать 4 of 24").
  const items = Array.from({ length: 24 }, (_, i) => ({ id: `m${i}`, label: `🔴 Sender ${i} — Re: project scope`, checked: i < 4 }));
  const ru = normalizeCard({ kind: 'checklist', title: 'Кому набросать ответ?', submit: 'Набросать', items });
  assert.equal(cardLang(ru), 'ru', 'the title decides, not the senders in the items');
  const a = validateAnswer(ru, { action: 'submit', selected: ['m0', 'm1', 'm2', 'm3'] });
  assert.equal(answerSummary(ru, a), '✓ Набросать 4 из 24');
  const p = answerPrompt('c_pick', ru, a);
  assert.equal(p.split('\n')[0], '[Suslik card answer] ✓ Набросать 4 из 24');
  assert.deepEqual(JSON.parse(p.split('\n')[1]), { card: 'c_pick', kind: 'checklist', title: 'Кому набросать ответ?', action: 'submit', selected: ['m0', 'm1', 'm2', 'm3'], count: 4, total: 24 });
  // The Telegram copy says it in Russian too, open and answered.
  const tv = telegramView('c_pick', ru);
  assert.match(tv.html, /<i>Выбрано 4 из 24<\/i>/);
  assert.deepEqual(tv.keyboard[24].map((b) => b.text), ['Все', 'Ничего']);
  assert.match(telegramView('c_pick', ru, { state: 'answered', answer: { summary: '✓ Набросать 4 из 24', selected: ['m0', 'm1', 'm2', 'm3'] } }).html,
    /Выбрано 4 из 24[\s\S]*<b>✓ Набросать 4 из 24<\/b>/);
  // English cards are as they were, Russian items under an English title too.
  const en = normalizeCard({ kind: 'checklist', title: 'Archive these emails?', submit: 'Archive', items: [{ id: 'a', label: 'Счёт за ноябрь' }, { id: 'b', label: 'Привет от Пети' }] });
  assert.equal(cardLang(en), 'en');
  assert.equal(answerSummary(en, validateAnswer(en, { action: 'submit', selected: ['a'] })), '✓ Archive 1 of 2');
  assert.match(telegramView('c_en', en).html, /0 of 2 selected/);
  assert.equal(cardLang(normalizeCard({ kind: 'checklist', title: 'Reply to Петя and the rest?', submit: 'Draft', items: ['a'] })), 'en', 'a Russian name in an English title');
  // Default labels in the card's language; a lang the bot gives wins over the words.
  const confirm = normalizeCard({ kind: 'confirm', title: 'Удалить 214 писем?' });
  assert.equal(confirm.submit, 'Подтвердить');
  assert.equal(confirm.cancel, 'Отмена');
  assert.equal(answerSummary(confirm, validateAnswer(confirm, { action: 'cancel' })), '✕ Отмена');
  assert.equal(normalizeCard({ kind: 'checklist', title: 'Кого позвать?', items: ['Аня', 'Боря'] }).submit, 'Готово');
  assert.equal(normalizeCard({ kind: 'confirm', title: 'Delete 214?' }).cancel, 'Cancel');
  const tagged = normalizeCard({ kind: 'checklist', title: 'Q3 deck', submit: 'OK', lang: 'ru', items: ['a', 'b'] });
  assert.equal(tagged.lang, 'ru');
  assert.equal(answerSummary(tagged, validateAnswer(tagged, { action: 'submit', selected: ['i1'] })), '✓ OK 1 из 2');
  assert.equal(cardLang(normalizeCard({ kind: 'checklist', title: 'Кому?', lang: 'en-GB', items: ['a'] })), 'en');
  assert.equal(cardLang({ kind: 'checklist', title: '🔴', items: [{ id: 'a', label: 'Ответ Пете' }] }), 'ru', 'no letters on the card itself: the items say');
  assert.throws(() => normalizeCard({ kind: 'confirm', title: 'x', lang: 'русский' }), /lang must be a language code/);
});

test('the Telegram copy: toggle buttons, All/None and submit for a checklist; no buttons once answered', () => {
  const c = normalizeCard(TRIAGE);
  const v = telegramView('c_abc123456789', c);
  assert.match(v.html, /<b>Archive these emails\?<\/b>/);
  assert.match(v.html, /2 of 3 selected/);
  assert.deepEqual(v.keyboard.map((r) => r.map((b) => b.callback_data)), [['sk:c_abc123456789:t0'], ['sk:c_abc123456789:t1'], ['sk:c_abc123456789:t2'], ['sk:c_abc123456789:a', 'sk:c_abc123456789:n'], ['sk:c_abc123456789:s']]);
  assert.equal(v.keyboard[0][0].text, '☑️ Medium Daily Digest');
  assert.equal(v.keyboard[1][0].text, '⬜ Person B');
  assert.equal(v.keyboard[4][0].text, '✓ Archive (2)');
  assert.ok(v.keyboard.flat().every((b) => Buffer.byteLength(b.callback_data) <= 64));
  assert.equal(telegramView('c_abc123456789', c, { draft: ['m2'] }).keyboard[4][0].text, '✓ Archive (1)');
  const frozen = telegramView('c_abc123456789', c, { state: 'answered', answer: { summary: '✓ Archive 1 of 3', selected: ['m2'] } });
  assert.equal(frozen.keyboard, null);
  assert.match(frozen.html, /1 of 3 selected[\s\S]*<b>✓ Archive 1 of 3<\/b>/);
  const yn = telegramView('c_x12345', normalizeCard({ kind: 'buttons', title: 'Send <it>?', options: ['Yes', 'No', { label: 'Docs', url: 'https://d.example' }] }));
  assert.match(yn.html, /Send &lt;it&gt;\?/);
  assert.deepEqual(yn.keyboard, [[{ text: 'Yes', callback_data: 'sk:c_x12345:o0' }, { text: 'No', callback_data: 'sk:c_x12345:o1' }, { text: 'Docs', url: 'https://d.example' }]]);
  assert.deepEqual(parseCallback('c_abc123456789:t12'), { id: 'c_abc123456789', op: 't', index: 12 });
  assert.equal(parseCallback('c_abc:zz'), null);
  assert.equal(parseCallback('../etc:s'), null);
});

// --- the flow ---

test('a card the bot makes during a run lands on its reply; one answer goes to the bot, both copies freeze', async () => {
  const env = setup();
  const { store, oc, cards, tg, events, done } = env;
  const { chat, key, id } = await runWithCard(env);
  assert.equal(cards.create({ sessionKey: key, toolCallId: 'call-1', card: TRIAGE }).created, false, 'the same tool call makes one card');

  const reply = store.db.prepare("SELECT * FROM messages WHERE chat_id = ? AND role = 'assistant'").all(chat.id);
  assert.equal(reply.length, 1);
  const view = messageJson(reply[0]);
  assert.equal(view.text, 'Three new emails. I ticked two.');
  assert.equal(view.card.id, id);
  assert.equal(view.card.state, 'open');
  assert.ok(events.some((m) => m.card?.id === id), 'the app is told');

  // Telegram: the reply's copy, then the card as its own message with buttons.
  const sends = tg.calls.filter((c) => c.method === 'sendMessage');
  assert.match(sends.at(-2).params.text, /Three new emails/);
  assert.match(sends.at(-1).params.text, /Archive these emails/);
  assert.equal(sends.at(-1).params.reply_markup.inline_keyboard.length, 5);
  const tgId = store.db.prepare('SELECT tg_message_id FROM cards WHERE id = ?').get(id).tg_message_id;
  assert.ok(tgId > 0);

  const r = await cards.answer(chat.id, id, { clientId: 'a1', action: 'submit', selected: ['m1'] }, 1);
  assert.equal(r.card.state, 'answered');
  assert.equal(r.card.answer.summary, '✓ Archive 1 of 3');
  assert.equal(r.card.answer.via, 'app');
  assert.equal(r.message.role, 'user');
  assert.equal(r.message.text, '✓ Archive 1 of 3', 'the owner sees the short answer');
  const sent = oc.calls.filter((c) => c.method === 'chat.send').at(-1).params;
  assert.equal(sent.sessionKey, key);
  assert.match(sent.message, /^\[Suslik card answer\] ✓ Archive 1 of 3\n\{"card":"c_/, 'the bot gets the structured answer');
  assert.deepEqual(JSON.parse(sent.message.split('\n')[1]).selected, ['m1']);

  // Idempotent: the same request again is the same result; a different answer is refused with the card.
  const again = await cards.answer(chat.id, id, { clientId: 'a1', action: 'submit', selected: ['m1'] }, 1);
  assert.equal(again.message.id, r.message.id);
  await assert.rejects(cards.answer(chat.id, id, { clientId: 'a2', action: 'submit', selected: ['m2'] }, 1), (e) => e.status === 409 && e.card.answer.summary === '✓ Archive 1 of 3');
  assert.deepEqual(await cards.telegram({ payload: `${id}:s`, senderId: OWNER_TG, authorized: true }), { ok: true, text: 'Already answered' });
  assert.equal(oc.calls.filter((c) => c.method === 'chat.send').length, 2, 'one question, one answer: nothing sent twice');

  await done();
  const edit = tg.calls.filter((c) => c.method === 'editMessageText').at(-1).params;
  assert.equal(edit.message_id, tgId);
  assert.equal(edit.reply_markup, undefined, 'the Telegram copy lost its buttons');
  assert.match(edit.text, /✓ Archive 1 of 3/);
  assert.equal(messageJson(store.message(chat.id, reply[0].id)).card.state, 'answered', 'the bot message carries the frozen card');
});

// Seen in a real chat: the run after a card answer said a line, called tools, answered and made a card. The
// final event joined both replies; shown as a third bubble, the card went under that copy.
test('a run that narrates, calls tools and answers: the card lands on the answer, nothing is shown or posted twice', async () => {
  const env = setup();
  const { store, oc, bridge, cards, tg, done } = env;
  oc.connect();
  await settle();
  const chat = await bridge.createChat('');
  const run = 'card-c_0123456789ab';
  await bridge.sendText(chat.id, { clientId: run, text: '✓ Набросать ответы 2 из 21' });
  const key = store.chatById(chat.id).session_key;
  const said = (text) => ({ role: 'assistant', content: [{ type: 'text', text }] });
  const narration = 'Now the card for sending.';
  const answer = 'I forwarded the Acme Corp invoice. I drafted replies to both people you picked.';
  oc.push('chat', { runId: run, sessionKey: key, state: 'delta', deltaText: narration, message: said(narration) });
  oc.push('session.message', { sessionKey: key, message: { role: 'assistant', content: narration, timestamp: Date.now(), __openclaw: { id: 'oc-1', runId: run } } });
  oc.push('chat', { runId: run, sessionKey: key, state: 'delta', deltaText: '', replace: true, message: said('') });
  const made = cards.create({ sessionKey: key, toolCallId: 'call-send', card: { kind: 'checklist', title: 'Какие черновики отправить?', submit: 'Отправить', items: ['Person A', 'Person B'] } });
  oc.push('session.message', { sessionKey: key, message: { role: 'assistant', content: answer, timestamp: Date.now(), __openclaw: { id: 'oc-2', runId: run } } });
  oc.push('chat', { runId: run, sessionKey: key, state: 'final', message: said(`${narration}\n\n${answer}`) });
  await done();

  const bot = store.db.prepare("SELECT * FROM messages WHERE chat_id = ? AND role = 'assistant' AND hidden = 0 ORDER BY id").all(chat.id).map(messageJson);
  assert.deepEqual(bot.map((m) => m.text), [narration, answer]);
  assert.equal(bot[1].card?.id, made.id, 'the card is on the answer');
  const posted = tg.calls.filter((c) => c.method === 'sendMessage').map((c) => c.params.text);
  assert.equal(posted.filter((t) => /forwarded the Acme/.test(t)).length, 1, 'the answer goes to Telegram once');
  assert.ok(!posted.some((t) => t.includes(narration) && /forwarded/.test(t)), 'no joined copy in Telegram');
});

test('answering in Telegram: toggles edit the copy, submit answers once for the owner only', async () => {
  const env = setup();
  const { store, oc, cards, tg, done } = env;
  const { chat, id } = await runWithCard(env);
  assert.deepEqual(await cards.telegram({ payload: `${id}:t0`, senderId: '999', authorized: true }), { ok: false, text: 'Only the owner can answer' });
  assert.deepEqual(await cards.telegram({ payload: `${id}:t0`, senderId: OWNER_TG, authorized: false }), { ok: false, text: 'Only the owner can answer' });
  await cards.telegram({ payload: `${id}:t0`, senderId: OWNER_TG, authorized: true }); // m1 off
  await cards.telegram({ payload: `${id}:t1`, senderId: OWNER_TG, authorized: true }); // m2 on
  await done();
  const edit = tg.calls.filter((c) => c.method === 'editMessageText').at(-1).params;
  assert.equal(edit.reply_markup.inline_keyboard[0][0].text, '⬜ Medium Daily Digest');
  assert.equal(edit.reply_markup.inline_keyboard[4][0].text, '✓ Archive (2)');

  assert.deepEqual(await cards.telegram({ payload: `${id}:s`, senderId: OWNER_TG, authorized: true }), { ok: true });
  await done();
  const card = messageJson(store.db.prepare("SELECT * FROM messages WHERE chat_id = ? AND role = 'assistant'").get(chat.id)).card;
  assert.deepEqual(card.answer.selected, ['m2', 'm3']);
  assert.equal(card.answer.via, 'telegram');
  const answer = store.db.prepare("SELECT * FROM messages WHERE chat_id = ? AND role = 'user' ORDER BY id DESC").get(chat.id);
  assert.equal(answer.text, '✓ Archive 2 of 3');
  assert.match(oc.calls.filter((c) => c.method === 'chat.send').at(-1).params.message, /"selected":\["m2","m3"\]/);
  await assert.rejects(cards.answer(chat.id, id, { clientId: 'late', action: 'submit', selected: [] }, 1), (e) => e.status === 409);
  assert.equal(tg.calls.filter((c) => c.method === 'editMessageText').at(-1).params.reply_markup, undefined);
});

test('buttons answer with the tapped option; a card without a run still reaches the chat; other chats are refused', async () => {
  const env = setup({ mirror: false, fallbackMs: 10 });
  const { store, oc, bridge, cards, done } = env;
  const { chat, key, id } = await runWithCard(env, { kind: 'buttons', title: 'Send the deck?', options: [{ id: 'yes', label: 'Yes' }, { id: 'no', label: 'No' }] });
  const r = await cards.answer(chat.id, id, { clientId: 'b1', action: 'option', option: 'yes' }, 1);
  assert.equal(r.message.text, 'Yes');
  await assert.rejects(cards.answer(chat.id, 'c_nope00000000', { action: 'option', option: 'yes' }, 1), (e) => e.status === 404);
  await assert.rejects(cards.answer(chat.id, id, { action: 'option', option: 'yes' }, 2), (e) => e.status === 404, 'another account cannot see the chat');

  // No run going on: attached on its own (the title as its text).
  const lone = cards.create({ sessionKey: key, card: { kind: 'confirm', title: 'Delete 214 emails?', submit: 'Delete 214', danger: true } });
  await new Promise((res) => setTimeout(res, 3100));
  await done();
  const msg = store.db.prepare('SELECT * FROM messages WHERE chat_id = ? AND card LIKE ?').get(chat.id, `%${lone.id}%`);
  assert.equal(msg.text, 'Delete 214 emails?');
  assert.equal(messageJson(msg).card.danger, true);

  assert.throws(() => cards.create({ sessionKey: 'agent:main:nowhere', card: { kind: 'buttons', title: 'x', options: ['a'] } }), (e) => e.status === 404);
  oc.sessions.push({ key: 'agent:main:telegram:direct:1', derivedTitle: 'tg', updatedAt: Date.now() });
  assert.ok(bridge);
});

// A draft reply card as telegram-chats' tgreply makes it (an invented one: a long, mostly Russian draft with Latin names).
const DRAFT = { kind: 'buttons', title: 'Reply to Gleb Varenik?', text: 'Глеб, привет! Короткий апдейт по Project 1: на этой неделе мы наконец перевезли мастерскую на новое место, Marta Quillon уже подписала договор аренды. Первые заказы на зимнюю серию тоже есть.\n\nЯ в Казани до понедельника, 25-го улетаю в Самару. Найдёшь 30 минут в сб–пн? Могу заехать к вам на Lindenstraße. Очень хочу твой честный фидбэк по серии и подходу, даже если это не твоя тема :)',
  options: [{ id: 'send:d_b145556994', label: 'Send', style: 'primary' }, { id: 'edit:d_b145556994', label: 'Edit' }, { id: 'skip:d_b145556994', label: 'Skip' }] };

test('a draft card answered with Send and the owner\'s edited text: kept on the answer, told to the bot, shown in Telegram', async () => {
  const c = normalizeCard(DRAFT);
  const edited = 'Глеб, привет! Найдёшь 30 минут в сб–пн?';
  const a = validateAnswer(c, { action: 'option', option: 'send:d_b145556994', text: `  ${edited}\n` });
  assert.deepEqual(a, { action: 'option', option: 'send:d_b145556994', text: edited }, 'trimmed');
  assert.equal(answerSummary(c, a), 'Send · изменено', 'the card is mostly Russian');
  const j = JSON.parse(answerPrompt('c_d67d76e1ee65', c, a).split('\n')[1]);
  assert.equal(j.text, edited);
  assert.equal(j.option, 'send:d_b145556994');
  // The same text as the card's is no edit; a plain tap has no text.
  assert.deepEqual(validateAnswer(c, { action: 'option', option: 'send:d_b145556994', text: c.text }), { action: 'option', option: 'send:d_b145556994' });
  assert.equal(answerSummary(c, validateAnswer(c, { action: 'option', option: 'send:d_b145556994' })), 'Send');
  assert.throws(() => validateAnswer(c, { action: 'option', option: 'send:d_b145556994', text: '  ' }), /empty/);
  assert.throws(() => validateAnswer(c, { action: 'option', option: 'send:d_b145556994', text: 'x'.repeat(4097) }), /longer than 4096/);
  assert.equal(validateAnswer(c, { action: 'option', option: 'send:d_b145556994', text: 'x'.repeat(4096) }).text.length, 4096);
  const yn = normalizeCard({ kind: 'buttons', title: 'Send the deck?', options: [{ id: 'yes', label: 'Yes' }, { id: 'no', label: 'No' }] });
  assert.throws(() => validateAnswer(yn, { action: 'option', option: 'yes', text: 'hi' }), /no text to edit/);
  const en = normalizeCard({ ...DRAFT, text: 'Hi Gleb, quick update.' });
  assert.equal(answerSummary(en, validateAnswer(en, { action: 'option', option: 'send:d_b145556994', text: 'Hi Gleb!' })), 'Send · edited');
  const tv = telegramView('c_d67d76e1ee65', c, { state: 'answered', answer: { ...a, summary: answerSummary(c, a) } });
  assert.ok(tv.html.includes(edited) && !tv.html.includes('Marta Quillon'), 'Telegram shows the text that was chosen');
  assert.ok(telegramView('c_d67d76e1ee65', c).html.includes('Marta Quillon'), 'open: the draft');

  const env = setup({ mirror: false });
  const { chat, id } = await runWithCard(env, DRAFT, { text: 'Я прочитал обе переписки. Черновик ниже на карточке.' });
  const r = await env.cards.answer(chat.id, id, { clientId: 'e1', action: 'option', option: 'send:d_b145556994', text: edited }, 1);
  assert.equal(r.message.text, 'Send · изменено');
  assert.equal(r.card.answer.text, edited);
  assert.equal(r.card.text, DRAFT.text, 'the card keeps the draft it showed');
  assert.equal(JSON.parse(env.store.db.prepare('SELECT answer FROM cards WHERE id = ?').get(id).answer).via, 'app');
  const prompt = env.store.db.prepare("SELECT prompt FROM messages WHERE chat_id = ? AND text = 'Send · изменено'").get(chat.id).prompt;
  assert.equal(JSON.parse(prompt.split('\n')[1]).text, edited, 'the bot reads the edited text');
});

test('HTTP: the bot listener takes cards with the secret; the app answers once, then gets 409 with the card', async () => {
  const crypto = await import('node:crypto');
  const fs = await import('node:fs');
  const os = await import('node:os');
  const path = await import('node:path');
  const { Auth, totpAt } = await import('../src/auth.js');
  const { Inbox } = await import('../src/inbox.js');
  const { buildServer, buildBotServer } = await import('../src/server.js');
  const SECRET = Buffer.from('12345678901234567890');
  const tmp = fs.mkdtempSync(path.join(os.tmpdir(), 'suslik-cards-'));
  const config = loadConfig({ SUSLIK_PACE_MS: '0', SUSLIK_SECRET_KEY: crypto.randomBytes(32).toString('hex'), SUSLIK_DATA_DIR: tmp, SUSLIK_BOT_TOKEN: 'x' });
  const db = openDb(':memory:');
  const store = new Store(db);
  const auth = new Auth({ db, config });
  auth.setPassword('owner password 123');
  auth.setTotpSecret(SECRET);
  const oc = new FakeOpenClaw();
  const bridge = new Bridge({ store, oc, config });
  const inbox = new Inbox({ db });
  const cards = new Cards({ store, bridge, fallbackMs: 5 });
  const app = buildServer({ config, auth, bridge, store, inbox });
  const bot = buildBotServer({ inbox, token: 'bot-secret', deliver: async () => {}, cards });
  oc.connect();
  await settle();
  const chat = await bridge.createChat('');
  await bridge.sendText(chat.id, { clientId: 'q1', text: 'Send it?' });
  const key = store.chatById(chat.id).session_key;
  const bh = { authorization: 'Bearer bot-secret' };
  const card = { kind: 'buttons', title: 'Send the deck?', options: [{ id: 'yes', label: 'Yes' }, { id: 'no', label: 'No' }] };
  assert.equal((await bot.inject({ method: 'POST', url: '/internal/cards', payload: { sessionKey: key, card } })).statusCode, 401);
  const badCard = await bot.inject({ method: 'POST', url: '/internal/cards', headers: bh, payload: { sessionKey: key, card: { kind: 'buttons', title: 'x' } } });
  assert.equal(badCard.statusCode, 400);
  assert.match(badCard.json().error, /1-8 options/, 'the bot reads why');
  assert.equal((await bot.inject({ method: 'POST', url: '/internal/cards', headers: bh, payload: { sessionKey: 'agent:main:other', card } })).statusCode, 404);
  const made = await bot.inject({ method: 'POST', url: '/internal/cards', headers: bh, payload: { sessionKey: key, toolCallId: 't1', card } });
  assert.equal(made.statusCode, 200);
  const id = made.json().id;
  await new Promise((r) => setTimeout(r, 3100)); // no run in this test: attached on its own

  const login = await app.inject({ method: 'POST', url: '/api/v1/auth/login', payload: { password: 'owner password 123', totp: totpAt(SECRET, Math.floor(Date.now() / 30_000)) } });
  const h = { authorization: `Bearer ${login.json().token}` };
  const hist = (await app.inject({ method: 'GET', url: `/api/v1/chats/${chat.id}/messages`, headers: h })).json().messages;
  assert.equal(hist.at(-1).card.id, id);
  const url = `/api/v1/chats/${chat.id}/cards/${id}/answer`;
  assert.equal((await app.inject({ method: 'POST', url, headers: h, payload: { clientId: 'x1', action: 'option', option: 'maybe' } })).statusCode, 400);
  const ok = await app.inject({ method: 'POST', url, headers: h, payload: { clientId: 'x1', action: 'option', option: 'yes' } });
  assert.equal(ok.statusCode, 200);
  assert.equal(ok.json().message.text, 'Yes');
  assert.equal(ok.json().card.answer.option, 'yes');
  assert.equal((await app.inject({ method: 'POST', url, headers: h, payload: { clientId: 'x1', action: 'option', option: 'yes' } })).json().message.id, ok.json().message.id);
  const late = await app.inject({ method: 'POST', url, headers: h, payload: { clientId: 'x2', action: 'option', option: 'no' } });
  assert.equal(late.statusCode, 409);
  assert.equal(late.json().card.answer.summary, 'Yes');
  assert.equal((await bot.inject({ method: 'GET', url: `/internal/cards/${id}` })).statusCode, 401);
  assert.equal((await bot.inject({ method: 'GET', url: '/internal/cards/c_nosuchcard00', headers: bh })).statusCode, 404);
  const looked = (await bot.inject({ method: 'GET', url: `/internal/cards/${id}`, headers: bh })).json();
  assert.equal(looked.state, 'answered');
  assert.equal(looked.chatId, chat.id);
  assert.equal(looked.card.title, 'Send the deck?');
  assert.deepEqual([looked.answer.action, looked.answer.option, looked.answer.via], ['option', 'yes', 'app']);
  const tap = await bot.inject({ method: 'POST', url: '/internal/cards/telegram', headers: bh, payload: { payload: `${id}:o1`, senderId: '1', authorized: true } });
  assert.equal(tap.json().ok, false, 'no owner Telegram id configured: taps do not count');
  await app.close();
  await bot.close();
});
