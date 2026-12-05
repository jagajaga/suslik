// SPDX-License-Identifier: AGPL-3.0-only

// Files the bot produces in an app chat: OpenClaw 2026.10.9 takes a reply's MEDIA: line out of its text and
// keeps the file as managed media, attached as a structured block (shape captured from a real reply:
// chat 182 message 15, text replaced). Suslik shows it as an attachment, fetches it once from OpenClaw,
// and copies it to the chat's Telegram topic once.
import { test } from 'node:test';
import assert from 'node:assert/strict';
import crypto from 'node:crypto';
import fs from 'node:fs';
import os from 'node:os';
import path from 'node:path';
import { openDb, Store } from '../src/db.js';
import { Auth, totpAt } from '../src/auth.js';
import { Bridge, rowAttachments } from '../src/bridge.js';
import { Files, managedRef } from '../src/files.js';
import { buildServer, buildInternalServer } from '../src/server.js';
import { loadConfig } from './test-config.js';
import { TelegramMirror } from '../src/telegram-mirror.js';
import { FakeOpenClaw, row } from './fake-openclaw.js';
import { until } from './wait.js';

const SECRET = Buffer.from('12345678901234567890');
const tick = () => new Promise((r) => setTimeout(r, 0));
const settle = async () => { for (let i = 0; i < 20; i++) await tick(); };

const UUID = 'eea147c9-ad1d-44a3-b184-0346d9a2130d';
const SK = 'agent:main:suslik:meeting:2000000182';
const urlOf = (id, sk = SK) => `/api/chat/media/outgoing/${encodeURIComponent(sk)}/${id}/full`;

/** A managed attachment block as chat.history / session.message show it. */
function attachment (id, { label = 'plan.pdf', mimeType = 'application/pdf', kind = 'document', sizeBytes, sk = SK } = {}) {
  return { type: 'attachment', attachment: { artifactId: `artifact_managed_media_${id}`, url: urlOf(id, sk), kind, label, mimeType, ...(sizeBytes ? { sizeBytes } : {}) } };
}

/** The bot's final reply row: its text no longer has the MEDIA: line, the file is a block. */
function replyWithFiles (text, blocks, { id = 'oc-a1', runId = 'c1' } = {}) {
  return {
    role: 'assistant', content: [{ type: 'text', text }, ...blocks], timestamp: Date.now(), stopReason: 'stop',
    __openclaw: { id, runId },
  };
}

class FakeTelegram {
  constructor () { this.calls = []; this.nextThread = 500; this.nextMsg = 9000; }
  async call (method, params, file = null) {
    this.calls.push({ method, params, file });
    if (method === 'createForumTopic') return { message_thread_id: this.nextThread++, name: params.name };
    if (method === 'editForumTopic') return true;
    return { message_id: this.nextMsg++ };
  }
  sent (thread) { return this.calls.filter((c) => c.method.startsWith('send') && (thread == null || c.params.message_thread_id === thread)); }
}

/** OpenClaw's media route: the bytes per attachment id; counts fetches; 404 for unknown ids. */
function fakeMediaRoute (bodies) {
  const fetches = [];
  const fetchManaged = async (p) => {
    fetches.push(p);
    await new Promise((r) => setTimeout(r, 5));
    const id = /\/([0-9a-f-]{36})\/full$/.exec(p)?.[1];
    const body = bodies[id];
    if (!body) return new Response('{"error":"not found"}', { status: 404 });
    return new Response(body, { status: 200, headers: { 'content-type': 'application/octet-stream' } });
  };
  return { fetches, fetchManaged };
}

