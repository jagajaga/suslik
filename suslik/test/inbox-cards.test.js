// SPDX-License-Identifier: AGPL-3.0-only

// A bot notification with an interactive card, and with its chat made at once (POST /internal/notify `card`,
// `chat.open`; docs/API.md "Bot notifications").
import { test } from 'node:test';
import assert from 'node:assert/strict';
import crypto from 'node:crypto';
import { openDb, Store } from '../src/db.js';
import { Auth } from '../src/auth.js';
import { Bridge } from '../src/bridge.js';
import { Inbox } from '../src/inbox.js';
import { Cards, normalizeCard } from '../src/cards.js';
import { oneEmoji } from '../src/naming.js';
import { TelegramMirror } from '../src/telegram-mirror.js';
import { buildServer, buildBotServer, buildInternalServer, botNotify } from '../src/server.js';
import { loadConfig } from './test-config.js';
import { FakeOpenClaw } from './fake-openclaw.js';

const OWNER_TG = '1';
const tick = () => new Promise((r) => setTimeout(r, 0));
const settle = async () => { for (let i = 0; i < 20; i++) await tick(); };

class FakeTelegram {
  constructor () { this.calls = []; this.nextThread = 700; this.nextMsg = 9000; }
  async call (method, params) {
    this.calls.push({ method, params });
    if (method === 'createForumTopic') return { message_thread_id: this.nextThread++, name: params.name };
    if (method === 'editForumTopic' || method === 'editMessageText') return true;
    return { message_id: this.nextMsg++ };
  }
}

const DIGEST = {
  kind: 'checklist', title: 'Архивировать?', submit: 'Архивировать',
  items: [
    { id: 'm1', label: 'Medium Daily Digest', detail: 'Stories picked for you', meta: '07:12', checked: true },
    { id: 'm2', label: 'Person B', detail: 'Re: deck and metrics', meta: '06:05' },
    { id: 'm3', label: 'LinkedIn', detail: 'You appeared in 14 searches', checked: true },
  ],
};

async function setup (ctx, { mirror: withMirror = false, connect = true } = {}) {
  const config = loadConfig({
    SUSLIK_PACE_MS: '0', SUSLIK_SECRET_KEY: crypto.randomBytes(32).toString('hex'), SUSLIK_BOT_TOKEN: 'x',
    ...(withMirror ? { SUSLIK_TELEGRAM_TOKEN: 'x', SUSLIK_TELEGRAM_CHAT_ID: OWNER_TG, SUSLIK_TELEGRAM_SETTLE_MS: '0', SUSLIK_TELEGRAM_RENAME_MS: '0' } : {}),
  });
  const db = openDb(':memory:');
  const store = new Store(db);
  const auth = new Auth({ db, config });
  const oc = new FakeOpenClaw();
  const bridge = new Bridge({ store, oc, config });
  const tg = new FakeTelegram();
  let mirror = null;
  if (withMirror) {
    mirror = new TelegramMirror({ store, api: tg, oc, config });
    mirror.cfg = { ...mirror.cfg, cardDelayMs: 0 };
    bridge.mirror = mirror;
  }
  const cards = new Cards({ store, bridge, ownerTelegramId: OWNER_TG });
  const inbox = new Inbox({ db, checkCard: normalizeCard, checkEmoji: oneEmoji });
  const app = buildServer({ config, auth, bridge, store, inbox });
  // What the devices hear, and whether the chat already existed when they heard it.
  const delivered = [];
  const deliver = async (userId, item) => {
    delivered.push({ userId, id: item.id, chatId: item.chatId, listed: item.chatId ? bridge.listChats(userId).some((c) => c.id === item.chatId) : false });
    return app.deliverInbox(userId, item);
  };
  const bot = buildBotServer({ inbox, token: 'bot-secret', deliver, bridge, cards });
  const notify = (userId, body) => botNotify({ inbox, bridge, deliver }, userId, body);
  const internal = buildInternalServer({ auth, bridge, db, inbox, notify });
  const chatEvents = [];
  bridge.on('chat', (c, userId) => chatEvents.push({ id: c.id, userId }));
  if (connect) oc.connect();
  await settle();
  const owner = { authorization: `Bearer ${auth.issueToken('Pixel').token}` };
  const guestId = auth.createTestUser('guest').id;
  const guest = { authorization: `Bearer ${auth.issueToken('guest phone', guestId).token}` };
  const done = async () => {
    for (let i = 0; i < 6; i++) {
      await settle();
      await new Promise((r) => setTimeout(r, 5));
      await mirror?.idle();
    }
  };
  ctx.after(async () => { await app.close(); await bot.close(); await internal.close(); });
  const post = (payload) => bot.inject({ method: 'POST', url: '/internal/notify', headers: { authorization: 'Bearer bot-secret' }, payload });
  return { config, db, store, auth, oc, bridge, tg, mirror, cards, inbox, app, bot, internal, delivered, chatEvents, owner, guest, guestId, done, post };
}

