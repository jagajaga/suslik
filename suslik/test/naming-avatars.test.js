// SPDX-License-Identifier: AGPL-3.0-only
import { test } from 'node:test';
import assert from 'node:assert/strict';
import crypto from 'node:crypto';
import fs from 'node:fs';
import os from 'node:os';
import path from 'node:path';
import sharp from 'sharp';
import { openDb, Store } from '../src/db.js';
import { Auth, totpAt, base32Decode } from '../src/auth.js';
import { Bridge } from '../src/bridge.js';
import { Files } from '../src/files.js';
import { loadConfig } from './test-config.js';
import { buildServer, buildInternalServer } from '../src/server.js';
import { Namer, isRealMessage, realTurns, readyToName, namingTranscript, parseNaming, ICON_SYSTEM } from '../src/naming.js';
import { Avatars, MAIN_ASSET } from '../src/avatars.js';
import { CATEGORY_COLORS, MAIN_LOOK } from '../src/chat-look.js';
import { FakeOpenClaw, row } from './fake-openclaw.js';

const settle = async (n = 30) => { for (let i = 0; i < n; i++) await new Promise((r) => setTimeout(r, 2)); };

// A flat icon on black, like the image model returns: an off-white square with a coral dot.
const ICON_PNG = await sharp({ create: { width: 256, height: 256, channels: 3, background: '#000000' } })
  .composite([{ input: Buffer.from('<svg width="256" height="256"><rect x="64" y="80" width="128" height="96" rx="12" fill="#F5F0E6"/><circle cx="128" cy="128" r="16" fill="#F08A6C"/></svg>'), left: 0, top: 0 }])
  .png().toBuffer();

/** Fake model APIs. `answers.naming` is the JSON the LLM returns; set `fail.anthropic` etc. to fail. */
function fakeAi () {
  const calls = [];
  const state = { naming: { title: 'Madrid trip', emoji: '✈️', category: 'travel' }, icon: 'a vintage tram', fail: {} };
  const respond = (status, body) => new Response(JSON.stringify(body), { status, headers: { 'content-type': 'application/json' } });
  const fetch = async (url, init) => {
    const body = JSON.parse(init.body);
    const kind = url.includes('anthropic') ? 'anthropic' : url.includes('images') ? 'image' : 'openai';
    calls.push({ kind, url, body, headers: init.headers });
    if (state.fail[kind]) return respond(500, { error: { message: 'boom' } });
    if (kind === 'image') return respond(200, { data: [{ b64_json: ICON_PNG.toString('base64') }], usage: { input_tokens: 150, output_tokens: 272 } });
    const isIcon = (body.system || body.messages?.[0]?.content) === ICON_SYSTEM;
    const text = JSON.stringify(isIcon ? { icon: state.icon } : state.naming);
    if (kind === 'anthropic') return respond(200, { content: [{ type: 'text', text }], usage: { input_tokens: 400, output_tokens: 30 } });
    return respond(200, { choices: [{ message: { content: text } }], usage: { prompt_tokens: 300, completion_tokens: 20 } });
  };
  return { fetch, calls, state, count: (kind) => calls.filter((c) => c.kind === kind).length };
}

function setup ({ env = {}, keys = true } = {}) {
  const avatarsDir = fs.mkdtempSync(path.join(os.tmpdir(), 'suslik-avatars-'));
  const config = loadConfig({ SUSLIK_PACE_MS: '0',
    SUSLIK_AVATARS_DIR: avatarsDir, SUSLIK_SECRET_KEY: crypto.randomBytes(32).toString('hex'),
    ...(keys ? { SUSLIK_ANTHROPIC_KEY: 'test-anthropic', SUSLIK_OPENAI_KEY: 'test-openai' } : {}),
    ...env,
  });
  const db = openDb(':memory:');
  const store = new Store(db);
  const oc = new FakeOpenClaw();
  const files = new Files({ db, uploadsDir: fs.mkdtempSync(path.join(os.tmpdir(), 'suslik-up-')), maxUploadBytes: 1e6, avatarsDir });
  const bridge = new Bridge({ store, oc, config, files });
  const ai = fakeAi();
  const logs = [];
  const log = (m) => logs.push(m);
  const namer = new Namer({ store, bridge, config, fetch: ai.fetch, log, debounceMs: 0 });
  const avatars = new Avatars({ store, files, bridge, namer, config, fetch: ai.fetch, log, mainAsset: path.join(avatarsDir, 'no-asset.webp') });
  const events = [];
  bridge.on('chat', (c) => events.push(c));
  return { config, db, store, oc, files, bridge, ai, logs, namer, avatars, events, avatarsDir };
}

