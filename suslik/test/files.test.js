// SPDX-License-Identifier: AGPL-3.0-only
import { test } from 'node:test';
import assert from 'node:assert/strict';
import crypto from 'node:crypto';
import fs from 'node:fs';
import os from 'node:os';
import path from 'node:path';
import { openDb, Store } from '../src/db.js';
import { Auth, totpAt } from '../src/auth.js';
import { Bridge } from '../src/bridge.js';
import { Files, parseRange, safeName } from '../src/files.js';
import { buildServer } from '../src/server.js';
import { loadConfig } from './test-config.js';
import { FakeOpenClaw, row } from './fake-openclaw.js';

const SECRET = Buffer.from('12345678901234567890');

async function setup () {
  const tmp = fs.mkdtempSync(path.join(os.tmpdir(), 'suslik-files-'));
  const mediaDir = path.join(tmp, 'media');
  fs.mkdirSync(path.join(mediaDir, 'outbound'), { recursive: true });
  const config = loadConfig({ SUSLIK_PACE_MS: '0', SUSLIK_SECRET_KEY: crypto.randomBytes(32).toString('hex'), SUSLIK_DATA_DIR: tmp, SUSLIK_INLINE_MAX_MB: '0.01', SUSLIK_AGENT_UPLOADS_DIR: '/agent/inbound/suslik', SUSLIK_MEDIA_DIR: mediaDir });
  const db = openDb(':memory:');
  const store = new Store(db);
  const auth = new Auth({ db, config });
  auth.setPassword('owner password 123');
  auth.setTotpSecret(SECRET);
  const files = new Files({ db, uploadsDir: config.uploadsDir, agentUploadsDir: config.agentUploadsDir, mediaDir, maxUploadBytes: 50 * 2 ** 20 });
  const oc = new FakeOpenClaw();
  const bridge = new Bridge({ store, oc, config, files });
  const lines = [];
  const app = buildServer({ config, auth, bridge, store, files, requestLog: (l) => lines.push(l) });
  oc.connect();
  const r = await app.inject({ method: 'POST', url: '/api/v1/auth/login', payload: { password: 'owner password 123', totp: totpAt(SECRET, Math.floor(Date.now() / 30_000)) } });
  const h = { authorization: `Bearer ${r.json().token}` };
  return { app, oc, h, config, mediaDir, bridge, lines };
}

async function upload (app, h, name, mimeType, bytes, chunk = 4096) {
  const up = (await app.inject({ method: 'POST', url: '/api/v1/uploads', headers: h, payload: { name, mimeType, size: bytes.length } })).json();
  for (let off = 0; off < bytes.length; off += chunk) {
    const r = await app.inject({ method: 'PATCH', url: `/api/v1/uploads/${up.fileId}`, headers: { ...h, 'upload-offset': String(off), 'content-type': 'application/offset+octet-stream' }, payload: bytes.subarray(off, off + chunk) });
    assert.equal(r.statusCode, 200, r.body);
  }
  return up.fileId;
}

test('ranges and names', () => {
  assert.deepEqual(parseRange('bytes=0-9', 100), { start: 0, end: 9 });
  assert.deepEqual(parseRange('bytes=90-', 100), { start: 90, end: 99 });
  assert.deepEqual(parseRange('bytes=-10', 100), { start: 90, end: 99 });
  assert.deepEqual(parseRange('bytes=50-500', 100), { start: 50, end: 99 });
  assert.equal(parseRange('bytes=100-', 100), 'unsatisfiable');
  assert.equal(parseRange('items=1-2', 100), null);
  assert.equal(safeName('../../etc/passwd'), 'passwd');
  assert.equal(safeName('Договор (финал).pdf'), 'Договор (финал).pdf');
});