async function setup ({ bodies = {}, mirror = false } = {}) {
  const tmp = fs.mkdtempSync(path.join(os.tmpdir(), 'suslik-botfiles-'));
  const mediaDir = path.join(tmp, 'media');
  fs.mkdirSync(path.join(mediaDir, 'outbound'), { recursive: true });
  const config = loadConfig({
    SUSLIK_PACE_MS: '0', SUSLIK_FILES_RECHECK_MS: '20', SUSLIK_SECRET_KEY: crypto.randomBytes(32).toString('hex'), SUSLIK_DATA_DIR: tmp, SUSLIK_MEDIA_DIR: mediaDir,
    ...(mirror ? { SUSLIK_TELEGRAM_TOKEN: 'x', SUSLIK_TELEGRAM_CHAT_ID: '1', SUSLIK_TELEGRAM_SETTLE_MS: '0', SUSLIK_TELEGRAM_RENAME_MS: '0' } : {}),
  });
  const db = openDb(':memory:');
  const store = new Store(db);
  const auth = new Auth({ db, config });
  auth.setPassword('owner password 123');
  auth.setTotpSecret(SECRET);
  const route = fakeMediaRoute(bodies);
  const files = new Files({ db, uploadsDir: config.uploadsDir, mediaDir, maxUploadBytes: 50 * 2 ** 20, botMediaDir: config.botMediaDir, fetchManaged: route.fetchManaged });
  const oc = new FakeOpenClaw();
  const bridge = new Bridge({ store, oc, config, files });
  const tg = new FakeTelegram();
  if (mirror) bridge.mirror = new TelegramMirror({ store, files, api: tg, oc, config });
  const events = [];
  bridge.on('message', (m) => events.push(m));
  const app = buildServer({ config, auth, bridge, store, files });
  const internal = buildInternalServer({ auth, bridge, files, db });
  oc.connect();
  await settle();
  const r = await app.inject({ method: 'POST', url: '/api/v1/auth/login', payload: { password: 'owner password 123', totp: totpAt(SECRET, Math.floor(Date.now() / 30_000)) } });
  const h = { authorization: `Bearer ${r.json().token}` };
  const done = async () => {
    for (let i = 0; i < 5; i++) {
      await settle();
      await new Promise((res) => setTimeout(res, 10));
      await bridge.mirror?.idle();
    }
  };
  const close = async () => { await app.close(); await internal.close(); fs.rmSync(tmp, { recursive: true, force: true }); };
  return { app, internal, oc, bridge, files, tg, h, mediaDir, route, events, done, close, config };
}

async function appChat (s, text = 'Pdf to share') {
  const chat = (await s.app.inject({ method: 'POST', url: '/api/v1/chats', headers: s.h, payload: {} })).json();
  const sent = await s.app.inject({ method: 'POST', url: `/api/v1/chats/${chat.id}/messages`, headers: s.h, payload: { clientId: 'c1', text } });
  assert.equal(sent.statusCode, 200, sent.body);
  return s.bridge.store.chatById(chat.id);
}

const messages = async (s, chatId) => (await s.app.inject({ url: `/api/v1/chats/${chatId}/messages`, headers: s.h })).json().messages;

test('managed attachment urls are OpenClaw\'s own route only', () => {
  assert.deepEqual(managedRef(urlOf(UUID), `artifact_managed_media_${UUID}`), { path: urlOf(UUID), attachmentId: UUID });
  assert.deepEqual(managedRef(urlOf(UUID) + '?mediaTicket=abc'), { path: urlOf(UUID), attachmentId: UUID }, 'a ticket is dropped');
  assert.equal(managedRef(urlOf(UUID), 'artifact_managed_media_00000000-0000-4000-8000-000000000000'), null, 'artifact id names another file');
  assert.equal(managedRef(`/api/chat/media/outgoing/${encodeURIComponent('../x')}/${UUID}/full`), null);
  assert.equal(managedRef(`/api/chat/media/outgoing/a/${UUID}/full/../../secret`), null);
  assert.equal(managedRef(`https://evil.example/api/chat/media/outgoing/a/${UUID}/full`), null);
  assert.equal(managedRef('/api/chat/media/outgoing/a/not-a-uuid/full'), null);
});

