// SPDX-License-Identifier: AGPL-3.0-only
import { test } from 'node:test';
import assert from 'node:assert/strict';
import crypto from 'node:crypto';
import fs from 'node:fs';
import os from 'node:os';
import path from 'node:path';
import WebSocket from 'ws';
import { openDb, Store } from '../src/db.js';
import { Auth, totpAt, base32Decode } from '../src/auth.js';
import { Bridge } from '../src/bridge.js';
import { buildServer, buildInternalServer, apkKeyHashOrigin } from '../src/server.js';
import { loadConfig } from './test-config.js';
import { FakeOpenClaw } from './fake-openclaw.js';
import { storeAndroid } from '../src/app-releases.js';
import { until } from './wait.js';

const SECRET = Buffer.from('12345678901234567890');

async function setup (env = {}) {
  const appDir = fs.mkdtempSync(path.join(os.tmpdir(), 'suslik-app-'));
  const config = loadConfig({ SUSLIK_PACE_MS: '0', SUSLIK_SECRET_KEY: crypto.randomBytes(32).toString('hex'), SUSLIK_APP_DIR: appDir, SUSLIK_APP_CERT_SHA256: 'AA:BB:CC', ...env });
  const db = openDb(':memory:');
  const store = new Store(db);
  const auth = new Auth({ db, config });
  auth.setPassword('owner password 123');
  auth.setTotpSecret(SECRET);
  const oc = new FakeOpenClaw();
  const bridge = new Bridge({ store, oc, config });
  const app = buildServer({ config, auth, bridge, store });
  oc.connect();
  await new Promise((r) => setTimeout(r, 10));
  return { app, oc, config, auth, appDir, bridge, store };
}

const code = () => totpAt(SECRET, Math.floor(Date.now() / 30_000));

async function login (app) {
  const r = await app.inject({ method: 'POST', url: '/api/v1/auth/login', payload: { password: 'owner password 123', totp: code(), deviceName: 'Pixel 9' } });
  assert.equal(r.statusCode, 200, r.body);
  return r.json();
}

