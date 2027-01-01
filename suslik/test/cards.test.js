// SPDX-License-Identifier: AGPL-3.0-only
import { test } from 'node:test';
import assert from 'node:assert/strict';
import { openDb, Store, messageJson } from '../src/db.js';
import { Bridge } from '../src/bridge.js';
import { loadConfig } from './test-config.js';
import { TelegramMirror } from '../src/telegram-mirror.js';
import { Cards, normalizeCard, validateAnswer, answerSummary, answerPrompt, telegramView, parseCallback, sendAction, approvesSend, LIMITS } from '../src/cards.js';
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

// --- send approvals carry the text; stale cards close (chat 455, 2026-12-03: a Send card without the email, still live
// after the email went out on a typed "send it", and two open cards for the same update) ---

const EMAIL = 'Hi Rowan,\n\nThursday at 10:00 works for us. I will bring the signed copy.\n\nBest,\nAlex';

test('a card that approves sending something must carry the exact text that goes out', () => {
  const err = (spec, re) => assert.throws(() => normalizeCard(spec), (e) => e.status === 400 && re.test(e.message));
  const noText = /approves sending something.*exact final text/;
  // The card of 3 Dec: a title and Send / Edit, the email nowhere.
  err({ kind: 'buttons', title: 'Письмо Rowan (Example Ltd)', options: [{ id: 'send', label: 'Отправить', style: 'primary' }, { id: 'edit', label: 'Поправлю' }] }, noText);
  err({ kind: 'buttons', title: 'Reply to Rowan?', options: [{ id: 'send:d_1', label: 'Go' }, { id: 'skip:d_1', label: 'Skip' }] }, noText);
  err({ kind: 'choice', title: 'Which reply?', options: [{ id: 'send', label: 'The short one' }, { id: 'b', label: 'Wait' }] }, noText);
  // The bot's own statement: a confirm whose submit sends, or a card it says sends.
  err({ kind: 'confirm', title: 'Email Rowan now?', submit: 'Send email', sends: true }, noText);
  err({ kind: 'buttons', title: 'Post it?', sends: true, text: 'x', options: [{ id: 'go', label: 'Post' }] }, /needs the option that sends to have id "send"/);
  err({ kind: 'form', title: 'x', sends: true, fields: [{ id: 'n', type: 'text', label: 'N' }] }, /sends is for buttons, choice and confirm/);
  // Never its words (docs/NO_VOCABULARIES.md): a label alone makes nothing a send approval.
  assert.equal(sendAction(normalizeCard({ kind: 'buttons', title: 'x', options: [{ id: 'go', label: 'Send' }] })), null);
  // With the text it is a card like any other, and the text may be as long as an email.
  const ok = normalizeCard({ kind: 'buttons', title: 'Письмо Rowan (Example Ltd)', text: EMAIL, options: [{ id: 'send', label: 'Отправить' }, { id: 'edit', label: 'Поправлю' }] });
  assert.equal(ok.text, EMAIL);
  assert.equal(sendAction(ok).id, 'send');
  assert.equal(normalizeCard({ kind: 'confirm', title: 'Email Rowan now?', submit: 'Send email', sends: true, text: EMAIL }).text, EMAIL);
  assert.equal(ok.sends, true, 'the app and tools see it');
  const long = 'x'.repeat(LIMITS.sendText);
  assert.equal(normalizeCard({ kind: 'buttons', title: 'Send?', text: long, options: [{ id: 'send', label: 'Send' }] }).text.length, LIMITS.sendText);
  err({ kind: 'buttons', title: 'Send?', text: `${long}x`, options: [{ id: 'send', label: 'Send' }] }, new RegExp(`longer than ${LIMITS.sendText}`));
  // Cards that send nothing are as before: no text needed, the short limit.
  for (const spec of [
    { kind: 'buttons', title: 'Send the deck?', options: [{ id: 'yes', label: 'Yes' }, { id: 'no', label: 'No' }] },
    { kind: 'form', title: 'Table', fields: [{ id: 'n', type: 'number', label: 'Guests' }] }, // a form's default submit is "Send"
    { kind: 'checklist', title: 'Who gets the invite?', submit: 'Send', items: ['a', 'b'] },
    { kind: 'confirm', title: 'Delete 214 emails?', submit: 'Delete 214' },
    { kind: 'buttons', title: 'Open Google', options: [{ label: 'Send feedback', url: 'https://x.example/' }, { id: 'done', label: 'Done' }] },
  ]) assert.equal(sendAction(normalizeCard(spec)), null, spec.title);
  err({ kind: 'buttons', title: 'x', text: 'y'.repeat(601), options: ['Yes'] }, /longer than 600/);
  // What a send tool reads: his tap on the send action approves; any other answer does not.
  assert.equal(approvesSend(ok, { action: 'option', option: 'send' }), true);
  assert.equal(approvesSend(ok, { action: 'option', option: 'edit' }), false);
  assert.equal(approvesSend(ok, { action: 'closed', closed: 'done' }), false);
});