test('a PDF the bot attached (MEDIA: line taken out of the text by OpenClaw) arrives on its reply and downloads', async () => {
  const pdf = Buffer.concat([Buffer.from('%PDF-1.7\n'), crypto.randomBytes(5000)]);
  const s = await setup({ bodies: { [UUID]: pdf } });
  const chat = await appChat(s);
  s.oc.push('chat', { runId: 'c1', sessionKey: chat.session_key, state: 'final', message: { role: 'assistant', content: [{ type: 'text', text: 'PDF ready' }] } });
  s.oc.push('session.message', { sessionKey: chat.session_key, message: replyWithFiles('PDF ready', [attachment(UUID, { label: 'project-a-plan.pdf', sizeBytes: pdf.length })]) });
  await s.done();
  const list = await messages(s, chat.id);
  assert.equal(list.length, 2, 'one reply bubble');
  const [att] = list[1].attachments;
  assert.ok(att, 'the reply has the file');
  assert.equal(att.name, 'project-a-plan.pdf');
  assert.equal(att.mimeType, 'application/pdf');
  assert.equal(att.kind, 'document');
  assert.equal(att.size, pdf.length);
  assert.equal(att.missing, false);
  assert.equal(list[1].text, 'PDF ready');
  assert.ok(s.events.some((m) => m.id === list[1].id && m.attachments.length === 1), 'apps were told');

  // Two devices at once, then a range: fetched from OpenClaw once, bytes exact.
  const [a, b] = await Promise.all([1, 2].map(() => s.app.inject({ url: `/api/v1/files/${att.fileId}`, headers: s.h })));
  assert.equal(a.statusCode, 200);
  assert.ok(a.rawPayload.equals(pdf) && b.rawPayload.equals(pdf));
  assert.equal(a.headers['content-type'], 'application/pdf');
  const part = await s.app.inject({ url: `/api/v1/files/${att.fileId}`, headers: { ...s.h, range: 'bytes=0-8' } });
  assert.equal(part.statusCode, 206);
  assert.equal(part.body, '%PDF-1.7\n');
  assert.deepEqual(s.route.fetches, [urlOf(UUID)], 'one fetch, prefetched at ingest');
  await s.close();
});

test('images, audio and video the bot makes come as photos, audio and videos; the transcript form works too', async () => {
  const ids = { img: '11111111-2222-4333-8444-555555555555', aud: '21111111-2222-4333-8444-555555555555', vid: '31111111-2222-4333-8444-555555555555' };
  const s = await setup({ bodies: { [ids.img]: Buffer.from('PNG'), [ids.aud]: Buffer.from('MP3'), [ids.vid]: Buffer.from('MP4') } });
  const chat = await appChat(s, 'make me media');
  s.oc.histories.set(chat.session_key, [
    row('user', 'make me media', { id: 'oc-u', idempotencyKey: 'c1:user' }),
    {
      // As stored in the transcript: the shown content is in openclawDisplayContent, delivery facts beside it.
      role: 'assistant', content: [{ type: 'text', text: 'Here.' }], timestamp: Date.now(),
      openclawDelivery: { mediaUrls: ['/home/node/.openclaw/workspace/out.png'] },
      openclawDisplayContent: [
        { type: 'text', text: 'Here.' },
        { type: 'image', artifactId: `artifact_managed_image_${ids.img}`, url: urlOf(ids.img), mimeType: 'image/png', alt: 'chart.png', width: 10, height: 10 },
        attachment(ids.aud, { label: 'song.mp3', mimeType: 'audio/mpeg', kind: 'audio' }),
        attachment(ids.vid, { label: 'clip.mp4', mimeType: 'video/mp4', kind: 'video' }),
      ],
      __openclaw: { id: 'oc-a1', runId: 'c1' },
    },
  ]);
  await s.bridge.syncChat(chat);
  await s.done();
  const list = await messages(s, chat.id);
  assert.deepEqual(list[1].attachments.map((a) => [a.name, a.kind]), [['chart.png', 'photo'], ['song.mp3', 'audio'], ['clip.mp4', 'video']]);
  const sizes = list[1].attachments.map((a) => a.size);
  assert.deepEqual(sizes.map((n) => n > 0), [true, true, true]);
  const dl = await s.app.inject({ url: `/api/v1/files/${list[1].attachments[2].fileId}`, headers: s.h });
  assert.equal(dl.body, 'MP4');
  assert.equal(dl.headers['content-type'], 'video/mp4');
  await s.close();
});

test('a file that reaches an already stored reply is added to it; one gone at OpenClaw shows as no longer available', async () => {
  const s = await setup({ bodies: {} });
  const chat = await appChat(s);
  s.oc.push('session.message', { sessionKey: chat.session_key, message: replyWithFiles('PDF ready', []) });
  await s.done();
  let list = await messages(s, chat.id);
  assert.equal(list[1].attachments.length, 0);
  s.oc.push('session.message', { sessionKey: chat.session_key, message: replyWithFiles('PDF ready', [attachment(UUID, { sizeBytes: 10 })]) });
  await s.done();
  list = await messages(s, chat.id);
  assert.equal(list.length, 2, 'same bubble');
  assert.equal(list[1].attachments.length, 1, 'file added');
  const dl = await s.app.inject({ url: `/api/v1/files/${list[1].attachments[0].fileId}`, headers: s.h });
  assert.equal(dl.statusCode, 404, 'gone at OpenClaw');
  assert.equal(s.files.row(list[1].attachments[0].fileId).size, 0);
  // Not a managed route: nothing, never a fetch elsewhere.
  const none = rowAttachments(replyWithFiles('x', [{ type: 'attachment', attachment: { url: 'https://evil.example/x.pdf', label: 'x.pdf' } }]), s.files, 1);
  assert.deepEqual(none, []);
  await s.close();
});

