// SPDX-License-Identifier: AGPL-3.0-only

// "Make it a new thread" (src/new-thread.js): the bot's suslik_new_chat tool on the bot listener, and "Continue in new
// chat" on a message in the apps.
import { test } from 'node:test';
import assert from 'node:assert/strict';
import crypto from 'node:crypto';
import fs from 'node:fs';
import os from 'node:os';
import path from 'node:path';
import { openDb, Store } from '../src/db.js';
import { Bridge } from '../src/bridge.js';
import { Folders } from '../src/folders.js';
import { Auth, totpAt } from '../src/auth.js';
import { buildServer, buildBotServer } from '../src/server.js';
import { NewThread } from '../src/new-thread.js';
import { buildContinueContext, cleanTitle, continuedInLine, parseContinueDigest } from '../src/chat-merge.js';
import { loadConfig } from './test-config.js';
import { FakeOpenClaw } from './fake-openclaw.js';

const SECRET = Buffer.from('12345678901234567890');
const BOT = { authorization: 'Bearer bot-secret' };
const tick = () => new Promise((r) => setTimeout(r, 0));
const settle = async () => { for (let i = 0; i < 20; i++) await tick(); };

async function setup ({ digest = null, noModel = false } = {}) {
  const store = new Store(openDb(':memory:'));
  const oc = new FakeOpenClaw();
  oc.cronJobs = [];
  const config = loadConfig({ SUSLIK_PACE_MS: '0', SUSLIK_SECRET_KEY: crypto.randomBytes(32).toString('hex') });
  const bridge = new Bridge({ store, oc, config });
  const asked = [];
  const ask = noModel ? null : async (system, text, schema, opts) => {
    asked.push({ system, text, purpose: opts.purpose });
    return JSON.stringify(digest ? digest(text) : { title: 'Golvik hotel', summary: 'Choosing a hotel in Golvik near the harbour for 3–6 March.', decisions: ['Budget up to 2 000 NOK a night'], open: ['Nordlys or Fjord Lodge?'] });
  };
  const folders = new Folders({ store, bridge, ask: async () => '{}' });
  const newThread = new NewThread({ store, bridge, folders, config, ask, ...(noModel ? { config: { ai: {} } } : {}) });
  const auth = new Auth({ db: store.db, config });
  auth.setPassword('owner password 123');
  auth.setTotpSecret(SECRET);
  const app = buildServer({ config, auth, bridge, store, folders, newThread });
  const bot = buildBotServer({ inbox: null, token: 'bot-secret', deliver: async () => {}, bridge, newThread });
  oc.connect();
  await settle();
  const login = await app.inject({ method: 'POST', url: '/api/v1/auth/login', payload: { password: 'owner password 123', totp: totpAt(SECRET, Math.floor(Date.now() / 30_000)), deviceName: 'phone' } });
  assert.equal(login.statusCode, 200, login.body);
  const h = { authorization: `Bearer ${login.json().token}` };
  const folder = folders.create(1, { title: 'Travel', emoji: '✈️' });
  return { store, oc, bridge, folders, newThread, app, bot, h, asked, folder };
}

/** A chat with a session (as after its first message) and these turns. */
async function chat (s, title, lines, { userId = 1, folder = true } = {}) {
  const c = await s.bridge.createChat(title, userId);
  const key = `agent:main:main:thread:42:${100 + c.id}`;
  s.store.updateChat(c.id, { session_key: key, session_id: `sid-${c.id}` });
  const ids = lines.map(([role, text]) => s.store.addMessage(c.id, { role, text }).id);
  if (folder) s.folders.addChat(userId, s.folder.id, c.id, { emit: false });
  return { id: c.id, key, ids };
}

const TRIP = [
  ['user', 'Plan the Golvik trip 3–6 March'],
  ['assistant', 'Flights: Skyway 9:40 from Oslo.'],
  ['user', 'Now the hotel: near the harbour, up to 2000 a night'],
  ['assistant', 'Hotel Nordlys or Fjord Lodge.'],
  ['user', 'make it a new thread, just the hotel part'],
];