test('what he wrote after an open card is on its lookup: not what stood before, not the bot, not a tap, not an hour later', async () => {
  const env = setup({ mirror: false });
  const { chat, id } = await runWithCard(env, { kind: 'buttons', title: 'Reply to Rowan?', text: 'On my way', options: [{ id: 'send:d_1', label: 'Send' }, { id: 'skip:d_1', label: 'Skip' }] }, { text: 'A draft.' });
  const now = Math.floor(Date.now() / 1000);
  const shown = (at) => env.store.db.prepare('UPDATE cards SET created_at = ? WHERE id = ?').run(at, id);
  const write = (n, role, text, date, prompt = '') => env.store.db.prepare(
    'INSERT INTO messages (chat_id, id, role, text, date, prompt) VALUES (?, ?, ?, ?, ?, ?)').run(chat.id, n, role, text, date, prompt);
  shown(now + 1);
  assert.equal(env.cards.lookup(id).ownerWrote, null, 'his request before the card');
  shown(now - 7200);
  env.store.db.prepare('DELETE FROM messages WHERE chat_id = ? AND role = ?').run(chat.id, 'user');
  write(901, 'user', 'send them all', now - 4000);
  assert.equal(env.cards.lookup(id).ownerWrote, null, 'over an hour old');
  write(902, 'assistant', 'send them all', now - 5);
  write(903, 'user', 'Yes', now - 4, '[Suslik card answer] Yes');
  assert.equal(env.cards.lookup(id).ownerWrote, null, 'the bot, and his tap on another card');
  write(904, 'user', 'send them all except Robin', now - 3);
  assert.deepEqual(env.cards.lookup(id).ownerWrote, { id: 904, text: 'send them all except Robin', at: now - 3 });
  env.cards.close(id, { as: 'done' });
  assert.equal(env.cards.lookup(id).ownerWrote, null, 'a closed card');
});