test('login, then the chat API end to end over HTTP', async () => {
  const { app } = await setup();
  const bad = await app.inject({ method: 'POST', url: '/api/v1/auth/login', payload: { password: 'nope', totp: '000000' } });
  assert.equal(bad.statusCode, 401);
  assert.deepEqual(bad.json(), { error: 'Wrong password or code' });

  const unauth = await app.inject({ url: '/api/v1/chats' });
  assert.equal(unauth.statusCode, 401);

  const { token, owner, bot } = await login(app);
  assert.equal(owner.name, 'Owner');
  assert.equal(bot.name, 'Suslik Assistant');
  const h = { authorization: `Bearer ${token}` };

  const created = await app.inject({ method: 'POST', url: '/api/v1/chats', headers: h, payload: { title: 'Madrid' } });
  assert.equal(created.statusCode, 200, created.body);
  const chat = created.json();
  assert.equal(chat.title, 'Madrid');

  const sent = await app.inject({ method: 'POST', url: `/api/v1/chats/${chat.id}/messages`, headers: h, payload: { clientId: 'k1', text: 'hello' } });
  assert.equal(sent.statusCode, 200, sent.body);
  assert.equal(sent.json().role, 'user');

  // A reply (Telegram-style) to that message, quoting a part of it; an unknown target is a 400.
  const reply = await app.inject({ method: 'POST', url: `/api/v1/chats/${chat.id}/messages`, headers: h, payload: { clientId: 'k2', text: 'and this', replyTo: { messageId: sent.json().id, quote: 'hel' } } });
  assert.equal(reply.statusCode, 200, reply.body);
  assert.deepEqual(reply.json().replyTo, { messageId: sent.json().id, quote: 'hel' });
  const badReply = await app.inject({ method: 'POST', url: `/api/v1/chats/${chat.id}/messages`, headers: h, payload: { clientId: 'k3', text: 'x', replyTo: { messageId: 99 } } });
  assert.equal(badReply.statusCode, 400);
  await app.inject({ method: 'POST', url: `/api/v1/chats/${chat.id}/messages/delete`, headers: h, payload: { messageIds: [reply.json().id] } });

  const list = (await app.inject({ url: '/api/v1/chats', headers: h })).json();
  assert.equal(list.chats.length, 1);
  assert.equal(list.chats[0].lastMessage.text, 'hello');

  const page = (await app.inject({ url: `/api/v1/chats/${chat.id}/messages?limit=10`, headers: h })).json();
  assert.equal(page.messages.length, 1);
  assert.equal(page.hasMore, false);
  // catch-up after the live stream was down
  const after0 = (await app.inject({ url: `/api/v1/chats/${chat.id}/messages?after=0&limit=10`, headers: h })).json();
  assert.deepEqual(after0.messages.map((m) => m.text), ['hello']);
  assert.equal(after0.after, 0);
  const after1 = (await app.inject({ url: `/api/v1/chats/${chat.id}/messages?after=1`, headers: h })).json();
  assert.deepEqual(after1, { messages: [], hasMore: false, after: 1 });
  assert.equal(page.after, undefined, 'the newest page does not claim a cursor');

  const renamed = await app.inject({ method: 'PATCH', url: `/api/v1/chats/${chat.id}`, headers: h, payload: { title: 'Portugal', archived: true } });
  assert.equal(renamed.json().title, 'Portugal');
  assert.equal(renamed.json().archived, true);

  assert.equal((await app.inject({ method: 'POST', url: `/api/v1/chats/${chat.id}/read`, headers: h, payload: { messageId: 1 } })).statusCode, 200);
  assert.equal((await app.inject({ method: 'DELETE', url: `/api/v1/chats/${chat.id}`, headers: h })).statusCode, 200);
  assert.equal((await app.inject({ url: `/api/v1/chats/${chat.id}/messages`, headers: h })).statusCode, 404);

  const out = await app.inject({ method: 'POST', url: '/api/v1/auth/logout', headers: h });
  assert.equal(out.statusCode, 200);
  assert.equal((await app.inject({ url: '/api/v1/chats', headers: h })).statusCode, 401);
  await app.close();
});