const sends = (oc) => oc.calls.filter((c) => c.method === 'chat.send');

test('notify with a card and chat.open: a real chat with the card, listed before the push, its id and session returned', async (ctx) => {
  const t = await setup(ctx);
  const r = await t.post({ title: 'Входящие: 3 новых письма', body: '**Person B** ждёт ответа про метрики.', kind: 'digest', card: DIGEST, chat: { open: true, title: 'Входящие · 2026-11-19', emoji: '📥' } });
  assert.equal(r.statusCode, 200, r.body);
  const res = r.json();
  assert.equal(res.created, true);
  assert.ok(res.chatId, 'the chat id comes back');
  assert.match(res.sessionKey, /^agent:main:dashboard:fake-/, 'a real OpenClaw session, made now (not a draft)');
  const created = t.oc.calls.filter((c) => c.method === 'sessions.create');
  assert.equal(created.length, 1);

  const chat = (await t.app.inject({ method: 'GET', url: '/api/v1/chats', headers: t.owner })).json().chats.find((c) => c.id === res.chatId);
  assert.ok(chat, 'in his chat list at once');
  assert.equal(chat.sessionKey, res.sessionKey);
  assert.equal(chat.title, 'Входящие · 2026-11-19');
  assert.equal(chat.avatar.emoji, '📥');
  assert.equal(chat.unreadCount, 1, 'new and unread: he has not seen it yet');
  assert.equal(chat.lastMessage.role, 'assistant');
  assert.match(chat.lastMessage.text, /Входящие: 3 новых письма[\s\S]*Person B/);
  const card = chat.lastMessage.card;
  assert.ok(card, 'the card is on the seeded message');
  assert.equal(card.kind, 'checklist');
  assert.equal(card.state, 'open');
  assert.deepEqual(card.items.map((i) => [i.id, i.checked]), [['m1', true], ['m2', false], ['m3', true]]);

  // Devices heard of the chat (event) and of the notification only once it was there; one push.
  assert.ok(t.chatEvents.some((e) => e.id === res.chatId && e.userId === 1));
  assert.deepEqual(t.delivered.map((d) => [d.userId, d.id, d.chatId, d.listed]), [[1, res.id, res.chatId, true]]);

  // The Inbox item opens that chat (no second one).
  const item = (await t.app.inject({ method: 'GET', url: `/api/v1/inbox/${res.id}`, headers: t.owner })).json();
  assert.equal(item.chatId, res.chatId);
  assert.equal(item.hasCard, true);
  const opened = (await t.app.inject({ method: 'POST', url: `/api/v1/inbox/${res.id}/open`, headers: t.owner })).json();
  assert.deepEqual(opened, { chatId: res.chatId });
  assert.equal(t.bridge.listChats(1).length, 1);

  // The same notification again (dedupeKey) is the same chat.
  const a = (await t.post({ title: 'x', dedupeKey: 'digest-2026-11-19', chat: { open: true } })).json();
  const b = (await t.post({ title: 'x', dedupeKey: 'digest-2026-11-19', chat: { open: true } })).json();
  assert.equal(b.created, false);
  assert.equal(b.chatId, a.chatId);
  assert.equal(t.bridge.listChats(1).length, 2);
});