test('a closed card is frozen everywhere: done or replaced, no answer reaches the bot, a stale tap is refused', async () => {
  const SEND = { kind: 'buttons', title: 'Email to Rowan', text: EMAIL, options: [{ id: 'send', label: 'Send', style: 'primary' }, { id: 'edit', label: 'Edit' }] };
  for (const as of ['done', 'replaced']) {
    const env = setup();
    const { chat, id } = await runWithCard(env, SEND, { text: 'Here is the email.' });
    const before = env.store.db.prepare('SELECT COUNT(*) n FROM messages WHERE chat_id = ?').get(chat.id).n;
    const tgId = env.store.db.prepare('SELECT tg_message_id FROM cards WHERE id = ?').get(id).tg_message_id;
    assert.ok(tgId > 0, 'the Telegram copy is out');
    const r = env.cards.close(id, { as });
    assert.deepEqual(r, { id, state: as, closed: true });
    await env.done();
    // The app's copy: frozen with a line, ✓ for done and ✕ (an answer the apps draw as a cancel) for replaced.
    const view = JSON.parse(env.store.db.prepare('SELECT card FROM messages WHERE chat_id = ? AND card LIKE ?').get(chat.id, `%${id}%`).card);
    assert.equal(view.state, as);
    assert.deepEqual([view.answer.action, view.answer.closed, view.answer.summary, view.answer.via], as === 'done' ? ['closed', 'done', 'Done', 'bot'] : ['cancel', 'replaced', 'Replaced by a newer card', 'bot']);
    assert.ok(env.events.some((m) => m.card?.state === as), 'the apps were told');
    // The Telegram copy loses its buttons.
    const edit = env.tg.calls.filter((c) => c.method === 'editMessageText' && c.params.message_id === tgId).at(-1);
    assert.ok(edit && !edit.params.reply_markup, 'no keyboard');
    assert.match(edit.params.text, as === 'done' ? /✓ Done/ : /✕ Replaced by a newer card/);
    // A stale tap, in the app or in Telegram, is refused and becomes no message for the bot.
    await assert.rejects(env.cards.answer(chat.id, id, { clientId: 'late', action: 'option', option: 'send' }, 1), (e) => e.status === 409 && e.message === 'This card is closed' && e.card.state === as);
    assert.deepEqual(await env.cards.telegram({ payload: `${id}:o0`, senderId: OWNER_TG, authorized: true }), { ok: true, text: 'This card is closed' });
    await env.done();
    assert.equal(env.store.db.prepare('SELECT COUNT(*) n FROM messages WHERE chat_id = ?').get(chat.id).n, before, 'nothing reached the chat or the bot');
    // Closing again, or closing an answered card, changes nothing.
    assert.deepEqual(env.cards.close(id, { as: 'done' }), { id, state: as, closed: false });
  }
  const env = setup({ mirror: false });
  const { chat, id } = await runWithCard(env, SEND, { text: 'Here is the email.' });
  await env.cards.answer(chat.id, id, { clientId: 'a1', action: 'option', option: 'edit' }, 1);
  assert.deepEqual(env.cards.close(id, { as: 'done' }), { id, state: 'answered', closed: false });
  assert.equal(env.cards.lookup(id).answer.option, 'edit', 'his answer stays');
  assert.throws(() => env.cards.close(id, { as: 'gone' }), /as must be done or replaced/);
  assert.throws(() => env.cards.close('c_nosuchcard00'), (e) => e.status === 404);
  assert.throws(() => env.cards.close(id, { chatId: chat.id + 1 }), (e) => e.status === 404, 'only in its own chat');
  // The bot's note is the line the card shows.
  const env2 = setup({ mirror: false });
  const two = await runWithCard(env2, SEND, { text: 'Here is the email.' });
  env2.cards.close(two.id, { as: 'done', note: 'Отправлено' });
  assert.equal(env2.cards.lookup(two.id).answer.summary, 'Отправлено');
  assert.throws(() => env2.cards.close(two.id, { note: 'x'.repeat(65) }), /longer than 64/);
});