test('live events reach a connected app over the WebSocket', async () => {
  const { app, oc } = await setup();
  const { token } = await login(app);
  const h = { authorization: `Bearer ${token}` };
  const chat = (await app.inject({ method: 'POST', url: '/api/v1/chats', headers: h, payload: {} })).json();
  await app.listen({ port: 0, host: '127.0.0.1' });
  const port = app.server.address().port;

  const rejected = await new Promise((resolve) => {
    const ws = new WebSocket(`ws://127.0.0.1:${port}/api/v1/events`);
    ws.on('unexpected-response', (req, res) => resolve(res.statusCode));
    ws.on('open', () => resolve('open'));
  });
  assert.equal(rejected, 401);

  const ws = new WebSocket(`ws://127.0.0.1:${port}/api/v1/events`, { headers: h });
  const got = [];
  await new Promise((resolve) => ws.on('message', (d) => { got.push(JSON.parse(d)); if (got.length === 1) resolve(); }));
  assert.equal(got[0].type, 'hello');
  await app.inject({ method: 'POST', url: `/api/v1/chats/${chat.id}/messages`, headers: h, payload: { clientId: 'r', text: 'hi' } });
  chat.sessionKey = oc.calls.find((c) => c.method === 'chat.send').params.sessionKey;
  oc.push('chat', { runId: 'r', sessionKey: chat.sessionKey, state: 'delta', message: { role: 'assistant', content: [{ type: 'text', text: 'Hi!' }] } });
  // Live deltas go out at most every 100 ms: waited for, not slept on (a 100 ms sleep raced that very timer).
  await until(() => got.some((e) => e.type === 'message' && e.message.role === 'assistant'), { what: `the streamed reply (got ${JSON.stringify(got)})` });
  const msg = got.find((e) => e.type === 'message' && e.message.role === 'assistant');
  assert.ok(msg, JSON.stringify(got));
  assert.equal(msg.message.text, 'Hi!');
  assert.equal(msg.message.streaming, true);
  assert.equal(msg.message.chatId, chat.id);
  assert.ok(got.some((e) => e.type === 'typing' && e.active));
  // Thinking steps travel as `activity` events, and a socket opened mid-turn gets the current one.
  oc.push('session.tool', { runId: 'r2', sessionKey: chat.sessionKey, stream: 'tool', data: { phase: 'start', name: 'exec', toolCallId: 'x', args: { title: 'Search memory for lunch', command: 'grep lunch' } } });
  await until(() => got.some((e) => e.type === 'activity'), { what: 'the activity event' });
  const act = got.find((e) => e.type === 'activity');
  assert.equal(act?.activity.chatId, chat.id);
  assert.deepEqual(act.activity.steps.map((st) => [st.kind, st.label, st.status]), [['command', 'Search memory for lunch', 'running']]);
  assert.doesNotMatch(JSON.stringify(got), /grep lunch/);
  const late = new WebSocket(`ws://127.0.0.1:${port}/api/v1/events`, { headers: h });
  const lateGot = [];
  await new Promise((resolve) => late.on('message', (d) => { lateGot.push(JSON.parse(d)); if (lateGot.length === 3) resolve(); }));
  // ... then the drafts snapshot (drafts.js), last.
  assert.deepEqual(lateGot.map((e) => e.type), ['hello', 'activity', 'drafts']);
  late.close();
  ws.close();
  await app.close();
});

test('the APK taken from the app\'s release is public: anyone can fetch the manifest and the APK', async () => {
  const { app, appDir } = await setup();
  assert.equal((await app.inject({ url: '/app/version.json' })).statusCode, 404);
  const apkBytes = Buffer.concat([Buffer.from('PK'), crypto.randomBytes(4000)]);
  const pushed = await app.inject({ method: 'POST', url: '/api/v1/app/publish?versionCode=7&versionName=0.1.7', payload: apkBytes,
    headers: { 'content-type': 'application/vnd.android.package-archive', authorization: 'Bearer x' } });
  assert.equal(pushed.statusCode, 404, 'nothing can be pushed to a server: it reads the releases itself');
  const tmp = path.join(appDir, '.t.apk');
  fs.mkdirSync(appDir, { recursive: true });
  fs.writeFileSync(tmp, apkBytes);
  storeAndroid(appDir, { versionCode: 7, versionName: '0.1.7', size: apkBytes.length,
    sha256: crypto.createHash('sha256').update(apkBytes).digest('hex'), notes: ['You can pin a chat'] }, tmp);
  const v = (await app.inject({ url: '/app/version.json' })).json();
  assert.equal(v.versionCode, 7);
  assert.equal(v.sha256, crypto.createHash('sha256').update(apkBytes).digest('hex'));
  const apk = await app.inject({ url: '/app/suslik.apk' });
  assert.equal(apk.statusCode, 200);
  assert.deepEqual(apk.rawPayload, apkBytes);
  const kept = JSON.parse(fs.readFileSync(path.join(appDir, 'notes.json'), 'utf8')).android;   // Settings ▸ Updates shows them
  assert.deepEqual(kept.map((r) => [r.version, r.build, r.notes]), [['0.1.7', 7, ['You can pin a chat']]]);
  assert.equal(apk.headers['content-type'], 'application/vnd.android.package-archive');
  assert.equal(apk.headers['accept-ranges'], 'bytes');
  assert.equal(apk.headers.etag, `"${v.sha256}"`);
  // An interrupted update download resumes with a range, guarded by If-Range on the release's hash.
  const part = await app.inject({ url: '/app/suslik.apk', headers: { range: 'bytes=1000-', 'if-range': `"${v.sha256}"` } });
  assert.equal(part.statusCode, 206);
  assert.equal(part.headers['content-range'], `bytes 1000-${apkBytes.length - 1}/${apkBytes.length}`);
  assert.deepEqual(part.rawPayload, apkBytes.subarray(1000));
  const stale = await app.inject({ url: '/app/suslik.apk', headers: { range: 'bytes=1000-', 'if-range': '"0000"' } });
  assert.equal(stale.statusCode, 200, 'a resume of another release gets the whole file');
  assert.deepEqual(stale.rawPayload, apkBytes);
  const past = await app.inject({ url: '/app/suslik.apk', headers: { range: `bytes=${apkBytes.length}-` } });
  assert.equal(past.statusCode, 416);
  assert.match((await app.inject({ url: '/' })).body, /\/secure\/suslik-app\/app\/suslik\.apk/);
  await app.close();
});