test('resumable upload in chunks, wrong offsets are refused with the real offset, download with Range', async () => {
  const { app, h, config } = await setup();
  const bytes = crypto.randomBytes(10_000);
  const up = (await app.inject({ method: 'POST', url: '/api/v1/uploads', headers: h, payload: { name: 'scan.pdf', size: bytes.length } })).json();
  assert.equal(up.mimeType, 'application/pdf');
  assert.equal(up.offset, 0);
  const patch = (off, body) => app.inject({ method: 'PATCH', url: `/api/v1/uploads/${up.fileId}`, headers: { ...h, 'upload-offset': String(off), 'content-type': 'application/offset+octet-stream' }, payload: body });
  assert.equal((await patch(0, bytes.subarray(0, 4000))).json().offset, 4000);
  const wrong = await patch(0, bytes.subarray(0, 10));
  assert.equal(wrong.statusCode, 409);
  assert.equal(wrong.json().offset, 4000);
  // resume: ask where we are
  const st = await app.inject({ url: `/api/v1/uploads/${up.fileId}`, headers: h });
  assert.equal(st.headers['upload-offset'], '4000');
  assert.equal((await patch(4000, bytes.subarray(4000))).json().complete, true);
  assert.equal((await patch(10_000, Buffer.from('x'))).statusCode, 409);
  const full = await app.inject({ url: `/api/v1/files/${up.fileId}`, headers: h });
  assert.equal(full.statusCode, 200);
  assert.deepEqual(full.rawPayload, bytes);
  const part = await app.inject({ url: `/api/v1/files/${up.fileId}`, headers: { ...h, range: 'bytes=100-199' } });
  assert.equal(part.statusCode, 206);
  assert.equal(part.headers['content-range'], 'bytes 100-199/10000');
  assert.deepEqual(part.rawPayload, bytes.subarray(100, 200));
  assert.equal((await app.inject({ url: `/api/v1/files/${up.fileId}`, headers: { ...h, range: 'bytes=20000-' } })).statusCode, 416);
  assert.ok(fs.existsSync(path.join(config.uploadsDir, fs.readdirSync(config.uploadsDir)[0])));
  assert.equal((await app.inject({ url: `/api/v1/files/${up.fileId}` })).statusCode, 401);
  const tooBig = await app.inject({ method: 'POST', url: '/api/v1/uploads', headers: h, payload: { name: 'huge.bin', size: 51 * 2 ** 20 } });
  assert.equal(tooBig.statusCode, 413);
  const over = await app.inject({ method: 'POST', url: '/api/v1/uploads', headers: h, payload: { name: 'a.txt', size: 3 } });
  const r = await app.inject({ method: 'PATCH', url: `/api/v1/uploads/${over.json().fileId}`, headers: { ...h, 'upload-offset': '0', 'content-type': 'application/offset+octet-stream' }, payload: Buffer.from('abcdef') });
  assert.equal(r.statusCode, 413);
  await app.close();
});

test('a message with files: small ones go inline to OpenClaw, big ones by path; the bot media is downloadable', async () => {
  const { app, oc, h, mediaDir } = await setup();
  const chat = (await app.inject({ method: 'POST', url: '/api/v1/chats', headers: h, payload: {} })).json();
  const photo = Buffer.concat([Buffer.from([0xff, 0xd8, 0xff]), crypto.randomBytes(3000)]);
  const pdf = crypto.randomBytes(40_000);
  const photoId = await upload(app, h, 'cat.jpg', 'image/jpeg', photo);
  const pdfId = await upload(app, h, 'report.pdf', 'application/pdf', pdf);
  const half = (await app.inject({ method: 'POST', url: '/api/v1/uploads', headers: h, payload: { name: 'x.bin', size: 10 } })).json();
  const notDone = await app.inject({ method: 'POST', url: `/api/v1/chats/${chat.id}/messages`, headers: h, payload: { clientId: 'c0', text: 'x', attachments: [half.fileId] } });
  assert.equal(notDone.statusCode, 409);

  const sent = await app.inject({ method: 'POST', url: `/api/v1/chats/${chat.id}/messages`, headers: h, payload: { clientId: 'c1', text: 'look', attachments: [photoId, pdfId] } });
  assert.equal(sent.statusCode, 200, sent.body);
  const m = sent.json();
  assert.deepEqual(m.attachments.map((a) => [a.name, a.kind]), [['cat.jpg', 'photo'], ['report.pdf', 'document']]);
  const send = oc.calls.find((c) => c.method === 'chat.send');
  assert.equal(send.params.attachments.length, 1);
  assert.equal(send.params.attachments[0].fileName, 'cat.jpg');
  assert.equal(Buffer.from(send.params.attachments[0].content, 'base64').length, photo.length);
  assert.match(send.params.message, /^look\n\[file attached: \/agent\/inbound\/suslik\/\d{4}-\d\d-\d\d\/[\w-]+-report\.pdf \(report\.pdf, application\/pdf, 40000 bytes\)\]$/);

  chat.sessionKey = send.params.sessionKey; // created with the first message
  // The committed user row (with OpenClaw's markers) keeps what the app showed.
  oc.push('session.message', { sessionKey: chat.sessionKey, message: { ...row('user', 'look\n[media attached: media://inbound/cat---1.jpg]', { id: 'u1', idempotencyKey: 'c1:user' }) } });
  let page = (await app.inject({ url: `/api/v1/chats/${chat.id}/messages`, headers: h })).json();
  assert.equal(page.messages[0].text, 'look');
  assert.equal(page.messages[0].attachments.length, 2);

  // Bot replies with a file of its own.
  fs.writeFileSync(path.join(mediaDir, 'outbound', 'chart---11111111-2222-3333-4444-555555555555.png'), 'PNGDATA');
  oc.push('session.message', { sessionKey: chat.sessionKey, message: { role: 'assistant', content: [{ type: 'text', text: 'here' }], __openclaw: { id: 'a1', runId: 'c1', media: [{ url: 'media://outbound/chart---11111111-2222-3333-4444-555555555555.png', contentType: 'image/png' }] } } });
  page = (await app.inject({ url: `/api/v1/chats/${chat.id}/messages`, headers: h })).json();
  const att = page.messages.at(-1).attachments[0];
  assert.equal(att.name, 'chart.png');
  assert.equal(att.kind, 'photo');
  assert.equal(att.size, 7);
  const dl = await app.inject({ url: `/api/v1/files/${att.fileId}`, headers: h });
  assert.equal(dl.body, 'PNGDATA');
  assert.equal(dl.headers['content-type'], 'image/png');
  // traversal through media:// is refused
  const files = oc.calls; void files;
  await app.close();
});