test('the card answer in that chat goes to the bot of that session, with the notification and card as context', async (ctx) => {
  const t = await setup(ctx);
  const res = (await t.post({ title: 'Входящие: 3 новых письма', body: 'Сводка.', card: DIGEST, chat: { open: true } })).json();
  const cardId = t.bridge.listChats(1)[0].lastMessage.card.id;
  const ans = await t.app.inject({ method: 'POST', url: `/api/v1/chats/${res.chatId}/cards/${cardId}/answer`, headers: t.owner, payload: { clientId: 'a1', action: 'submit', selected: ['m1', 'm3'] } });
  assert.equal(ans.statusCode, 200, ans.body);
  assert.equal(ans.json().card.state, 'answered');
  assert.equal(ans.json().message.text, '✓ Архивировать 2 из 3');
  await t.done();
  const s = sends(t.oc);
  assert.equal(s.length, 1);
  assert.equal(s[0].params.sessionKey, res.sessionKey, 'the chat\'s own session (main agent), made when the chat was');
  const msg = s[0].params.message;
  assert.match(msg, /notification[\s\S]*Входящие: 3 новых письма[\s\S]*Сводка\./, 'the bot learns what he answers to');
  assert.match(msg, new RegExp(`card ${cardId}: checklist «Архивировать\\?»[\\s\\S]*- m2: Person B`), 'and what the card listed');
  assert.match(msg, /\[Suslik card answer\] ✓ Архивировать 2 из 3\n\{"card":"c_[0-9a-f]+","kind":"checklist"[^\n]*"selected":\["m1","m3"\]/);
  // Later messages are plain.
  await t.bridge.sendText(res.chatId, { clientId: 'q2', text: 'И Bryan тоже' }, 1);
  await t.done();
  assert.equal(sends(t.oc).at(-1).params.message, 'И Bryan тоже');

  // A follow-up card for that chat by its id (or session key) from the job.
  const f = await t.bot.inject({ method: 'POST', url: '/internal/cards', headers: { authorization: 'Bearer bot-secret' }, payload: { chatId: res.chatId, card: { kind: 'buttons', title: 'Ответить Bryan?', options: ['Да', 'Нет'] } } });
  assert.equal(f.statusCode, 200, f.body);
  assert.equal(t.db.prepare('SELECT chat_id FROM cards WHERE id = ?').get(f.json().id).chat_id, res.chatId);
});

test('with the Telegram mirror: the chat is its topic\'s session, the notification and its card are posted there', async (ctx) => {
  const t = await setup(ctx, { mirror: true });
  const res = (await t.post({ title: 'Входящие: 3 новых письма', body: 'Сводка.', card: DIGEST, chat: { open: true, title: 'Входящие · 19 ноября', emoji: '📥' } })).json();
  await t.done();
  const topic = t.tg.calls.find((c) => c.method === 'createForumTopic');
  assert.equal(topic.params.name, 'Входящие · 19 ноября');
  assert.equal(res.sessionKey, t.mirror.sessionKeyFor(700), 'two-way: the topic\'s own session');
  const posted = t.tg.calls.filter((c) => c.method === 'sendMessage' && c.params.message_thread_id === 700);
  assert.equal(posted.length, 2, 'the notification, then its card');
  assert.match(posted[0].params.text, /Входящие: 3 новых письма/);
  assert.match(posted[1].params.text, /Архивировать\?/);
  assert.ok(posted[1].params.reply_markup.inline_keyboard.length >= 4, 'with its buttons');
});

test('without chat.open the card waits for his tap: the seeded chat shows it, the answer reaches the bot', async (ctx) => {
  const t = await setup(ctx);
  const res = (await t.post({ title: 'Счёт за электричество', body: '42 €', card: { kind: 'buttons', title: 'Оплатить?', options: [{ id: 'pay', label: 'Оплатить' }, { id: 'later', label: 'Позже' }] } })).json();
  assert.equal(res.chatId, null, 'no chat yet');
  assert.equal(res.sessionKey, null);
  assert.equal(t.bridge.listChats(1).length, 0);
  assert.equal(t.oc.calls.filter((c) => c.method === 'sessions.create').length, 0);
  assert.equal(t.delivered.length, 1);
  const listed = (await t.app.inject({ method: 'GET', url: '/api/v1/inbox', headers: t.owner })).json().items[0];
  assert.equal(listed.hasCard, true);
  assert.equal(listed.chatId, null);

  const { chatId } = (await t.app.inject({ method: 'POST', url: `/api/v1/inbox/${res.id}/open`, headers: t.owner })).json();
  const chat = t.bridge.listChats(1).find((c) => c.id === chatId);
  assert.equal(chat.unreadCount, 0, 'he opened it himself');
  assert.equal(chat.lastMessage.card.kind, 'buttons');
  assert.equal(chat.title, 'Счёт за электричество');
  // Opening again: the same chat, one card.
  await t.app.inject({ method: 'POST', url: `/api/v1/inbox/${res.id}/open`, headers: t.owner });
  assert.equal(t.db.prepare('SELECT COUNT(*) AS n FROM cards').get().n, 1);

  const ans = await t.app.inject({ method: 'POST', url: `/api/v1/chats/${chatId}/cards/${chat.lastMessage.card.id}/answer`, headers: t.owner, payload: { clientId: 'a1', action: 'option', option: 'pay' } });
  assert.equal(ans.statusCode, 200, ans.body);
  await t.done();
  const s = sends(t.oc);
  assert.equal(s.length, 1, 'the answer is the chat\'s first message to the bot (its session made now)');
  assert.match(s[0].params.message, /Счёт за электричество[\s\S]*42 €[\s\S]*\[Suslik card answer\] Оплатить\n\{"card":"c_[0-9a-f]+","kind":"buttons"[^\n]*"option":"pay"/);
});

test('per account: a test account\'s notification chat is its own; the owner cannot open or answer it', async (ctx) => {
  const t = await setup(ctx);
  const r = await t.internal.inject({ method: 'POST', url: `/internal/test-users/${t.guestId}/notify`, payload: { title: 'Probe', body: 'test', card: DIGEST, chat: { open: true, title: 'Probe chat' } } });
  assert.equal(r.statusCode, 200, r.body);
  const { id, chatId } = r.json();
  assert.equal(t.store.chatById(chatId).user_id, t.guestId);
  assert.deepEqual(t.delivered.map((d) => d.userId), [t.guestId]);
  assert.ok(t.chatEvents.every((e) => e.userId === t.guestId), 'events only to that account');
  assert.equal(t.bridge.listChats(1).length, 0, 'not in the owner\'s list');
  assert.equal((await t.app.inject({ method: 'GET', url: '/api/v1/inbox', headers: t.owner })).json().items.length, 0);
  assert.equal((await t.app.inject({ method: 'POST', url: `/api/v1/inbox/${id}/open`, headers: t.owner })).statusCode, 404);
  const cardId = t.bridge.listChats(t.guestId)[0].lastMessage.card.id;
  const stolen = await t.app.inject({ method: 'POST', url: `/api/v1/chats/${chatId}/cards/${cardId}/answer`, headers: t.owner, payload: { clientId: 'x', action: 'submit', selected: [] } });
  assert.equal(stolen.statusCode, 404);
  assert.equal((await t.app.inject({ method: 'POST', url: `/api/v1/inbox/${id}/open`, headers: t.guest })).json().chatId, chatId);
  // Only test accounts, never the owner, through the internal route.
  assert.equal((await t.internal.inject({ method: 'POST', url: '/internal/test-users/1/notify', payload: { title: 'x' } })).statusCode, 404);
  // The account goes with its notifications and chats.
  const del = await t.internal.inject({ method: 'DELETE', url: `/internal/test-users/${t.guestId}` });
  assert.equal(del.statusCode, 200, del.body);
  assert.equal(t.db.prepare('SELECT COUNT(*) AS n FROM inbox WHERE user_id = ?').get(t.guestId).n, 0);
});

test('bad cards and chat requests are refused and leave nothing behind', async (ctx) => {
  const t = await setup(ctx);
  const bad = [
    [{ title: 'x', card: { kind: 'poll', title: 'x' } }, 400, /kind must be one of/],
    [{ title: 'x', card: { kind: 'checklist', title: 'x', items: [] } }, 400, /checklist needs 1-90 items/],
    [{ title: 'x', card: { kind: 'buttons', title: 'x', options: [{ id: 'a', label: 'A' }, { id: 'a', label: 'B' }] } }, 400, /used twice/],
    [{ title: 'x', card: 'archive?' }, 400, /card must be an object/],
    [{ title: 'x', target: 'suslik://chats', chat: { open: true } }, 400, /target/],
    [{ title: 'x', chat: { open: true, emoji: 'ab' } }, 400, /single emoji/],
    [{ title: 'x', chat: { open: true, title: 'y'.repeat(81) } }, 400, /too long/],
    [{ title: 'x', chat: { open: 'yes' } }, 400, /chat.open/],
    [{ title: 'x', chat: [] }, 400, /chat must be an object/],
    [{ title: '', card: DIGEST, chat: { open: true } }, 400, /title/],
  ];
  for (const [payload, status, re] of bad) {
    const r = await t.post(payload);
    assert.equal(r.statusCode, status, `${JSON.stringify(payload)} → ${r.body}`);
    assert.match(r.json().error, re);
  }
  const big = await t.post({ title: 'x', body: 'я'.repeat(20_001) });
  assert.equal(big.statusCode, 413);
  assert.equal(t.db.prepare('SELECT COUNT(*) AS n FROM inbox').get().n, 0);
  assert.equal(t.store.chats().length, 0);
  assert.equal(t.delivered.length, 0);
  // A full card with a long body fits the listener (the rest of it keeps 64 KB).
  const full = await t.post({ title: 'x', body: 'я'.repeat(20_000), card: { kind: 'checklist', title: 'x', items: Array.from({ length: 90 }, (_, i) => ({ id: `m${i}`, label: 'л'.repeat(120), detail: 'д'.repeat(200), meta: '07:00' })) }, chat: { open: true } });
  assert.equal(full.statusCode, 200, full.body);
  // A server without cards refuses a card rather than dropping it.
  const plain = new Inbox({ db: openDb(':memory:') });
  assert.throws(() => plain.create(1, { title: 'x', card: DIGEST }), (e) => e.status === 501);
});

test('notifications share the inbox rate limit; chat.open makes no chat for a refused one', async (ctx) => {
  const t = await setup(ctx);
  t.inbox.limits = { minute: 2, hour: 40 };
  for (let i = 0; i < 2; i++) assert.equal((await t.post({ title: `n${i}`, chat: { open: true } })).statusCode, 200);
  const r = await t.post({ title: 'n3', card: DIGEST, chat: { open: true } });
  assert.equal(r.statusCode, 429);
  assert.equal(t.store.chats().length, 2);
});

test('the bot away: the chat is made and listed now, its session comes with his first message; follow-ups by chat id', async (ctx) => {
  const t = await setup(ctx, { connect: false });
  const res = (await t.post({ title: 'Входящие', card: DIGEST, chat: { open: true } })).json();
  assert.ok(res.chatId);
  assert.match(res.sessionKey, /^draft:/);
  assert.equal(t.bridge.listChats(1).length, 1);
  const f = await t.bot.inject({ method: 'POST', url: '/internal/cards', headers: { authorization: 'Bearer bot-secret' }, payload: { chatId: res.chatId, card: { kind: 'confirm', title: 'Готово?' } } });
  assert.equal(f.statusCode, 200, f.body);
  t.oc.connect();
  await settle();
  const cardId = t.bridge.listChats(1)[0].lastMessage.card?.id || t.db.prepare('SELECT id FROM cards WHERE chat_id = ? ORDER BY rowid LIMIT 1').get(res.chatId).id;
  const ans = await t.app.inject({ method: 'POST', url: `/api/v1/chats/${res.chatId}/cards/${cardId}/answer`, headers: t.owner, payload: { clientId: 'a1', action: 'submit', selected: ['m2'] } });
  assert.equal(ans.statusCode, 200, ans.body);
  await t.done();
  assert.ok(!t.store.chatById(res.chatId).session_key.startsWith('draft:'), 'its session now');
  assert.match(sends(t.oc)[0].params.message, /\[Suslik card answer\] ✓ Архивировать 1 из 3/);
});
