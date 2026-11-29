// SPDX-License-Identifier: AGPL-3.0-only
import { test } from 'node:test';
import assert from 'node:assert/strict';
import { openDb, Store, messageJson } from '../src/db.js';
import { Bridge } from '../src/bridge.js';
import { loadConfig } from './test-config.js';
import { TelegramMirror } from '../src/telegram-mirror.js';
import { Cards, normalizeCard, validateAnswer, answerSummary, answerPrompt, telegramView, parseCallback } from '../src/cards.js';
import { FakeOpenClaw } from './fake-openclaw.js';
import { readFileSync } from 'node:fs';
import { fileURLToPath } from 'node:url';
import { join } from 'node:path';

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

test("the gateway's own words on a card are English, a Russian card's own words and the answer's JSON unchanged", () => {
  // The morning digest's pick, written by the bot in Russian.
  const items = Array.from({ length: 24 }, (_, i) => ({ id: `m${i}`, label: `🔴 Sender ${i} — Re: project scope`, checked: i < 4 }));
  const ru = normalizeCard({ kind: 'checklist', title: 'Кому набросать ответ?', submit: 'Набросать', items });
  const a = validateAnswer(ru, { action: 'submit', selected: ['m0', 'm1', 'm2', 'm3'] });
  assert.equal(answerSummary(ru, a), '✓ Набросать 4 of 24');
  const p = answerPrompt('c_pick', ru, a);
  assert.equal(p.split('\n')[0], '[Suslik card answer] ✓ Набросать 4 of 24');
  assert.deepEqual(JSON.parse(p.split('\n')[1]), { card: 'c_pick', kind: 'checklist', title: 'Кому набросать ответ?', action: 'submit', selected: ['m0', 'm1', 'm2', 'm3'], count: 4, total: 24 });
  const tv = telegramView('c_pick', ru);
  assert.match(tv.html, /<i>4 of 24 selected<\/i>/);
  assert.match(tv.html, /Кому набросать ответ\?/);
  assert.deepEqual(tv.keyboard[24].map((b) => b.text), ['All', 'None']);
  const en = normalizeCard({ kind: 'checklist', title: 'Archive these emails?', submit: 'Archive', items: [{ id: 'a', label: 'Счёт за ноябрь' }, { id: 'b', label: 'Привет от Пети' }] });
  assert.equal(answerSummary(en, validateAnswer(en, { action: 'submit', selected: ['a'] })), '✓ Archive 1 of 2');
  assert.match(telegramView('c_en', en).html, /0 of 2 selected/);
  // Default labels are English whatever the card's language; a lang the bot gives is kept on the card.
  const confirm = normalizeCard({ kind: 'confirm', title: 'Удалить 214 писем?' });
  assert.equal(confirm.submit, 'Confirm');
  assert.equal(answerSummary(confirm, validateAnswer(confirm, { action: 'cancel' })), '✕ Cancel');
  assert.equal(normalizeCard({ kind: 'checklist', title: 'Кого позвать?', items: ['Аня', 'Боря'] }).submit, 'Submit');
  const tagged = normalizeCard({ kind: 'checklist', title: 'Q3 deck', submit: 'OK', lang: 'ru', items: ['a', 'b'] });
  assert.equal(tagged.lang, 'ru');
  assert.equal(answerSummary(tagged, validateAnswer(tagged, { action: 'submit', selected: ['i1'] })), '✓ OK 1 of 2');
  assert.throws(() => normalizeCard({ kind: 'confirm', title: 'x', lang: 'русский' }), /lang must be a language code/);
});

// A draft reply card as telegram-chats' tgreply makes it (an invented one: a long, mostly Russian draft with Latin names).
const DRAFT = { kind: 'buttons', title: 'Reply to Gleb Varenik?', text: 'Глеб, привет! Короткий апдейт по Project 1: на этой неделе мы наконец перевезли мастерскую на новое место, Marta Quillon уже подписала договор аренды. Первые заказы на зимнюю серию тоже есть.\n\nЯ в Казани до понедельника, 25-го улетаю в Самару. Найдёшь 30 минут в сб–пн? Могу заехать к вам на Lindenstraße. Очень хочу твой честный фидбэк по серии и подходу, даже если это не твоя тема :)',
  options: [{ id: 'send:d_b145556994', label: 'Send', style: 'primary' }, { id: 'edit:d_b145556994', label: 'Edit' }, { id: 'skip:d_b145556994', label: 'Skip' }] };