test('a test account signs in with its own password and sees none of the owner chats; internal API wipes it', async () => {
  const { app, auth, bridge } = await setup();
  const { token } = await login(app);
  const owner = { authorization: `Bearer ${token}` };
  const priv = (await app.inject({ method: 'POST', url: '/api/v1/chats', headers: owner, payload: { title: 'Private' } })).json();
  await app.inject({ method: 'POST', url: `/api/v1/chats/${priv.id}/messages`, headers: owner, payload: { clientId: 'p1', text: 'secret' } });
  const internal = buildInternalServer({ auth, bridge });
  const t = (await internal.inject({ method: 'POST', url: '/internal/test-users', payload: { name: 'ci' } })).json();
  assert.ok(t.id > 1 && t.password && t.totpSecret);
  const tcode = totpAt(base32Decode(t.totpSecret), Math.floor(Date.now() / 30_000));
  const tl = await app.inject({ method: 'POST', url: '/api/v1/auth/login', payload: { password: t.password, totp: tcode } });
  assert.equal(tl.statusCode, 200, tl.body);
  const th = { authorization: `Bearer ${tl.json().token}` };
  assert.deepEqual((await app.inject({ url: '/api/v1/chats', headers: th })).json().chats, []);
  const chat = (await app.inject({ method: 'POST', url: '/api/v1/chats', headers: th, payload: { title: 'CI' } })).json();
  assert.equal((await app.inject({ url: '/api/v1/chats', headers: owner })).json().chats.filter((c) => c.id === chat.id).length, 0);
  assert.equal((await internal.inject({ method: 'DELETE', url: '/internal/test-users/1' })).statusCode, 404, 'owner is not a test account');
  const del = (await internal.inject({ method: 'DELETE', url: `/internal/test-users/${t.id}` })).json();
  assert.deepEqual(del, { deleted: true, chats: 1 });
  assert.equal((await app.inject({ url: '/api/v1/chats', headers: th })).statusCode, 401);
  assert.equal((await app.inject({ url: '/api/v1/chats', headers: owner })).json().chats.length, 1);
  await app.close();
});

test('internal API hides chosen messages of a chat on its owner\'s devices', async () => {
  const { app, auth, bridge } = await setup();
  const { token } = await login(app);
  const h = { authorization: `Bearer ${token}` };
  const chat = (await app.inject({ method: 'POST', url: '/api/v1/chats', headers: h, payload: { title: 'Bad reply' } })).json();
  await app.inject({ method: 'POST', url: `/api/v1/chats/${chat.id}/messages`, headers: h, payload: { clientId: 'b1', text: 'one' } });
  await app.inject({ method: 'POST', url: `/api/v1/chats/${chat.id}/messages`, headers: h, payload: { clientId: 'b2', text: 'two' } });
  const events = [];
  bridge.on('messages.deleted', (e, userId) => events.push({ e, userId }));
  const internal = buildInternalServer({ auth, bridge });
  const r = await internal.inject({ method: 'POST', url: `/internal/chats/${chat.id}/messages/delete`, payload: { messageIds: [2] } });
  assert.deepEqual(r.json(), { deleted: [2] });
  assert.deepEqual(events, [{ e: { chatId: chat.id, messageIds: [2] }, userId: 1 }]);
  const texts = (await app.inject({ url: `/api/v1/chats/${chat.id}/messages`, headers: h })).json().messages.map((m) => m.text);
  assert.deepEqual(texts, ['one']);
  assert.equal((await internal.inject({ method: 'POST', url: '/internal/chats/999/messages/delete', payload: { messageIds: [1] } })).statusCode, 404);
  await app.close();
});