test('a newer card with the same title replaces the open ones before it; other open cards stay', async () => {
  const env = setup({ mirror: false });
  const UPDATE = (text) => ({ kind: 'buttons', title: 'Апдейт Rowan', text, options: [{ id: 'send', label: 'Отправить' }, { id: 'edit', label: 'Поправлю' }] });
  const first = await runWithCard(env, UPDATE('Long version.'), { text: 'Draft.' });
  const other = env.cards.create({ sessionKey: first.key, toolCallId: 'call-2', card: { kind: 'buttons', title: 'Book the table?', options: ['Yes', 'No'] } });
  const second = env.cards.create({ sessionKey: first.key, toolCallId: 'call-3', card: UPDATE('Short version.') });
  await env.done();
  assert.equal(env.cards.lookup(first.id).state, 'replaced');
  assert.equal(env.cards.lookup(first.id).answer.replacedBy, second.id);
  assert.equal(env.cards.lookup(other.id).state, 'open', 'a different question stays open');
  assert.equal(env.cards.lookup(second.id).state, 'open');
  // The same tool call again makes nothing and replaces nothing.
  assert.equal(env.cards.create({ sessionKey: first.key, toolCallId: 'call-3', card: UPDATE('Short version.') }).created, false);
  assert.equal(env.cards.lookup(second.id).state, 'open');
  await assert.rejects(env.cards.answer(first.chat.id, first.id, { clientId: 'old', action: 'option', option: 'send' }, 1), (e) => e.status === 409);
});

test('HTTP: the bot closes only its own chat\'s cards; a send tool reads whether a card sends and was approved', async () => {
  const { buildBotServer } = await import('../src/server.js');
  const { Inbox } = await import('../src/inbox.js');
  const env = setup({ mirror: false });
  const SEND = { kind: 'buttons', title: 'Email to Rowan', text: EMAIL, options: [{ id: 'send', label: 'Send' }, { id: 'edit', label: 'Edit' }] };
  const { chat, key, id } = await runWithCard(env, SEND, { text: 'Here is the email.' });
  const bot = buildBotServer({ inbox: new Inbox({ db: env.store.db }), token: 'bot-secret', deliver: async () => {}, cards: env.cards });
  const bh = { authorization: 'Bearer bot-secret' };
  const look = async (cid) => (await bot.inject({ method: 'GET', url: `/internal/cards/${cid}`, headers: bh })).json();
  assert.deepEqual([(await look(id)).sends, (await look(id)).approved], [true, false]);
  const close = (cid, payload, headers = bh) => bot.inject({ method: 'POST', url: `/internal/cards/${cid}/close`, headers, payload });
  assert.equal((await close(id, { as: 'done' }, {})).statusCode, 401);
  assert.equal((await close(id, { sessionKey: 'agent:main:other', as: 'done' })).statusCode, 404, 'another session');
  assert.equal((await close(id, { sessionKey: key, as: 'later' })).statusCode, 400);
  const ok = await close(id, { sessionKey: key, as: 'done', note: 'Sent' });
  assert.equal(ok.statusCode, 200);
  assert.deepEqual(ok.json(), { ok: true, id, state: 'done', closed: true });
  assert.deepEqual([(await look(id)).state, (await look(id)).approved], ['done', false]);
  // A tap on Send approves; the send tool reads approved.
  const second = env.cards.create({ sessionKey: key, toolCallId: 'call-9', card: { ...SEND, title: 'Email to Rowan, take 2' } });
  env.cards.attachPending(chat.id, null, { force: true });
  await env.cards.answer(chat.id, second.id, { clientId: 's1', action: 'option', option: 'send' }, 1);
  assert.deepEqual([(await look(second.id)).sends, (await look(second.id)).approved], [true, true]);
  // A tool without a session (google-actions send) closes by id.
  const third = env.cards.create({ sessionKey: key, toolCallId: 'call-10', card: { ...SEND, title: 'Email to Rowan, take 3' } });
  assert.equal((await close(third.id, { as: 'done' })).json().closed, true);
  await bot.close();
});