/** An app chat with a question and a finished bot reply. */
async function chatWithReply (t, question = 'Plan my trip to Madrid in December', reply = 'Sure! Retiro, Malasaña…') {
  t.oc.connect();
  await settle();
  const chat = await t.bridge.createChat('');
  await t.bridge.sendText(chat.id, { clientId: 'c-' + Math.random(), text: question });
  chat.sessionKey = t.bridge.store.chatById(chat.id).session_key; // created with the first message
  t.oc.push('chat', { runId: 'r-' + Math.random(), sessionKey: chat.sessionKey, state: 'final', message: { role: 'assistant', content: [{ type: 'text', text: reply }] } });
  await settle();
  await t.namer.queue.idle;
  await settle();
  await t.avatars.queue.idle;
  return chat;
}

test('isRealMessage skips exec/system events and bot bookkeeping', () => {
  assert.equal(isRealMessage('user', 'Plan my trip'), true);
  assert.equal(isRealMessage('assistant', 'Here is a plan'), true);
  for (const t of ['Exec completed (calm-zep, code 0) :: ok', 'Exec failed (good-lob, signal SIGTERM)', 'System: restarted', '[cron daily] run', 'Learned: x', '💾 Learned: updated `x`', '<system-reminder>x</system-reminder>', '  ']) {
    assert.equal(isRealMessage('user', t), false, t);
  }
  assert.equal(isRealMessage('assistant', '💾 Learned: updated `gmail-bulk-triage`'), false);
  assert.equal(isRealMessage('assistant', 'NO_REPLY'), false);
  assert.equal(isRealMessage('system', 'hello'), false);
  const m = (role, text) => ({ role, text, attachments: '[]', streaming: 0 });
  const turns = realTurns([
    m('user', 'Exec completed (x, code 0) :: out'), m('assistant', 'Noted, just tail output.'),
    m('user', 'Разбери почту'), m('assistant', '💾 Learned: x'), m('assistant', 'Нашёл 14 писем'),
  ]);
  assert.deepEqual(turns.map((t) => t.text), ['Разбери почту', 'Нашёл 14 писем'], 'the reply to an exec event is not the topic either');
  assert.equal(readyToName(turns), true);
  assert.equal(readyToName(turns.slice(0, 1)), false, 'needs a bot reply');
  const long = Array.from({ length: 10 }, (_, i) => ({ role: i % 2 ? 'assistant' : 'user', text: 'x'.repeat(900) }));
  assert.ok(namingTranscript(long).length <= 2000);
  assert.equal(namingTranscript(long).split('\n').length, 6);
});

test('parseNaming validates the model answer', () => {
  assert.deepEqual(parseNaming('{"title":"Поездка в Мадрид.","emoji":"✈️","category":"travel"}'), { title: 'Поездка в Мадрид', emoji: '✈️', category: 'travel' });
  assert.deepEqual(parseNaming('```json\n{"title":"\\"Taxes\\"","emoji":"not emoji","category":"weird"}\n```'), { title: 'Taxes', emoji: '💬', category: 'other' });
  assert.throws(() => parseNaming('{"title":"","emoji":"x","category":"mail"}'));
  assert.throws(() => parseNaming('no json'));
});