test('assetlinks advertise the app for passkeys; passkey options are single-use', async () => {
  const { app } = await setup();
  const links = (await app.inject({ url: '/.well-known/assetlinks.json' })).json();
  const creds = links.filter((l) => l.relation.includes('delegate_permission/common.get_login_creds'));
  assert.equal(creds.length, 1);
  assert.equal(creds[0].target.package_name, 'me.jagajaga.suslik');
  assert.deepEqual(creds[0].target.sha256_cert_fingerprints, ['AA:BB:CC']);
  assert.equal(apkKeyHashOrigin('AA:BB:CC'), 'android:apk-key-hash:qrvM');
  const opt = (await app.inject({ method: 'POST', url: '/api/v1/auth/passkey/options' })).json();
  assert.equal(opt.options.rpId, 'suslik.example.com');
  assert.ok(opt.requestId);
  const unknown = await app.inject({ method: 'POST', url: '/api/v1/auth/passkey/verify', payload: { requestId: opt.requestId, response: { id: 'nope' } } });
  assert.equal(unknown.statusCode, 401);
  const reused = await app.inject({ method: 'POST', url: '/api/v1/auth/passkey/verify', payload: { requestId: opt.requestId, response: { id: 'nope' } } });
  assert.equal(reused.statusCode, 400);
  const { token } = await login(app);
  const reg = (await app.inject({ method: 'POST', url: '/api/v1/passkeys/register/options', headers: { authorization: `Bearer ${token}` } })).json();
  assert.equal(reg.options.rp.id, 'suslik.example.com');
  assert.equal(reg.options.authenticatorSelection.residentKey, 'required');
  await app.close();
});

test('health reports OpenClaw state without secrets', async () => {
  const { app } = await setup();
  const r = (await app.inject({ url: '/healthz' })).json();
  assert.deepEqual(r, { ok: true, openclaw: 'ready', login: 'local' });
  await app.close();
});

test('/me names this server with an id made once with its database', async () => {
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), 'suslik-server-id-'));
  const file = path.join(dir, 'suslik.db');
  const a = openDb(file);
  const first = a.prepare('SELECT value FROM server_identity WHERE id = 1').get().value;
  a.close();
  const again = openDb(file);
  assert.equal(again.prepare('SELECT value FROM server_identity WHERE id = 1').get().value, first, 'the same database keeps its id');
  again.close();
  const other = openDb(path.join(dir, 'other.db'));
  assert.notEqual(other.prepare('SELECT value FROM server_identity WHERE id = 1').get().value, first, 'another database is another server');
  other.close();
  assert.match(first, /^[0-9a-f]{32}$/);
  const { app, store } = await setup();
  const { token } = await login(app);
  const me = (await app.inject({ url: '/api/v1/me', headers: { authorization: `Bearer ${token}` } })).json();
  assert.equal(me.server.id, store.db.prepare('SELECT value FROM server_identity WHERE id = 1').get().value);
  assert.match(me.server.id, /^[0-9a-f]{32}$/);
  await app.close();
  fs.rmSync(dir, { recursive: true, force: true });
});