test('plugin: suslik_card and suslik_card_close act only in the calling session', async () => {
  const fs = await import('node:fs');
  const os = await import('node:os');
  const path = await import('node:path');
  const { buildBotServer } = await import('../src/server.js');
  const { Inbox } = await import('../src/inbox.js');
  const env = setup({ mirror: false });
  const { key, id } = await runWithCard(env, { kind: 'buttons', title: 'Book the table?', options: ['Yes', 'No'] });
  const bot = buildBotServer({ inbox: new Inbox({ db: env.store.db }), token: 'bot-secret', deliver: async () => {}, cards: env.cards });
  await bot.listen({ port: 0, host: '127.0.0.1' });
  try {
    const dir = fs.mkdtempSync(path.join(os.tmpdir(), 'suslik-plugin-close-'));
    const sdk = path.join(dir, 'node_modules', 'openclaw');
    fs.mkdirSync(sdk, { recursive: true });
    fs.writeFileSync(path.join(sdk, 'package.json'), JSON.stringify({ name: 'openclaw', type: 'module', exports: { './plugin-sdk/plugin-entry': './plugin-entry.js' } }));
    fs.writeFileSync(path.join(sdk, 'plugin-entry.js'), 'export const definePluginEntry = (e) => e;\n');
    fs.copyFileSync(new URL('../openclaw-plugin/suslik-cards/index.js', import.meta.url), path.join(dir, 'index.js'));
    fs.writeFileSync(path.join(dir, 'package.json'), JSON.stringify({ type: 'module' }));
    fs.writeFileSync(path.join(dir, 'token'), 'bot-secret');
    process.env.SUSLIK_CARDS_URL = `http://127.0.0.1:${bot.server.address().port}`;
    process.env.SUSLIK_NOTIFY_TOKEN_FILE = path.join(dir, 'token');
    const entry = (await import(path.join(dir, 'index.js'))).default;
    const tools = {};
    entry.register({ registerTool (factory, { name }) { tools[name] = factory; }, registerInteractiveHandler () {}, on () {} });
    const tool = tools.suslik_card({ sessionKey: key });
    const { properties, additionalProperties } = tool.parameters;
    assert.equal(additionalProperties, false);
    assert.equal(properties.buttons.type, 'array');
    assert.deepEqual(properties.buttons.items, properties.options.items);
    const buttons = [{ id: 'invite', label: 'Invite', style: 'primary' }, { id: 'skip', label: 'Skip' }];
    const spec = { kind: 'buttons', title: 'Invite guests?', buttons };
    const canonical = { kind: spec.kind, title: spec.title, options: buttons };
    const create = async (card) => (await tool.execute('invite', card)).details;
    assert.equal((await tools.suslik_card({ sessionKey: 'agent:main:cron:x' }).execute('invite', spec)).details.ok, false);
    assert.equal((await create({ ...spec, options: [{ label: 'Other' }] })).ok, false);
    assert.equal((await create({ ...spec, kind: 'confirm' })).ok, false);
    assert.match((await create({ ...spec, buttons: [{ id: 'send', label: 'Send' }] })).error, /exact final text/);
    const made = await create(spec);
    assert.equal(made.ok, true);
    assert.deepEqual(env.cards.lookup(made.id).card, normalizeCard(canonical));
    assert.deepEqual(await create(canonical), made, 'retrying with options keeps the same tool call id');

    const stranger = await tools.suslik_card_close({ sessionKey: 'agent:main:cron:x' }).execute('t0', { card: id, as: 'done' });
    assert.equal(stranger.details.ok, false);
    assert.equal(env.cards.lookup(id).state, 'open');
    const r = await tools.suslik_card_close({ sessionKey: key }).execute('t1', { card: id, as: 'done' });
    assert.deepEqual(r.details, { ok: true, id, state: 'done', closed: true });
    assert.match(r.content[0].text, /is closed \(done\): its buttons no longer work/);
    const again = await tools.suslik_card_close({ sessionKey: key }).execute('t2', { card: id, as: 'replaced' });
    assert.match(again.content[0].text, /was already done; nothing changed/);
  } finally {
    await bot.close();
  }
});