test('Telegram topic gets the reply\'s file once: replays, late rows and a repeated repair never post it twice', async () => {
  const pdf = Buffer.from('%PDF-1.7 tiny');
  const other = '41111111-2222-4333-8444-555555555555';
  const s = await setup({ bodies: { [UUID]: pdf, [other]: Buffer.from('second') }, mirror: true });
  const chat = await appChat(s);
  const key = s.bridge.store.chatById(chat.id).session_key;
  const reply = replyWithFiles('PDF ready', [attachment(UUID, { label: 'plan.pdf', sizeBytes: pdf.length })]);
  s.oc.push('chat', { runId: 'c1', sessionKey: key, state: 'final', message: { role: 'assistant', content: [{ type: 'text', text: 'PDF ready' }] } });
  s.oc.push('session.message', { sessionKey: key, message: reply });
  await s.done();
  let sent = s.tg.sent(500);
  assert.deepEqual(sent.map((c) => c.method), ['sendMessage', 'sendDocument'], 'owner message, then the file with the reply as caption');
  assert.equal(sent[1].params.caption, 'PDF ready');
  assert.ok(fs.readFileSync(sent[1].file.path).equals(pdf), 'Suslik\'s fetched copy goes to Telegram');

  // The same row again, a resync, a second final: nothing more.
  s.oc.push('session.message', { sessionKey: key, message: reply });
  s.oc.histories.set(key, [row('user', 'Pdf to share', { id: 'oc-u', idempotencyKey: 'c1:user' }), reply]);
  await s.bridge.syncChat(s.bridge.store.chatById(chat.id));
  await s.done();
  assert.equal(s.tg.sent(500).length, 2);

  // A second file reaching the copied reply later: only that file goes, once.
  const later = replyWithFiles('PDF ready', [attachment(UUID, { label: 'plan.pdf', sizeBytes: pdf.length }), attachment(other, { label: 'notes.txt', mimeType: 'text/plain' })]);
  s.oc.push('session.message', { sessionKey: key, message: later });
  s.oc.push('session.message', { sessionKey: key, message: later });
  await s.done();
  sent = s.tg.sent(500);
  assert.deepEqual(sent.map((c) => c.method), ['sendMessage', 'sendDocument', 'sendDocument']);
  assert.equal(sent[2].file.name, 'notes.txt');
  assert.equal(sent[2].params.caption, undefined);
  await s.close();
});

test('a file OpenClaw delivered to the topic itself (its delivery mirror) shows in the app and is not posted again', async () => {
  const s = await setup({ bodies: { [UUID]: Buffer.from('x') }, mirror: true });
  const chat = await appChat(s);
  const key = s.bridge.store.chatById(chat.id).session_key;
  await s.done();
  const before = s.tg.sent(500).length;
  s.oc.push('session.message', { sessionKey: key, message: { ...replyWithFiles('Sent', [attachment(UUID)], { id: 'oc-m1', runId: 'c1' }), provider: 'openclaw', model: 'delivery-mirror' } });
  s.oc.push('chat', { runId: 'c1', sessionKey: key, state: 'final', message: { role: 'assistant', content: [{ type: 'text', text: 'Sent' }] } });
  await s.done();
  const list = await messages(s, chat.id);
  assert.equal(list.at(-1).attachments.length, 1, 'in the app');
  assert.equal(s.tg.sent(500).length, before, 'not copied to Telegram');
  await s.close();
});