test('naming: a chat with a question and a reply gets a title, emoji, category and a picture; apps hear about it', async () => {
  const t = setup();
  const chat = await chatWithReply(t);
  assert.equal(t.ai.count('anthropic'), 2, 'one naming call, one icon-subject call');
  const nameCall = t.ai.calls.find((c) => c.kind === 'anthropic');
  assert.equal(nameCall.body.model, 'claude-haiku-4-5');
  assert.equal(nameCall.headers['x-api-key'], 'test-anthropic');
  assert.match(nameCall.body.messages[0].content, /User: Plan my trip to Madrid in December\nAssistant: Sure! Retiro/);
  const view = t.bridge.listChats(1).find((c) => c.id === chat.id);
  assert.equal(view.title, 'Madrid trip');
  assert.equal(view.avatar.emoji, '✈️');
  assert.equal(view.avatar.category, 'travel');
  assert.equal(view.avatar.color, CATEGORY_COLORS.travel);
  assert.equal(view.avatar.version, 1);
  assert.ok(view.avatar.fileId);
  assert.ok(t.events.some((e) => e.id === chat.id && e.title === 'Madrid trip' && !e.avatar.fileId), 'name event first');
  assert.ok(t.events.some((e) => e.id === chat.id && e.avatar.fileId), 'then the picture event');
  // The image request uses the house style and the icon subject, never the chat text.
  const img = t.ai.calls.find((c) => c.kind === 'image');
  assert.equal(img.body.size, '1024x1024');
  assert.match(img.body.prompt, /The object: a vintage tram\./);
  assert.doesNotMatch(img.body.prompt, /December/);
  // The picture is a file of the chat owner, served by the files API.
  const f = t.files.owned(view.avatar.fileId, 1);
  assert.equal(f.origin, 'avatar');
  assert.equal(f.mime, 'image/webp');
  const meta = await sharp(t.files.absPath(f)).metadata();
  assert.deepEqual([meta.width, meta.height, meta.format], [512, 512, 'webp']);
  assert.throws(() => t.files.owned(view.avatar.fileId, 2), /not found/);
  // One log line per call with model and tokens, no content.
  assert.ok(t.logs.some((l) => /naming chat \d+ model=claude-haiku-4-5 in=400 out=30/.test(l)), t.logs.join('\n'));
  assert.ok(t.logs.some((l) => /avatar chat \d+ model=gpt-image-1-mini quality=low in=150 out=272 cost≈\$0\.0025/.test(l)), t.logs.join('\n'));
  assert.ok(!t.logs.some((l) => /Madrid|December|test-anthropic|test-openai/.test(l)), t.logs.join('\n'));
  // Named once: more messages do not rename or redraw.
  await t.bridge.sendText(chat.id, { clientId: 'more', text: 'And Toledo?' });
  await settle();
  await t.namer.queue.idle;
  assert.equal(t.ai.count('anthropic'), 2);
  assert.equal(t.ai.count('image'), 1);
});

test('naming waits for a real question: exec/system rows alone do not trigger it', async () => {
  const t = setup();
  t.oc.connect();
  await settle();
  const chat = t.store.createChat({ sessionKey: 'agent:main:main:thread:1:9', origin: 'telegram', title: 'Untitled' });
  t.store.addMessage(chat.id, { role: 'user', text: 'Exec completed (calm-zep, code 0) :: ok' });
  t.store.addMessage(chat.id, { role: 'assistant', text: 'Noted — just tail output.' });
  t.bridge.emitChat(t.store.chatById(chat.id));
  await settle();
  await t.namer.queue.idle;
  assert.equal(t.ai.count('anthropic'), 0);
  t.store.addMessage(chat.id, { role: 'user', text: 'Что с налоговой декларацией?' });
  t.store.addMessage(chat.id, { role: 'assistant', text: 'Срок подачи — 30 апреля.' });
  t.ai.state.naming = { title: 'Налоговая декларация', emoji: '🧾', category: 'finance' };
  t.bridge.emitChat(t.store.chatById(chat.id));
  await settle();
  await t.namer.queue.idle;
  assert.equal(t.ai.count('anthropic') >= 1, true);
  assert.doesNotMatch(t.ai.calls[0].body.messages[0].content, /Exec completed|tail output/);
  assert.equal(t.bridge.chatView(t.store.chatById(chat.id)).title, 'Налоговая декларация');
});