test('mixed galleries survive attachment and answering without changing what the owner approves', async () => {
  const env = setup({ mirror: false });
  const media = [
    { type: 'image', url: 'https://media.example.com/a.jpg', caption: 'First' },
    { type: 'video', url: 'https://media.example.com/b.mp4', preview: 'https://media.example.com/b.jpg' },
  ];
  const { chat, id } = await runWithCard(env, { ...DRAFT, media }, { text: 'Review' });
  assert.deepEqual(env.cards.result(id).card.media, media);
  assert.equal(env.cards.result(id).card.state, 'open');
  const r = await env.cards.answer(chat.id, id, { action: 'option', option: 'send:d_b145556994' }, 1);
  assert.deepEqual(r.card.media, media);
  assert.equal(r.card.text, DRAFT.text);
  assert.ok(approvesSend(r.card, r.card.answer));
});

test('reject malformed galleries before attachment', () => {
  const image = { type: 'image', url: 'https://media.example.com/a.jpg' };
  for (const media of [null, {}, Array(21).fill(image), [null], [{ ...image, type: 'html' }],
    [{ ...image, preview: 'file:///private' }], [{ ...image, caption: 'a'.repeat(301) }],
    ...['javascript:alert(0)', 'http://example.org', 'https://127.1', 'https://[::1]', 'https://u:p@example.org', 'https://host.local'].map(url => [{ ...image, url }])]) {
    assert.throws(() => normalizeCard({ ...DRAFT, media }));
  }
  assert.equal(normalizeCard({ ...DRAFT, media: Array(20).fill(image) }).media.length, 20);
});

const signIn = 'https://app.pandadoc.com/oauth2/authorize?state=synthetic-state&redirect_uri=https%3A%2F%2Fexample.test';
const connectRow = (overrides = {}) => ({
  role: 'toolResult', toolName: 'pandadoc__connect', toolCallId: 'p1', isError: false,
  content: [{ type: 'text', text: 'Private tool response' }],
  details: { mcpConnect: { serverName: 'pandadoc', authorizationUrl: signIn } },
  __openclaw: { runId: 'r1' }, ...overrides,
});

async function liveSignIn () {
  const env = setup();
  const { oc, bridge, store } = env;
  oc.connect();
  await settle();
  const { id } = await bridge.createChat('');
  await bridge.sendText(id, { clientId: 'r1', text: 'Open my document' });
  const chat = store.chatById(id);
  const turn = { runId: 'r1', sessionKey: chat.session_key };
  oc.push('chat', { ...turn, state: 'status' });
  const live = (message) => oc.push('session.message', { ...turn, message });
  const end = (state = 'final') => oc.push('chat', { ...turn, state, message: { role: 'assistant', content: [{ type: 'text', text: 'Please connect.' }] } });
  const rows = () => store.messagesBefore(id, 0, 20).filter((row) => row.card);
  return { ...env, turn, chat, live, end, rows };
}

test('live MCP sign-in uses a single app URL button, private to the reply', async () => {
  const { live, end, done, rows, cards, tg, events, bridge, chat } = await liveSignIn();
  live(connectRow());
  live(connectRow());
  end();
  await done();
  const replies = rows();
  assert.equal(replies.length, 1);
  assert.equal(replies[0].text, 'Please connect.');
  const card = JSON.parse(replies[0].card);
  assert.equal(card.options[0].url, signIn);
  assert.equal(card.options[0].label, 'Connect PandaDoc');
  assert.equal(card.kind, 'buttons');
  assert.equal(cards.lookup(card.id), null);
  assert.ok(events.some((e) => e.card?.id === card.id));
  assert.doesNotMatch(JSON.stringify(tg.calls), /synthetic-state|Private tool response/);
  assert.doesNotMatch(JSON.stringify(events.map((e) => e.text)), /synthetic-state|Private tool response/);
  assert.equal((await bridge.history(chat.id, 0, 20, chat.user_id)).messages.at(-1).card.id, card.id);
});