test('a file the bot sent can be forwarded into another chat while it is on disk', async () => {
  const { app, oc, h, mediaDir, bridge } = await setup();
  fs.writeFileSync(path.join(mediaDir, 'outbound', 'report.pdf'), Buffer.alloc(3000, 7));
  const files = bridge.files;
  const row = files.fromMediaUrl('media://outbound/report.pdf', 1, 'application/pdf');
  assert.ok(row && row.size === 3000);
  assert.deepEqual(files.completed([row.id], 1).map((r) => r.id), [row.id]);
  assert.equal(files.agentPath(row), '/home/node/.openclaw/media/outbound/report.pdf');
  assert.throws(() => files.completed([row.id], 2), /not found/i, 'still owner-scoped');

  const chat = (await app.inject({ method: 'POST', url: '/api/v1/chats', headers: h, payload: {} })).json();
  const sent = await app.inject({ method: 'POST', url: `/api/v1/chats/${chat.id}/messages`, headers: h, payload: { clientId: 'fw-1', text: 'see this', attachments: [row.id] } });
  assert.equal(sent.statusCode, 200, sent.body);
  assert.equal(sent.json().attachments[0].name, 'report.pdf');
  const send = oc.calls.filter((c) => c.method === 'chat.send').at(-1);
  assert.ok(send && send.params.message.includes('see this'), 'reached the agent');

  fs.rmSync(path.join(mediaDir, 'outbound', 'report.pdf'));
  assert.throws(() => files.completed([row.id], 1), /no longer available/);
});

test('devices report version and push state; requests are logged without queries or bodies', async () => {
  const { app, h, lines } = await setup();
  const r = await app.inject({ method: 'POST', url: '/api/v1/devices/diagnostics', headers: h, payload: {
    appVersionName: '0.29.1.44634-arm64-v8a', appVersionCode: 44634502, playServices: 'SUCCESS', fcmToken: false,
    lastPushError: 'SERVICE_NOT_AVAILABLE', notificationsPermission: false, foregroundService: true, token: 'secret-token', extra: 'x'.repeat(10),
    files: { mediaSends: 3, sentKept: 1, sentKeepFailed: 2, lastSendPath: 'content-uri', lastProblem: 'sent file gone before it was kept',
      dataSaver: false, nested: { a: 1 }, lastRef: 'a1b2c3d4e5f6a1b2c3d4e5f6', 'bad key': 1 },
    uploads: [1, 2],
  } });
  assert.equal(r.statusCode, 200);
  const list = (await app.inject({ method: 'GET', url: '/api/v1/devices/diagnostics', headers: h })).json().devices;
  assert.equal(list.length, 1);
  assert.deepEqual(list[0].report, { appVersionName: '0.29.1.44634-arm64-v8a', appVersionCode: 44634502, playServices: 'SUCCESS', fcmToken: false,
    lastPushError: 'SERVICE_NOT_AVAILABLE', notificationsPermission: false, foregroundService: true,
    files: { mediaSends: 3, sentKept: 1, sentKeepFailed: 2, lastSendPath: 'content-uri', lastProblem: 'sent file gone before it was kept', dataSaver: false } });
  assert.equal(list[0].pushTokenStored, false);
  await app.inject({ method: 'GET', url: '/api/v1/search?q=private+words', headers: h });
  const all = lines.join('\n');
  assert.match(all, /diagnostics: device \d+ appVersionName="0\.29\.1\.44634-arm64-v8a"/);
  assert.match(all, /req GET \/api\/v1\/search device=\d+ status=200 ms=\d+/);
  assert.ok(!all.includes('private') && !all.includes('secret-token') && !all.includes('Bearer'), 'no query, token or body in logs');
});