test('naming falls back to OpenAI, and when both fail keeps the title with the default emoji', async () => {
  const t = setup();
  t.ai.state.fail.anthropic = true;
  const chat = await chatWithReply(t);
  const call = t.ai.calls.find((c) => c.kind === 'openai');
  assert.equal(call.body.model, 'gpt-4o-mini');
  assert.equal(call.headers.authorization, 'Bearer test-openai');
  assert.equal(t.bridge.chatView(t.store.chatById(chat.id)).title, 'Madrid trip');

  const u = setup();
  u.ai.state.fail.anthropic = true;
  u.ai.state.fail.openai = true;
  const c2 = await chatWithReply(u, 'Help me with my rent contract');
  const v = u.bridge.chatView(u.store.chatById(c2.id));
  assert.equal(v.title, 'Help me with my rent contract', 'keeps the existing title');
  assert.equal(v.avatar.emoji, '💬');
  assert.equal(v.avatar.category, 'other');
  assert.equal(v.avatar.color, CATEGORY_COLORS.other);
  assert.equal(v.avatar.fileId, null, 'no meaningful title, no picture');
  assert.equal(u.ai.count('image'), 0);
  assert.equal(u.store.chatById(c2.id).naming_tries, 1);
});

test('a user rename locks the title, redraws the picture once; chat activity never redraws', async () => {
  const t = setup();
  const chat = await chatWithReply(t);
  const first = t.bridge.chatView(t.store.chatById(chat.id)).avatar;
  const oldFile = t.files.row(first.fileId);
  assert.equal(t.ai.count('image'), 1);

  const renamed = await t.bridge.updateChat(chat.id, { title: 'Portugal with friends' }, 1);
  assert.equal(renamed.title, 'Portugal with friends');
  await settle();
  await t.avatars.queue.idle;
  assert.equal(t.ai.count('image'), 2, 'redrawn for the new title');
  const after = t.bridge.chatView(t.store.chatById(chat.id));
  assert.equal(after.title, 'Portugal with friends', 'user title wins over the auto title');
  assert.equal(after.avatar.version, 2);
  assert.notEqual(after.avatar.fileId, first.fileId);
  assert.equal(t.files.row(first.fileId), undefined, 'old picture removed');
  assert.equal(fs.existsSync(path.join(t.avatarsDir, oldFile.rel_path)), false);
  assert.equal(t.namer.wants(t.store.chatById(chat.id)), false, 'locked: never auto-renamed');

  // Pin/archive/read and new messages: no new pictures.
  await t.bridge.updateChat(chat.id, { pinned: true }, 1);
  await t.bridge.sendText(chat.id, { clientId: 'x2', text: 'one more thing' });
  t.bridge.markRead(chat.id, 99, 1);
  await settle();
  await t.avatars.queue.idle;
  assert.equal(t.ai.count('image'), 2);

  // Clearing the title unlocks it: the auto title shows again.
  const cleared = await t.bridge.updateChat(chat.id, { title: '' }, 1);
  assert.equal(cleared.title, 'Madrid trip');
});

test('a chat created with a title is the user\'s name: no auto naming', async () => {
  const t = setup();
  t.oc.connect();
  await settle();
  const chat = await t.bridge.createChat('My own name');
  await t.bridge.sendText(chat.id, { clientId: 'a', text: 'hello there' });
  t.oc.push('chat', { runId: 'r1', sessionKey: chat.sessionKey, state: 'final', message: { role: 'assistant', content: [{ type: 'text', text: 'Hi!' }] } });
  await settle();
  await t.namer.queue.idle;
  await t.avatars.queue.idle;
  const anthropicNaming = t.ai.calls.filter((c) => c.kind === 'anthropic' && c.body.system !== ICON_SYSTEM);
  assert.equal(anthropicNaming.length, 0);
  const v = t.bridge.chatView(t.store.chatById(chat.id));
  assert.equal(v.title, 'My own name');
  assert.ok(v.avatar.fileId, 'a user title is meaningful: it gets a picture');
});