test('same-run MCP recheck keeps an existing interactive card and does not replay earlier links', async () => {
  const { bridge, chat, turn, oc, cards, end, done, rows } = await liveSignIn();
  cards.create({ sessionKey: turn.sessionKey, card: TRIAGE });
  bridge.config.filesRecheckMs = [1, 4];
  oc.histories.set(turn.sessionKey, [
    connectRow({ __openclaw: { runId: 'previous' } }),
    connectRow(), connectRow(),
  ]);
  end();
  await done();
  assert.deepEqual(rows().map((row) => JSON.parse(row.card).kind), ['checklist', 'buttons']);
  await bridge.syncChat(chat);
  assert.equal(rows().length, 2);
});

test('unrelated tools, bad URLs, non-app chats, errors and stale or aborted runs cannot add sign-in buttons', async () => {
  const { chat, live, end, done, cards, rows, oc, bridge, turn } = await liveSignIn();
  live(connectRow({ toolName: 'exec' }));
  live(connectRow({ isError: true }));
  live(connectRow({ __openclaw: { runId: 'other' } }));
  for (const authorizationUrl of ['http://example.test', 'https://user@example.test', 'javascript:alert(1)', null]) {
    live(connectRow({ details: { mcpConnect: { serverName: 'pandadoc', authorizationUrl } } }));
  }
  end();
  await done();
  cards.attachMcpConnect({ ...chat, origin: 'telegram' }, 'r1', connectRow());
  oc.histories.set(turn.sessionKey, [connectRow()]);
  await bridge.syncChat(chat);
  assert.equal(rows().length, 0);
  const again = await liveSignIn();
  again.live(connectRow());
  again.end('aborted');
  await again.done();
  assert.equal(again.rows().length, 0);
});

test('PandaDoc expiry after a restart replaces the private link with a user-controlled request', async () => {
  const { live, end, done, rows, store, chat, bridge, cards } = await liveSignIn();
  live(connectRow());
  end();
  await done();
  const original = rows()[0];
  const id = JSON.parse(original.card).id;
  store.updateMessage(chat.id, original.id, { date: Math.floor(Date.now() / 1000) - 601 });
  const restarted = new Cards({ store, bridge });
  await done();
  const card = JSON.parse(rows()[0].card);
  assert.equal(card.id, id);
  assert.equal(card.options[0].id, 'connect-pandadoc');
  assert.doesNotMatch(JSON.stringify(card), /synthetic-state|https:/);
  assert.equal(restarted.lookup(id).state, 'open');
  restarted.attachMcpConnect(chat, 'r1', connectRow());
  assert.equal(rows().length, 1);
  assert.equal(cards.lookup(id).state, 'open');
  restarted.owner = OWNER_TG;
  const tg = await restarted.telegram({ payload: id + ':o0', senderId: OWNER_TG, authorized: true });
  assert.equal(tg.ok, false);
  const body = { action: 'option', option: 'connect-pandadoc', clientId: 'renew' };
  await assert.rejects(restarted.answer(chat.id, id, body, chat.user_id + 1), { status: 404 });
  const answer = await restarted.answer(chat.id, id, body, chat.user_id);
  assert.match(answer.message.text, /new PandaDoc sign-in link/);
  assert.doesNotMatch(JSON.stringify(answer), /synthetic-state/);
});

test('only a matching successful callback retires the PandaDoc link as connected', async () => {
  const { live, end, done, rows, cards, chat } = await liveSignIn();
  live(connectRow());
  end();
  await done();
  cards.finishPandaLink('other', true);
  assert.equal(JSON.parse(rows()[0].card).options[0].url, signIn);
  cards.finishPandaLink('synthetic-state', true);
  cards.finishPandaLink('synthetic-state', false);
  cards.attachMcpConnect(chat, 'r1', connectRow());
  assert.equal(rows().length, 1);
  const card = JSON.parse(rows()[0].card);
  assert.equal(card.state, 'done');
  assert.doesNotMatch(JSON.stringify(card), /synthetic-state|https:/);
  assert.equal(cards.lookup(card.id), null);
});