test('a draft card answered with Send and the owner\'s edited text: kept on the answer, told to the bot, shown in Telegram', async () => {
  const c = normalizeCard(DRAFT);
  const edited = 'Глеб, привет! Найдёшь 30 минут в сб–пн?';
  const a = validateAnswer(c, { action: 'option', option: 'send:d_b145556994', text: `  ${edited}\n` });
  assert.deepEqual(a, { action: 'option', option: 'send:d_b145556994', text: edited }, 'trimmed');
  assert.equal(answerSummary(c, a), 'Send · edited');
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
  assert.equal(r.message.text, 'Send · edited');
  assert.equal(r.card.answer.text, edited);
  assert.equal(r.card.text, DRAFT.text, 'the card keeps the draft it showed');
  assert.equal(JSON.parse(env.store.db.prepare('SELECT answer FROM cards WHERE id = ?').get(id).answer).via, 'app');
  const prompt = env.store.db.prepare("SELECT prompt FROM messages WHERE chat_id = ? AND text = 'Send · edited'").get(chat.id).prompt;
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

// The host's payment gate (selfadmin/payments.py) approves a payment on the owner's tap on its Pay card by reading
// exactly this answer; tests/test_payments.py reads the same file. A tap the host cannot read is a tap ignored (it
// read action "confirm" while this sends "submit", 2026-11-29), so a change here must change both.
test('a tap on the Pay card of a payment reaches the bot exactly as the payment gate reads it', async () => {
  const fx = JSON.parse(readFileSync(join(fileURLToPath(new URL('.', import.meta.url)), '..', '..', 'tests', 'fixtures', 'pay-card-answers.json'), 'utf8'));
  const card = normalizeCard(fx.card);
  const pay = validateAnswer(card, { action: 'submit' });
  assert.equal(answerSummary(card, pay), fx.pay_summary);
  assert.equal(answerPrompt(fx.id, card, pay), fx.pay);
  const cancel = validateAnswer(card, { action: 'cancel' });
  assert.equal(answerSummary(card, cancel), fx.cancel_summary);
  assert.equal(answerPrompt(fx.id, card, cancel), fx.cancel);

  // The same answer, and the card record the gate checks (state, action), from the app and from Telegram.
  const record = (env, id) => {
    const row = env.store.db.prepare('SELECT spec, state, answer FROM cards WHERE id = ?').get(id);
    return { spec: JSON.parse(row.spec), state: row.state, answer: JSON.parse(row.answer || '{}') };
  };
  const promptOf = (env, chat, summary) => env.store.db.prepare('SELECT prompt FROM messages WHERE chat_id = ? AND text = ?').get(chat.id, summary)?.prompt;
  for (const via of ['app', 'telegram']) {
    const env = setup({ mirror: false });
    const { chat, id } = await runWithCard(env, fx.card, { text: 'Pay 79.00 EUR at Example Shop? Ref PAY-TEST.' });
    if (via === 'app') await env.cards.answer(chat.id, id, { clientId: 'p1', action: 'submit' }, 1);
    else {
      assert.equal((await env.cards.telegram({ payload: `${id}:s`, senderId: '999', authorized: true })).ok, false, 'only the owner taps');
      assert.equal(record(env, id).state, 'open');
      assert.equal((await env.cards.telegram({ payload: `${id}:s`, senderId: OWNER_TG, authorized: true })).ok, true);
    }
    await env.done();
    assert.equal(promptOf(env, chat, fx.pay_summary), fx.pay.replace(fx.id, id), via);
    const r = record(env, id);
    assert.deepEqual([r.spec.kind, r.spec.title, r.state, r.answer.action, r.answer.via], ['confirm', fx.card.title, 'answered', 'submit', via]);
  }
});