test('admin repair attaches a file from the bot media directory to a bot message, once, and posts it to the topic once', async () => {
  const s = await setup({ mirror: true });
  const chat = await appChat(s);
  const key = s.bridge.store.chatById(chat.id).session_key;
  s.oc.push('chat', { runId: 'c1', sessionKey: key, state: 'final', message: { role: 'assistant', content: [{ type: 'text', text: 'PDF ready' }] } });
  s.oc.push('session.message', { sessionKey: key, message: replyWithFiles('PDF ready', []) });
  await s.done();
  assert.equal(s.tg.sent(500).length, 2);
  const name = 'project-a-plan---3c59ba8f-c6d4-44d9-97c3-077f54b71e30.pdf';
  fs.writeFileSync(path.join(s.mediaDir, 'outbound', name), Buffer.alloc(1234, 1));
  const botMsg = (await messages(s, chat.id))[1];
  const call = (media, id = botMsg.id) => s.internal.inject({ method: 'POST', url: `/internal/chats/${chat.id}/messages/${id}/attach`, payload: { media } });
  assert.equal((await call('outbound/../../etc/passwd')).statusCode, 400);
  assert.equal((await call('outbound/nope.pdf')).statusCode, 404);
  assert.equal((await call(`outbound/${name}`, 1)).statusCode, 404, 'not a bot message');
  const r = await call(`outbound/${name}`);
  assert.equal(r.statusCode, 200, r.body);
  assert.equal(r.json().changed, true);
  assert.equal((await call(`outbound/${name}`)).json().changed, false, 'again: nothing');
  await s.done();
  const att = (await messages(s, chat.id))[1].attachments;
  assert.deepEqual(att.map((a) => [a.name, a.size]), [['project-a-plan.pdf', 1234]]);
  assert.ok(s.events.some((m) => m.id === botMsg.id && m.attachments.length === 1), 'shown on devices at once');
  const sent = s.tg.sent(500);
  assert.deepEqual(sent.map((c) => c.method), ['sendMessage', 'sendMessage', 'sendDocument'], 'the file alone, once');
  // --no-telegram: the app only.
  fs.writeFileSync(path.join(s.mediaDir, 'outbound', 'b.txt'), 'b');
  const quiet = await s.internal.inject({ method: 'POST', url: `/internal/chats/${chat.id}/messages/${botMsg.id}/attach`, payload: { media: 'outbound/b.txt', telegram: false } });
  assert.equal(quiet.json().changed, true);
  await s.done();
  assert.equal((await messages(s, chat.id))[1].attachments.length, 2);
  assert.equal(s.tg.sent(500).length, 3, 'nothing posted');
  await s.close();
});

test('devices asking for a managed file at the same moment share one fetch from OpenClaw', async () => {
  const s = await setup({ bodies: { [UUID]: Buffer.from('bytes') } });
  const f = s.files.fromManaged({ url: urlOf(UUID), artifactId: `artifact_managed_media_${UUID}`, name: 'a.pdf', mimeType: 'application/pdf' }, 1);
  assert.equal(s.files.fromManaged({ url: urlOf(UUID), name: 'other name' }, 1).id, f.id, 'registered once per attachment');
  assert.deepEqual(await Promise.all([1, 2, 3].map(() => s.files.ensureLocal(f))), [true, true, true]);
  assert.equal(s.route.fetches.length, 1);
  assert.equal(s.files.row(f.id).size, 5, 'size from the bytes');
  assert.equal(await s.files.ensureLocal(f), true);
  assert.equal(s.route.fetches.length, 1, 'kept');
  await s.close();
});

test('files OpenClaw adds to the reply row after sending it (no further event) arrive once the run has ended', async () => {
  // Seen live: session.message carries the text only; the managed attachment is written into the row ~0.1 s later.
  const pdf = Buffer.from('%PDF-1.7 hello');
  const s = await setup({ bodies: { [UUID]: pdf }, mirror: true });
  const chat = await appChat(s, 'Make a tiny PDF');
  const key = s.bridge.store.chatById(chat.id).session_key;
  s.oc.push('session.message', { sessionKey: key, message: replyWithFiles('Here it is.', []) });
  s.oc.histories.set(key, [row('user', 'Make a tiny PDF', { id: 'oc-u', idempotencyKey: 'c1:user' }), replyWithFiles('Here it is.', [attachment(UUID, { label: 'hello.pdf', sizeBytes: pdf.length })])]);
  s.oc.push('chat', { runId: 'c1', sessionKey: key, state: 'final', message: { role: 'assistant', content: [{ type: 'text', text: 'Here it is.' }] } });
  // The run's end reads the row again, fetches the file and stores it: waited for, not slept on.
  await until(async () => { await s.done(); return (await messages(s, chat.id))[1]?.attachments?.length; }, { what: 'the file on the reply' });
  const list = await messages(s, chat.id);
  assert.equal(list.length, 2);
  assert.deepEqual(list[1].attachments.map((a) => a.name), ['hello.pdf']);
  const dl = await s.app.inject({ url: `/api/v1/files/${list[1].attachments[0].fileId}`, headers: s.h });
  assert.ok(dl.rawPayload.equals(pdf));
  const docs = () => s.tg.sent(500).filter((c) => c.method === 'sendDocument');
  await until(async () => { await s.done(); return docs().length; }, { what: 'the file sent to Telegram' });
  await new Promise((r) => setTimeout(r, 100)); // and no second copy after it
  await s.done();
  assert.equal(docs().length, 1, 'to Telegram once');
  await s.close();
});