test('daily budgets: naming and pictures stop at the limit', async () => {
  const t = setup({ env: { SUSLIK_AVATARS_PER_DAY: '1', SUSLIK_NAMING_PER_DAY: '3' } });
  const chat = await chatWithReply(t);
  assert.equal(t.ai.count('image'), 1);
  await t.bridge.updateChat(chat.id, { title: 'Another title' }, 1);
  await settle();
  await t.avatars.queue.idle;
  assert.equal(t.ai.count('image'), 1, 'avatar budget used up');
  assert.ok(t.logs.some((l) => /budget of 1 pictures used up/.test(l)));
  await assert.rejects(t.avatars.regenerate(chat.id, 1), (e) => e.status === 429);

  // Naming: 3 calls used (name + 2 icons); the next chat is not named today.
  const before = t.ai.calls.length;
  const c2 = await chatWithReply(t, 'Gym plan please', 'Mon/Wed/Fri…');
  assert.equal(t.ai.calls.filter((c) => c.kind !== 'image').length, t.ai.calls.slice(0, before).filter((c) => c.kind !== 'image').length);
  assert.equal(t.store.chatById(c2.id).named_at, 0);
  assert.equal(t.store.chatById(c2.id).naming_tries, 0, 'budget waits are not failures');
  assert.equal(t.db.prepare("SELECT calls FROM ai_usage WHERE kind = 'naming'").get().calls, 3);
});

test('the main chat gets the shipped Суслик picture: never named, never drawn or redrawn', async () => {
  const t = setup();
  const asset = MAIN_ASSET;
  const avatars = new Avatars({ store: t.store, files: t.files, bridge: t.bridge, namer: t.namer, config: t.config, fetch: t.ai.fetch, mainAsset: asset });
  t.avatars.stop();
  t.oc.sessions = [{ key: 'agent:main:main', kind: 'direct', classification: 'main', channel: 'telegram', updatedAt: Date.now() }];
  t.oc.histories.set('agent:main:main', [row('user', 'Что у меня сегодня?', { id: 'u1' }), row('assistant', 'Две встречи', { id: 'a1' })]);
  t.oc.connect();
  await settle(60);
  await t.namer.queue.idle;
  await avatars.queue.idle;
  const main = t.store.chatByKey('agent:main:main');
  const v = t.bridge.chatView(main);
  assert.equal(v.title, 'Main');
  assert.equal(v.avatar.emoji, MAIN_LOOK.emoji);
  assert.equal(v.avatar.color, MAIN_LOOK.color);
  assert.ok(v.avatar.fileId);
  const f = t.files.owned(v.avatar.fileId, 1);
  assert.equal(f.mime, 'image/jpeg');
  assert.deepEqual(fs.readFileSync(t.files.absPath(f)), fs.readFileSync(MAIN_ASSET));
  assert.equal(t.ai.calls.length, 0, 'no model calls for the main chat');
  await assert.rejects(avatars.regenerate(main.id, 1), (e) => e.status === 409);
  assert.throws(() => avatars.useEmoji(main.id, 1, '🙂'), (e) => e.status === 409);
  t.bridge.emitChat(t.store.chatById(main.id));
  await settle();
  await avatars.queue.idle;
  assert.equal(t.bridge.chatView(t.store.chatById(main.id)).avatar.version, 1);
});