// ---------------------------------------------------------------- pure parts

test('the digest message links back, names the part, and the bot gets the same as context', () => {
  const msgs = [{ role: 'user', text: 'hotel?', attachments: '[{"name":"map.pdf"}]', date: 1 }];
  const { message, prompt } = buildContinueContext({ source: { id: 7, title: 'Golvik [trip]' }, messages: msgs, digest: { summary: 'Hotel.', decisions: ['Budget 2000.', 'Nordlys or Fjord Lodge.'], open: ['Which one?'] }, part: 'the hotel' });
  assert.match(message, /^Continued from \*\*\[Golvik trip\]\(suslik:\/\/chat\/7\)\*\* · the hotel/);
  assert.match(message, /Decided: Budget 2000; Nordlys or Fjord Lodge\n/);
  assert.match(message, /Open: Which one\?/);
  assert.match(message, /Files: map\.pdf/);
  assert.match(prompt, /one part of his chat "Golvik \[trip\]" \(chat 7/);
  assert.match(prompt, /Part: the hotel\nSummary: Hotel\.\nDecided:\n- Budget 2000\n- Nordlys or Fjord Lodge\nOpen:\n- Which one\?\nFiles: map\.pdf$/);
  const ru = buildContinueContext({ source: { id: 7, title: 'Голвик' }, messages: msgs, digest: null, lang: 'ru' });
  assert.match(ru.message, /^Продолжение чата \*\*\[Голвик\]/);
  assert.match(ru.message, /Продолжайте здесь\.$/);
  assert.equal(continuedInLine({ id: 9, title: 'Golvik hotel' }), '→ Continued in [Golvik hotel](suslik://chat/9)');
  assert.equal(continuedInLine({ id: 9, title: 'Отель' }, 'ru'), '→ Продолжение в [Отель](suslik://chat/9)');
});

test('names are one clean line; a digest without a summary is no digest', () => {
  assert.equal(cleanTitle('  "Golvik hotel 🏨."  '), 'Golvik hotel');
  assert.equal(cleanTitle('x'.repeat(80)).length, 64);
  assert.equal(cleanTitle('the flight part: Oslo → Golvik, Friday 3 March morning, Skyway preferred', 40), 'the flight part: Oslo → Golvik, Friday…');
  const long = buildContinueContext({ source: { id: 1, title: 'T' }, messages: [{ role: 'user', text: 'q', date: 1 }], digest: null, part: 'the flight part: Oslo → Golvik, Friday 3 March morning, Skyway preferred; open question: which departure' });
  assert.match(long.message, /· the flight part: Oslo → Golvik, Friday 3 March morning…\n/);
  assert.match(long.prompt, /Part: the flight part: .*which departure\n/);
  assert.equal(parseContinueDigest('{"title":"T","summary":"","decisions":[],"open":[]}'), null);
  const d = parseContinueDigest('```json\n{"title":"T 🏨","summary":"S","decisions":["1","2","3","4","5","6","7"],"open":["a","b","c","d","e","f"]}\n```');
  assert.equal(d.title, 'T');
  assert.equal(d.decisions.length, 5); // parseDigest's own cap
  assert.equal(d.open.length, 4);
});

// ---------------------------------------------------------------- the bot's tool

test('bot: the chat of the calling session continues in a new chat with a digest, in its folder, linked both ways', async () => {
  const s = await setup();
  const src = await chat(s, 'Golvik trip', TRIP);
  const r = await s.bot.inject({ method: 'POST', url: '/internal/chats/continue', headers: BOT, payload: { sessionKey: src.key, toolCallId: 'call-1', part: 'the hotel', lang: 'en' } });
  assert.equal(r.statusCode, 200, r.body);
  const j = r.json();
  assert.equal(j.sourceChatId, src.id);
  assert.equal(j.chat.title, 'Golvik hotel');
  assert.deepEqual(j.chat.sourceChatIds, [src.id]);
  assert.deepEqual(j.automations, []);
  // The digest model read the chat and the part.
  assert.equal(s.asked.length, 1);
  assert.match(s.asked[0].text, /^Chat "Golvik trip"\nPART: the hotel\n/);
  assert.match(s.asked[0].text, /Owner: Now the hotel/);
  // The new chat: its first (bot) message is the digest, and it is in the source's folder.
  const msgs = s.store.messagesBefore(j.chat.id, 0, 10);
  assert.equal(msgs.length, 1);
  assert.equal(msgs[0].role, 'assistant');
  assert.match(msgs[0].text, new RegExp(`^Continued from \\*\\*\\[Golvik trip\\]\\(suslik://chat/${src.id}\\)\\*\\* · the hotel`));
  assert.match(msgs[0].text, /Open: Nordlys or Fjord Lodge\?/);
  assert.deepEqual(s.folders.members(s.folder.id), [src.id, j.chat.id]);
  const row = s.store.chatById(j.chat.id);
  assert.match(row.meeting_context, /Part: the hotel\nSummary: Choosing a hotel/);
  assert.equal(row.title_locked, 1);
  // The source got the pointer.
  const last = s.store.lastMessage(src.id);
  assert.equal(last.text, `→ Continued in [Golvik hotel](suslik://chat/${j.chat.id})`);
  // The same tool call again: the same chat, nothing new.
  const again = await s.bot.inject({ method: 'POST', url: '/internal/chats/continue', headers: BOT, payload: { sessionKey: src.key, toolCallId: 'call-1' } });
  assert.equal(again.json().chat.id, j.chat.id);
  assert.equal(again.json().reused, true);
  assert.equal(s.asked.length, 1);
});

test('bot: the digest reaches the bot ahead of the first message in the new chat', async () => {
  const s = await setup();
  const src = await chat(s, 'Golvik trip', TRIP);
  const j = (await s.bot.inject({ method: 'POST', url: '/internal/chats/continue', headers: BOT, payload: { sessionKey: src.key, toolCallId: 'c' } })).json();
  const sent = await s.app.inject({ method: 'POST', url: `/api/v1/chats/${j.chat.id}/messages`, headers: s.h, payload: { clientId: 'm1', text: 'Book the Nordlys' } });
  assert.equal(sent.statusCode, 200, sent.body);
  await settle();
  const send = s.oc.calls.find((c) => c.method === 'chat.send');
  assert.ok(send, 'sent to the bot');
  assert.match(send.params.message, /Summary: Choosing a hotel in Golvik/);
  assert.match(send.params.message, /Book the Nordlys/);
  assert.equal(s.store.chatById(j.chat.id).meeting_context, '');
});

test('bot: a session that is no Suslik chat, or no token, is refused', async () => {
  const s = await setup();
  const r = await s.bot.inject({ method: 'POST', url: '/internal/chats/continue', headers: BOT, payload: { sessionKey: 'agent:main:cron:abc' } });
  assert.equal(r.statusCode, 404);
  const d = await s.bot.inject({ method: 'POST', url: '/internal/chats/continue', headers: BOT, payload: { sessionKey: 'draft:x' } });
  assert.equal(d.statusCode, 404);
  const src = await chat(s, 'Golvik trip', TRIP);
  const n = await s.bot.inject({ method: 'POST', url: '/internal/chats/continue', payload: { sessionKey: src.key } });
  assert.equal(n.statusCode, 401);
});

test('bot: a chat of another account continues for that account, in its own folders only', async () => {
  const s = await setup();
  const src = await chat(s, 'Test trip', TRIP, { userId: 2, folder: false });
  const j = (await s.bot.inject({ method: 'POST', url: '/internal/chats/continue', headers: BOT, payload: { sessionKey: src.key, toolCallId: 't' } })).json();
  assert.equal(s.store.chatById(j.chat.id).user_id, 2);
  assert.deepEqual(s.folders.members(s.folder.id), []);
});

// ---------------------------------------------------------------- automations

test('automations bound to the source are listed, and move only after the owner answered', async () => {
  const s = await setup();
  const src = await chat(s, 'Golvik trip', TRIP);
  s.oc.cronJobs = [
    { id: 'j1', name: 'Hotel price check', enabled: true, sessionTarget: `session:${src.key}` },
    { id: 'j2', name: 'Daily digest', enabled: true, sessionKey: src.key },
    { id: 'j3', name: 'Elsewhere', enabled: true, sessionTarget: 'session:agent:main:other' },
  ];
  const j = (await s.bot.inject({ method: 'POST', url: '/internal/chats/continue', headers: BOT, payload: { sessionKey: src.key, toolCallId: 'a' } })).json();
  assert.deepEqual(j.automations, [{ id: 'j1', name: 'Hotel price check', movable: true }, { id: 'j2', name: 'Daily digest', movable: false }]);
  assert.equal(s.oc.cronJobs[0].sessionTarget, `session:${src.key}`, 'never moved by itself');
  const move = { method: 'POST', url: '/internal/chats/continue/automations', headers: BOT, payload: { sessionKey: src.key, chatId: j.chat.id, jobIds: ['j1'] } };
  // The bot has not asked yet: no owner message since the new chat was made.
  const early = await s.bot.inject(move);
  assert.equal(early.statusCode, 409, early.body);
  assert.match(early.json().error, /Ask the owner/);
  assert.equal(s.oc.cronJobs[0].sessionTarget, `session:${src.key}`);
  s.store.addMessage(src.id, { role: 'user', text: 'yes, move it' });
  // One that cannot move is refused as a whole.
  const fixed = await s.bot.inject({ ...move, payload: { ...move.payload, jobIds: ['j1', 'j2'] } });
  assert.equal(fixed.statusCode, 409);
  assert.equal(s.oc.cronJobs[0].sessionTarget, `session:${src.key}`);
  const ok = await s.bot.inject(move);
  assert.equal(ok.statusCode, 200, ok.body);
  const newKey = s.store.chatById(j.chat.id).session_key;
  assert.ok(!newKey.startsWith('draft:'), 'the new chat got its session to be a target');
  assert.equal(s.oc.cronJobs[0].sessionTarget, `session:${newKey}`);
  assert.deepEqual(ok.json().moved, [{ id: 'j1', name: 'Hotel price check' }]);
  assert.deepEqual(ok.json().automations.map((x) => x.id), ['j2']);
  // A chat not continued from this one is not a target.
  const other = await chat(s, 'Other', [['user', 'hi']]);
  const bad = await s.bot.inject({ ...move, payload: { ...move.payload, chatId: other.id } });
  assert.equal(bad.statusCode, 404);
});

// ---------------------------------------------------------------- the apps

test('app: Continue in new chat on a message digests that message and what follows', async () => {
  const s = await setup();
  const src = await chat(s, 'Golvik trip', TRIP);
  const r = await s.app.inject({ method: 'POST', url: `/api/v1/chats/${src.id}/continue`, headers: s.h, payload: { fromMessageId: src.ids[2], lang: 'en', clientKey: 'tap-1' } });
  assert.equal(r.statusCode, 200, r.body);
  const input = s.asked[0].text;
  assert.doesNotMatch(input, /Plan the Golvik trip/);
  assert.doesNotMatch(input, /PART:/);
  assert.match(input, /^Chat "Golvik trip"\nOwner: Now the hotel/);
  assert.equal(r.json().chat.title, 'Golvik hotel');
  // Repeated tap: the same chat.
  const again = await s.app.inject({ method: 'POST', url: `/api/v1/chats/${src.id}/continue`, headers: s.h, payload: { fromMessageId: src.ids[2], clientKey: 'tap-1' } });
  assert.equal(again.json().chat.id, r.json().chat.id);
  // Lists show both chats; the source ends with the pointer.
  const list = (await s.app.inject({ method: 'GET', url: '/api/v1/chats', headers: s.h })).json().chats;
  assert.ok(list.some((c) => c.id === r.json().chat.id));
  assert.match(list.find((c) => c.id === src.id).lastMessage.text, /^→ Continued in \[Golvik hotel\]/);
});

test('app: unknown messages, other accounts and empty chats are refused', async () => {
  const s = await setup();
  const src = await chat(s, 'Golvik trip', TRIP);
  assert.equal((await s.app.inject({ method: 'POST', url: `/api/v1/chats/${src.id}/continue`, headers: s.h, payload: { fromMessageId: 99999 } })).statusCode, 404);
  const theirs = await chat(s, 'Theirs', TRIP, { userId: 2, folder: false });
  assert.equal((await s.app.inject({ method: 'POST', url: `/api/v1/chats/${theirs.id}/continue`, headers: s.h, payload: {} })).statusCode, 404);
  const empty = await chat(s, 'Empty', []);
  assert.equal((await s.app.inject({ method: 'POST', url: `/api/v1/chats/${empty.id}/continue`, headers: s.h, payload: {} })).statusCode, 409);
});

test('without the model the digest is his own questions and the chat is named after the part or the source', async () => {
  const s = await setup({ noModel: true });
  const src = await chat(s, 'Golvik trip', TRIP);
  const j = (await s.bot.inject({ method: 'POST', url: '/internal/chats/continue', headers: BOT, payload: { sessionKey: src.key, part: 'the hotel' } })).json();
  assert.equal(j.chat.title, 'the hotel');
  const first = s.store.messagesBefore(j.chat.id, 0, 1)[0].text;
  assert.match(first, /Plan the Golvik trip 3–6 March/);
  // The request to move it is not what is open.
  assert.match(first, /Open: Now the hotel: near the harbour/);
  assert.doesNotMatch(first, /make it a new thread/);
  const k = (await s.app.inject({ method: 'POST', url: `/api/v1/chats/${src.id}/continue`, headers: s.h, payload: {} })).json();
  assert.equal(k.chat.title, 'Golvik trip');
  // The bot's own name wins over everything.
  const t = (await s.bot.inject({ method: 'POST', url: '/internal/chats/continue', headers: BOT, payload: { sessionKey: src.key, title: 'Hotel 🏨 shortlist' } })).json();
  assert.equal(t.chat.title, 'Hotel shortlist');
});

// ---------------------------------------------------------------- the plugin's tool (openclaw-plugin/suslik-cards)

/** The plugin loaded with a stand-in for OpenClaw's SDK, pointed at this test's bot listener: its tools by name. */
async function pluginTools (port) {
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), 'suslik-plugin-nt-'));
  const sdk = path.join(dir, 'node_modules', 'openclaw');
  fs.mkdirSync(sdk, { recursive: true });
  fs.writeFileSync(path.join(sdk, 'package.json'), JSON.stringify({ name: 'openclaw', type: 'module', exports: { './plugin-sdk/plugin-entry': './plugin-entry.js' } }));
  fs.writeFileSync(path.join(sdk, 'plugin-entry.js'), 'export const definePluginEntry = (e) => e;\n');
  fs.copyFileSync(new URL('../openclaw-plugin/suslik-cards/index.js', import.meta.url), path.join(dir, 'index.js'));
  fs.writeFileSync(path.join(dir, 'package.json'), JSON.stringify({ type: 'module' }));
  fs.writeFileSync(path.join(dir, 'token'), 'bot-secret');
  process.env.SUSLIK_CARDS_URL = `http://127.0.0.1:${port}`;
  process.env.SUSLIK_NOTIFY_TOKEN_FILE = path.join(dir, 'token');
  const entry = (await import(path.join(dir, 'index.js'))).default;
  const tools = {};
  entry.register({ registerTool (factory, { name }) { tools[name] = factory; }, registerInteractiveHandler () {}, on () {} });
  return tools;
}