test('a device lists and revokes devices and passkeys of its own account', async () => {
  const { app, auth } = await setup();
  const one = (await login(app)).token;
  const h1 = { authorization: `Bearer ${one}` };
  const other = auth.issueToken('Tablet', 1, { account: 'alice', method: 'authelia' });
  const me = (await app.inject({ url: '/api/v1/me', headers: h1 })).json();
  assert.equal(me.device.method, 'password');
  const list = (await app.inject({ url: '/api/v1/devices', headers: h1 })).json().devices;
  assert.equal(list.length, 2);
  assert.equal(list.find((d) => d.current).name, 'Pixel 9');
  assert.equal((await app.inject({ method: 'DELETE', url: `/api/v1/devices/${other.deviceId}`, headers: h1 })).statusCode, 200);
  assert.equal((await app.inject({ url: '/api/v1/me', headers: { authorization: `Bearer ${other.token}` } })).statusCode, 401);
  assert.equal((await app.inject({ method: 'DELETE', url: '/api/v1/devices/99999', headers: h1 })).statusCode, 404);
  auth.db.prepare("INSERT INTO passkeys (id, user_id, public_key, counter, name, created_at) VALUES ('pk1', 1, x'00', 0, 'Galaxy', 1)").run();
  assert.equal((await app.inject({ url: '/api/v1/passkeys', headers: h1 })).json().passkeys[0].name, 'Galaxy');
  assert.equal((await app.inject({ method: 'DELETE', url: '/api/v1/passkeys/pk1', headers: h1 })).statusCode, 200);
  assert.equal((await app.inject({ url: '/api/v1/passkeys', headers: h1 })).json().passkeys.length, 0);
  await app.close();
});

test('settings: the owner switches the Telegram mirror off and on', async () => {
  const { app, bridge, config } = await setup({ SUSLIK_TELEGRAM_TOKEN: 'x', SUSLIK_TELEGRAM_CHAT_ID: '1' });
  const { token } = await login(app);
  const h = { authorization: `Bearer ${token}` };
  const none = await app.inject({ url: '/api/v1/settings', headers: h });
  assert.deepEqual(none.json(), { telegramMirror: { available: false, enabled: false } }, 'no mirror configured');
  assert.equal((await app.inject({ method: 'PATCH', url: '/api/v1/settings', headers: h, payload: { telegramMirror: true } })).statusCode, 409);
  const { TelegramMirror } = await import('../src/telegram-mirror.js');
  bridge.mirror = new TelegramMirror({ store: bridge.store, api: { call: async () => ({}) }, oc: bridge.oc, config });
  assert.deepEqual((await app.inject({ url: '/api/v1/settings', headers: h })).json().telegramMirror, { available: true, enabled: true }, 'on by default');
  const off = await app.inject({ method: 'PATCH', url: '/api/v1/settings', headers: h, payload: { telegramMirror: false } });
  assert.deepEqual(off.json().telegramMirror, { available: true, enabled: false });
  assert.equal(bridge.mirror.isOn(1), false);
  assert.equal((await app.inject({ method: 'PATCH', url: '/api/v1/settings', headers: h, payload: { telegramMirror: 'yes' } })).statusCode, 400);
  assert.equal((await app.inject({ url: '/api/v1/settings' })).statusCode, 401);
});