test('avatar endpoints are scoped to the signed-in account', async () => {
  const t = setup();
  const auth = new Auth({ db: t.db, config: t.config });
  const SECRET = Buffer.from('12345678901234567890');
  auth.setPassword('owner password 123');
  auth.setTotpSecret(SECRET);
  const app = buildServer({ config: t.config, auth, bridge: t.bridge, store: t.store, files: t.files, avatars: t.avatars });
  const chat = await chatWithReply(t);
  const ol = await app.inject({ method: 'POST', url: '/api/v1/auth/login', payload: { password: 'owner password 123', totp: totpAt(SECRET, Math.floor(Date.now() / 30_000)) } });
  const owner = { authorization: `Bearer ${ol.json().token}` };
  const tu = (await buildInternalServer({ auth, bridge: t.bridge }).inject({ method: 'POST', url: '/internal/test-users', payload: { name: 'ci' } })).json();
  const tl = await app.inject({ method: 'POST', url: '/api/v1/auth/login', payload: { password: tu.password, totp: totpAt(base32Decode(tu.totpSecret), Math.floor(Date.now() / 30_000)) } });
  const other = { authorization: `Bearer ${tl.json().token}` };

  const list = (await app.inject({ url: '/api/v1/chats', headers: owner })).json().chats;
  const fileId = list.find((c) => c.id === chat.id).avatar.fileId;
  assert.equal((await app.inject({ url: `/api/v1/files/${fileId}`, headers: owner })).headers['content-type'], 'image/webp');
  assert.equal((await app.inject({ url: `/api/v1/files/${fileId}`, headers: other })).statusCode, 404);

  for (const url of [`/api/v1/chats/${chat.id}/avatar/regenerate`, `/api/v1/chats/${chat.id}/avatar/emoji`]) {
    assert.equal((await app.inject({ method: 'POST', url, headers: other, payload: {} })).statusCode, 404, url);
    assert.equal((await app.inject({ method: 'POST', url, payload: {} })).statusCode, 401, url);
  }

  const bad = await app.inject({ method: 'POST', url: `/api/v1/chats/${chat.id}/avatar/emoji`, headers: owner, payload: { emoji: 'abc' } });
  assert.equal(bad.statusCode, 400);
  const e = await app.inject({ method: 'POST', url: `/api/v1/chats/${chat.id}/avatar/emoji`, headers: owner, payload: { emoji: '🏝️' } });
  assert.equal(e.statusCode, 200, e.body);
  assert.deepEqual({ ...e.json().avatar }, { emoji: '🏝️', category: 'travel', color: CATEGORY_COLORS.travel, fileId: null, version: 2 });
  assert.equal(t.files.row(fileId), undefined, 'picture removed');
  // Emoji mode: a rename does not draw a picture.
  await t.bridge.updateChat(chat.id, { title: 'Renamed' }, 1);
  await settle();
  await t.avatars.queue.idle;
  assert.equal(t.ai.count('image'), 1);

  const r = await app.inject({ method: 'POST', url: `/api/v1/chats/${chat.id}/avatar/regenerate`, headers: owner, payload: {} });
  assert.equal(r.statusCode, 200, r.body);
  await settle();
  await t.avatars.queue.idle;
  assert.equal(t.ai.count('image'), 2);
  const v = (await app.inject({ url: '/api/v1/chats', headers: owner })).json().chats.find((c) => c.id === chat.id);
  assert.ok(v.avatar.fileId);
  assert.equal(v.avatar.version, 3);
  assert.equal(v.avatar.emoji, '🏝️', 'custom emoji stays as the fallback');
  await app.close();
});

test('without keys nothing calls out and chats keep the default look', async () => {
  const t = setup({ keys: false });
  const chat = await chatWithReply(t);
  assert.equal(t.ai.calls.length, 0);
  const v = t.bridge.chatView(t.store.chatById(chat.id));
  assert.deepEqual({ ...v.avatar }, { emoji: '💬', category: 'other', color: CATEGORY_COLORS.other, fileId: null, version: 0 });
});

test('a key file that holds its env line, not a key, is no key: that provider is skipped, never sent', async () => {
  // An install wrote `NAME=value` (and `NAME=` for a key it did not have) into the key files; the server
  // sent that as the key (401 from both providers, the OpenAI header starting "Bearer OPENAI_A…").
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), 'suslik-keyfiles-'));
  const file = (name, text) => { fs.writeFileSync(path.join(dir, name), text); return path.join(dir, name); };
  const line = (variable, value = '') => `${variable}=${value}\n`;     // the secrets.env line of `variable`
  const t = setup({ keys: false, env: { SUSLIK_ANTHROPIC_KEY_FILE: file('anthropic.key', line('ANTHROPIC_API_KEY')),
    SUSLIK_OPENAI_KEY_FILE: file('openai.key', 'sk-proj-real\n') } });
  const chat = await chatWithReply(t);
  assert.equal(t.ai.count('anthropic'), 0, 'no Anthropic key: Anthropic is not tried');
  assert.ok(t.ai.calls.length > 0 && t.ai.calls.every((c) => c.headers.authorization === 'Bearer sk-proj-real'));
  assert.equal(t.bridge.chatView(t.store.chatById(chat.id)).title, 'Madrid trip');

  const u = setup({ keys: false, env: { SUSLIK_ANTHROPIC_KEY_FILE: file('a2.key', line('ANTHROPIC_API_KEY')),
    SUSLIK_OPENAI_KEY_FILE: file('o2.key', line('OPENAI_API_KEY', 'sk-proj-real')) } });
  assert.equal(u.config.ai.anthropicKey, '');
  assert.equal(u.config.ai.openaiKey, '');
  await chatWithReply(u);
  assert.equal(u.ai.calls.length, 0, 'nothing is sent with a placeholder');
});