test('plugin: suslik_new_chat acts on the calling session, says what to reply, and asks before moving automations', async () => {
  const s = await setup();
  const src = await chat(s, 'Golvik trip', TRIP);
  s.oc.cronJobs = [{ id: 'j1', name: 'Hotel price check', enabled: true, sessionTarget: `session:${src.key}` }];
  await s.bot.listen({ port: 0, host: '127.0.0.1' });
  try {
    const tools = await pluginTools(s.bot.server.address().port);
    const tool = tools.suslik_new_chat({ sessionKey: src.key });
    assert.equal(tool.name, 'suslik_new_chat');
    const r = await tool.execute('call-9', { part: 'the hotel', lang: 'en' });
    assert.equal(r.details.ok, true);
    const id = r.details.chatId;
    assert.equal(s.store.chatById(id).source_chat_ids, JSON.stringify([src.id]));
    assert.match(r.content[0].text, new RegExp(`Reply in one short sentence with the link \\[Golvik hotel\\]\\(suslik://chat/${id}\\)`));
    assert.match(r.content[0].text, /“Hotel price check” \(id j1\)\. Ask the owner whether to move them/);
    // Code mode hands the model only `details`: the link, the name, the automations and what to do are there.
    assert.equal(r.details.link, `suslik://chat/${id}`);
    assert.equal(r.details.title, 'Golvik hotel');
    assert.deepEqual(r.details.automations, [{ id: 'j1', name: 'Hotel price check', movable: true }]);
    assert.equal(r.details.next, r.content[0].text);
    const early = await tool.execute('call-10', { moveAutomations: { chatId: id, jobIds: ['j1'] } });
    assert.equal(early.details.ok, false);
    assert.match(early.content[0].text, /^Not moved: Ask the owner first/);
    s.store.addMessage(src.id, { role: 'user', text: 'yes' });
    const moved = await tool.execute('call-11', { moveAutomations: { chatId: id, jobIds: ['j1'] } });
    assert.equal(moved.details.ok, true);
    assert.match(moved.content[0].text, /^Moved “Hotel price check” to the new chat/);
    // Another session's call never reaches this chat.
    const stranger = await tools.suslik_new_chat({ sessionKey: 'agent:main:cron:x' }).execute('call-12', {});
    assert.equal(stranger.details.ok, false);
    assert.match(stranger.content[0].text, /^No new chat: This conversation is not a Suslik chat/);
  } finally {
    await s.bot.close();
  }
});

test('the digest goes through the namer (Claude, then its fallback) when there is one', async () => {
  const s = await setup({ noModel: true });
  const calls = [];
  const namer = { enabled: true, name: async (text, chatId, opts) => { calls.push({ text, opts }); return opts.parse(JSON.stringify({ title: 'Hotel shortlist', summary: 'Two hotels left.', decisions: [], open: ['Which one?'] })); } };
  const nt = new NewThread({ store: s.store, bridge: s.bridge, folders: s.folders, namer, config: { ai: {} } });
  const src = await chat(s, 'Golvik trip', TRIP);
  const r = await nt.start(1, src.id, { part: 'the hotel' });
  assert.equal(r.chat.title, 'Hotel shortlist');
  assert.equal(calls.length, 1);
  assert.equal(calls[0].opts.system.startsWith('You write the opening digest'), true);
  assert.equal(calls[0].opts.tag, 'data');
  assert.equal(calls[0].opts.userId, 1);
  assert.match(calls[0].text, /PART: the hotel/);
});