test('photos a sync adds to an earlier reply reach the devices', async () => {
  // Chat 277: the reply was stored, a later bot message came after it, then a transcript sync attached the photos to
  // the earlier reply. Stored with emit off, no device heard; the chat's last message did not change, so the app's
  // catch-up saw nothing either.
  const img = '41111111-2222-4333-8444-555555555555';
  const s = await setup({ bodies: { [img]: Buffer.from('JPG') } });
  const chat = await appChat(s, 'Show them with pictures');
  const key = chat.session_key;
  s.oc.push('session.message', { sessionKey: key, message: replyWithFiles('Here they are.', [], { id: 'oc-a1' }) });
  s.oc.push('session.message', { sessionKey: key, message: replyWithFiles('Quickly verify the images are correct.', [], { id: 'oc-a2', runId: 'c2' }) });
  await s.done();
  let list = await messages(s, chat.id);
  const reply = list.find((m) => m.text === 'Here they are.');
  assert.equal(reply.attachments.length, 0);
  s.events.length = 0;
  s.oc.histories.set(key, [
    row('user', 'Show them with pictures', { id: 'oc-u', idempotencyKey: 'c1:user' }),
    replyWithFiles('Here they are.', [attachment(img, { label: 'brooks.jpg', mimeType: 'image/jpeg', kind: 'image', sizeBytes: 3 })], { id: 'oc-a1' }),
    replyWithFiles('Quickly verify the images are correct.', [], { id: 'oc-a2', runId: 'c2' }),
  ]);
  await s.bridge.syncChat(s.bridge.store.chatById(chat.id));
  await s.done();
  list = await messages(s, chat.id);
  assert.deepEqual(list.find((m) => m.id === reply.id).attachments.map((a) => a.name), ['brooks.jpg'], 'stored');
  assert.ok(s.events.some((m) => m.id === reply.id && m.attachments.length === 1), 'and the devices were told');
  assert.ok(!s.events.some((m) => m.text === 'Quickly verify the images are correct.'), 'an unchanged message is not sent again');
  await s.close();
});

test('the model\'s working note before a tool call is not a message', async () => {
  const s = await setup();
  const chat = await appChat(s, 'Show them with pictures');
  const note = {
    role: 'assistant', timestamp: Date.now(), stopReason: 'toolUse', __openclaw: { id: 'oc-n1', runId: 'c1' },
    content: [
      { type: 'text', text: 'Quickly verify the images are correct.', textSignature: '{"v":1,"id":"commentary-0-x","phase":"commentary"}' },
      { type: 'toolCall', id: 't1', name: 'view_image', arguments: { paths: ['/x.jpg'] } },
    ],
  };
  s.oc.histories.set(chat.session_key, [row('user', 'Show them with pictures', { id: 'oc-u', idempotencyKey: 'c1:user' }), note,
    { ...row('assistant', 'Here they are.', { id: 'oc-a1', runId: 'c1' }), content: [{ type: 'text', text: 'Here they are.', textSignature: '{"v":1,"id":"final-1","phase":"final_answer"}' }] }]);
  await s.bridge.syncChat(s.bridge.store.chatById(chat.id));
  await s.done();
  const texts = (await messages(s, chat.id)).map((m) => m.text);
  assert.ok(!texts.includes('Quickly verify the images are correct.'), texts.join(' | '));
  assert.ok(texts.includes('Here they are.'));
  await s.close();
});