test('favourites over the API: star, list, unstar', async () => {
  const { app } = await setup();
  const { token } = await login(app);
  const h = { authorization: `Bearer ${token}` };
  const chat = (await app.inject({ method: 'POST', url: '/api/v1/chats', headers: h, payload: { title: 'Keep' } })).json();
  const sent = (await app.inject({ method: 'POST', url: `/api/v1/chats/${chat.id}/messages`, headers: h, payload: { clientId: 'f1', text: 'remember this' } })).json();
  const star = await app.inject({ method: 'POST', url: `/api/v1/chats/${chat.id}/messages/${sent.id}/favourite`, headers: h });
  assert.equal(star.statusCode, 200, star.body);
  assert.equal(star.json().message.favourite, true);
  const list = (await app.inject({ url: '/api/v1/favourites', headers: h })).json().favourites;
  assert.deepEqual(list.map((f) => [f.chatId, f.chatTitle, f.message.text]), [[chat.id, 'Keep', 'remember this']]);
  assert.equal((await app.inject({ method: 'POST', url: `/api/v1/chats/${chat.id}/messages/77/favourite`, headers: h })).statusCode, 404);
  assert.equal((await app.inject({ method: 'DELETE', url: `/api/v1/chats/${chat.id}/messages/${sent.id}/favourite`, headers: h })).statusCode, 200);
  assert.deepEqual((await app.inject({ url: '/api/v1/favourites', headers: h })).json().favourites, []);
  assert.equal((await app.inject({ url: '/api/v1/favourites' })).statusCode, 401);
  await app.close();
});

test('files over the API: listed with their chat, filtered, refused without a login', async () => {
  const { app, bridge } = await setup();
  const { token } = await login(app);
  const h = { authorization: `Bearer ${token}` };
  const chat = (await app.inject({ method: 'POST', url: '/api/v1/chats', headers: h, payload: { title: 'Docs' } })).json();
  bridge.store.addMessage(chat.id, { role: 'assistant', text: 'here', attachments: [{ fileId: 'x1', name: 'report.pdf', mimeType: 'application/pdf', size: 5, kind: 'document', width: 0, height: 0, duration: 0, missing: false }] });
  const r = await app.inject({ url: '/api/v1/files?kind=document', headers: h });
  assert.equal(r.statusCode, 200, r.body);
  assert.deepEqual(r.json().files.map((x) => [x.name, x.chatTitle, x.from]), [['report.pdf', 'Docs', 'bot']]);
  assert.deepEqual((await app.inject({ url: `/api/v1/files?chatId=${chat.id}&kind=photo`, headers: h })).json().files, []);
  assert.equal((await app.inject({ url: '/api/v1/files?kind=nope', headers: h })).statusCode, 400);
  assert.equal((await app.inject({ url: '/api/v1/files' })).statusCode, 401);
  await app.close();
});

test('MCP callback relays only OAuth fields to the configured gateway and never echoes them', async (t) => {
  const { app, oc, bridge } = await setup();
  const finished = [];
  bridge.cards = { finishPandaLink: (...args) => finished.push(args) };
  t.after(() => app.close());
  oc.url = 'wss://gateway.invalid/private';
  let status = 200;
  const calls = [];
  t.mock.method(globalThis, 'fetch', async (url, opts) => {
    calls.push({ url, opts });
    return new Response('private response', { status });
  });
  const url = '/oauth/mcp/callback?state=synthetic-state&code=a%2Bb&extra=x';
  const headers = { cookie: 'fake-cookie', authorization: 'Bearer fake' };
  const ok = await app.inject({ url, headers });
  assert.equal(ok.statusCode, 200);
  assert.match(ok.body, /Connected/);
  assert.doesNotMatch(ok.body, /private|synthetic/);
  assert.equal(ok.headers['cache-control'], 'no-store');
  assert.equal(calls[0].url.href, 'https://gateway.invalid/oauth/mcp/callback?state=synthetic-state&code=a%2Bb');
  assert.equal(calls[0].opts.redirect, 'error');
  assert.deepEqual(Object.keys(calls[0].opts.headers).sort(), ['X-Forwarded-For', 'X-Forwarded-Proto']);
  for (const tail of ['&code=twice', '&state=twice', '&error=denied']) {
    assert.equal((await app.inject({ url: url + tail })).statusCode, 400);
  }
  assert.equal(calls.length, 1);
  status = 404;
  const expired = await app.inject({ url });
  assert.equal(expired.statusCode, 404);
  assert.doesNotMatch(expired.body, /private|synthetic/);
  assert.deepEqual(finished, [['synthetic-state', true]]);
});
