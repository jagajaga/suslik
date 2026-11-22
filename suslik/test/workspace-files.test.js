// SPDX-License-Identifier: AGPL-3.0-only

// Files the bot attaches from its workspace (a reply once named a file the app never showed).
// The reply said MEDIA:/home/node/.openclaw/workspace/project-a/form-fill.js; OpenClaw could not make an
// attachment of a .js (attachment_error unsupported-format) and only named the path in its delivery facts, and
// Suslik read files from OpenClaw's media directory only, so the reply was stored without the file.
// Now a file in a configured root is copied into Suslik once and served like any other.
import { test } from 'node:test';
import assert from 'node:assert/strict';
import crypto from 'node:crypto';
import fs from 'node:fs';
import os from 'node:os';
import path from 'node:path';
import { openDb, Store } from '../src/db.js';
import { Auth, totpAt } from '../src/auth.js';
import { Bridge, displayText, mediaDirectives, rowAttachments } from '../src/bridge.js';
import { Files, parseBotFileRoots } from '../src/files.js';
import { buildServer } from '../src/server.js';
import { loadConfig } from './test-config.js';
import { FakeOpenClaw, row } from './fake-openclaw.js';

const SECRET = Buffer.from('12345678901234567890');
const WS = '/home/node/.openclaw/workspace';
const settle = async () => { for (let i = 0; i < 20; i++) await new Promise((r) => setTimeout(r, 0)); };

async function setup () {
  const tmp = fs.mkdtempSync(path.join(os.tmpdir(), 'suslik-wsfiles-'));
  const mediaDir = path.join(tmp, 'media');
  const workspace = path.join(tmp, 'workspace');
  fs.mkdirSync(path.join(mediaDir, 'outbound'), { recursive: true });
  fs.mkdirSync(path.join(workspace, 'project-a'), { recursive: true });
  const config = loadConfig({
    SUSLIK_PACE_MS: '0', SUSLIK_FILES_RECHECK_MS: '', SUSLIK_SECRET_KEY: crypto.randomBytes(32).toString('hex'), SUSLIK_DATA_DIR: tmp,
    SUSLIK_MEDIA_DIR: mediaDir, SUSLIK_BOT_FILE_ROOTS: `${WS}=${workspace}`, SUSLIK_BOT_FILE_MAX_MB: '1',
  });
  const db = openDb(':memory:');
  const store = new Store(db);
  const auth = new Auth({ db, config });
  auth.setPassword('owner password 123');
  auth.setTotpSecret(SECRET);
  const logs = [];
  const files = new Files({
    db, uploadsDir: config.uploadsDir, mediaDir, maxUploadBytes: 50 * 2 ** 20, botMediaDir: config.botMediaDir,
    botFileRoots: config.botFileRoots, botFileMaxBytes: config.botFileMaxBytes, ownerId: 1, log: (l) => logs.push(l),
  });
  const oc = new FakeOpenClaw();
  const bridge = new Bridge({ store, oc, config, files });
  const app = buildServer({ config, auth, bridge, store, files });
  oc.connect();
  await settle();
  const r = await app.inject({ method: 'POST', url: '/api/v1/auth/login', payload: { password: 'owner password 123', totp: totpAt(SECRET, Math.floor(Date.now() / 30_000)) } });
  const h = { authorization: `Bearer ${r.json().token}` };
  const chat = (await app.inject({ method: 'POST', url: '/api/v1/chats', headers: h, payload: {} })).json();
  const close = async () => { await app.close(); fs.rmSync(tmp, { recursive: true, force: true }); };
  return { tmp, app, oc, bridge, files, h, workspace, mediaDir, logs, chat: store.chatById(chat.id), close };
}

/** The bot's reply as the transcript keeps it (a real reply's shape, invented text). */
function reply (text, { id = 'oc-a1', delivery = [], displayError = false } = {}) {
  return {
    role: 'assistant', content: [{ type: 'text', text }], timestamp: Date.now(), stopReason: 'stop',
    __openclaw: { id, runId: 'r1' },
    ...(delivery.length ? { openclawDelivery: { mediaUrls: delivery } } : {}),
    ...(displayError ? { openclawDisplayContent: [{ type: 'text', text }, { type: 'attachment_error', attachment: { code: 'unsupported-format', kind: 'document', label: 'form-fill.js', mimeType: 'text/javascript' } }] } : {}),
  };
}

async function sync (s, rows) {
  s.oc.histories.set(s.chat.session_key, [row('user', 'give me the script', { id: 'oc-u1' }), ...rows]);
  await s.bridge.syncChat(s.chat);
  await settle();
  return (await s.app.inject({ url: `/api/v1/chats/${s.chat.id}/messages`, headers: s.h })).json().messages;
}

test('a workspace file the bot attaches is copied once, served, and unchanged by later edits or deletes', async () => {
  const s = await setup();
  const file = path.join(s.workspace, 'project-a', 'form-fill.js');
  const original = '(() => { console.table([]); })();\n'.repeat(50);
  fs.writeFileSync(file, original);
  const agentPath = `${WS}/project-a/form-fill.js`;
  const text = `Скрипт приложен файлом.\n\nMEDIA:${agentPath}`;
  let list = await sync(s, [reply(text, { delivery: [agentPath], displayError: true })]);
  const bot = list.find((m) => m.role === 'assistant');
  assert.equal(bot.text, 'Скрипт приложен файлом.', 'the directive is not shown');
  assert.equal(bot.attachments.length, 1, 'one file (the directive and the delivery facts name the same one)');
  const [att] = bot.attachments;
  assert.equal(att.name, 'form-fill.js');
  assert.equal(att.size, Buffer.byteLength(original));
  assert.equal(att.missing, false);
  const dl = await s.app.inject({ url: `/api/v1/files/${att.fileId}`, headers: s.h });
  assert.equal(dl.statusCode, 200);
  assert.equal(dl.body, original);

  // The bot edits, then deletes, the file in its workspace: what was sent stays as it was.
  fs.writeFileSync(file, 'changed');
  list = await sync(s, [reply(text, { delivery: [agentPath], displayError: true })]);
  assert.deepEqual(list.find((m) => m.role === 'assistant').attachments.map((a) => a.fileId), [att.fileId], 'the same row keeps the same copy');
  fs.rmSync(file);
  const again = await s.app.inject({ url: `/api/v1/files/${att.fileId}`, headers: s.h });
  assert.equal(again.body, original, 'the copy is served after the original is gone');
  assert.equal(s.files.row(att.fileId).origin, 'copied');
  assert.deepEqual(s.logs.filter((l) => l.includes('WARN')), [], 'nothing was dropped, so nothing is warned');
  await s.close();
});

test('only files inside the roots: traversal, symlinks out, hidden files, other accounts and oversized files are refused', async () => {
  const s = await setup();
  fs.writeFileSync(path.join(s.tmp, 'secret.txt'), 'top secret');
  fs.writeFileSync(path.join(s.workspace, '.env'), 'KEY=1');
  fs.symlinkSync(path.join(s.tmp, 'secret.txt'), path.join(s.workspace, 'link.txt'));
  fs.symlinkSync(s.tmp, path.join(s.workspace, 'up'));
  fs.writeFileSync(path.join(s.workspace, 'big.bin'), Buffer.alloc(2 * 2 ** 20));
  fs.writeFileSync(path.join(s.workspace, 'ok.txt'), 'fine');
  fs.symlinkSync(path.join(s.workspace, 'ok.txt'), path.join(s.workspace, 'inside-link.txt'));
  const why = (p, userId = 1) => s.files.botFile(p, userId, { rowKey: `k-${p}` });
  assert.match(why(`${WS}/../secret.txt`).why, /outside/);
  assert.match(why(`${WS}/project-a/../../secret.txt`).why, /outside/);
  assert.match(why(`${WS}/link.txt`).why, /outside/, 'a symlink out of the root');
  assert.match(why(`${WS}/up/secret.txt`).why, /outside/, 'a symlinked directory out of the root');
  assert.match(why(`${WS}/.env`).why, /hidden/);
  assert.match(why(`${WS}/big.bin`).why, /larger than 1 MB/);
  assert.match(why(`${WS}`).why, /outside/);
  assert.match(why('/etc/passwd').why, /outside/);
  assert.match(why('project-a/x.js').why, /absolute/);
  assert.match(why('https://example.com/x.js').why, /not a local file/);
  assert.match(why(`${WS}/ok.txt`, 2).why, /not the owner/);
  assert.equal(why(`${WS}/ok.txt`).row.name, 'ok.txt');
  assert.equal(why(`${WS}/inside-link.txt`).row.size, 4, 'a symlink that stays inside is fine');
  assert.equal(why(`file://${WS}/ok.txt`).row.name, 'ok.txt');
  assert.equal(s.files.db.prepare("SELECT COUNT(*) n FROM files WHERE origin = 'copied'").get().n, 3, 'nothing refused was copied');
  assert.deepEqual(fs.readdirSync(s.files.botMediaDir).filter((f) => f.endsWith('.part')), [], 'no partial copies left');
  assert.deepEqual(parseBotFileRoots('/a/=/x, bad, /b=relative,c=/y'), [{ agent: '/a', local: '/x' }]);
  await s.close();
});

test('a MEDIA: directive at the end of a sentence is parsed and taken out of the text; one in code is left alone', async () => {
  const p = `${WS}/project-a/form-fill.js`;
  assert.deepEqual(mediaDirectives(`Скрипт приложен файлом. MEDIA:${p}`), { paths: [p], text: 'Скрипт приложен файлом.' });
  assert.deepEqual(mediaDirectives(`Here it is: MEDIA: ${p}.`).paths, [p], 'a full stop after the path is not part of it');
  assert.deepEqual(mediaDirectives(`MEDIA:${p}`), { paths: [p], text: '' });
  assert.deepEqual(mediaDirectives(`a\nMEDIA:${p}\nb`), { paths: [p], text: 'a\nb' });
  assert.deepEqual(mediaDirectives(`**Файл:** MEDIA:${p}`).paths, [p]);
  // Not directives: inside a word, mid-line, in a code span, in a fenced block.
  const examples = [
    `SOCIALMEDIA:${p}`,
    `MEDIA:${p} and more words`,
    `Write \`MEDIA:${p}\` on its own line.`,
    `Например: \`echo MEDIA:${p}\``,
    `\`\`\`\nMEDIA:${p}\n\`\`\``,
    `~~~md\nsay: MEDIA:${p}\n~~~`,
  ];
  for (const t of examples) assert.deepEqual(mediaDirectives(t), { paths: [], text: t }, t);
  assert.equal(displayText(`Готово. MEDIA:${p}`), 'Готово.');
  assert.equal(displayText(`\`\`\`\nMEDIA:${p}\n\`\`\``), `\`\`\`\nMEDIA:${p}\n\`\`\``);

  const s = await setup();
  fs.writeFileSync(path.join(s.workspace, 'project-a', 'form-fill.js'), 'x();');
  const list = await sync(s, [
    reply(`Скрипт приложен файлом \`form-fill.js\`. MEDIA:${p}`, { id: 'oc-inline' }),
    reply(`Пример:\n\`\`\`\nMEDIA:${p}\n\`\`\``, { id: 'oc-code' }),
  ]);
  const [inline, code] = list.filter((m) => m.role === 'assistant');
  assert.equal(inline.text, 'Скрипт приложен файлом `form-fill.js`.');
  assert.deepEqual(inline.attachments.map((a) => a.name), ['form-fill.js']);
  assert.equal(code.attachments.length, 0, 'a directive in a code block attaches nothing');
  assert.ok(code.text.includes(`MEDIA:${p}`), 'and stays in the text');
  await s.close();
});

test('a file that cannot be attached is warned about once (name only, no path) and the reply is still stored', async () => {
  const s = await setup();
  const gone = `${WS}/project-a/gone.js`;
  const list = await sync(s, [reply(`Вот файл.\nMEDIA:${gone}`, { delivery: [gone], displayError: true })]);
  const bot = list.find((m) => m.role === 'assistant');
  assert.equal(bot.text, 'Вот файл.');
  assert.deepEqual(bot.attachments, []);
  const warns = () => s.logs.filter((l) => l.includes('WARN'));
  assert.ok(warns().some((l) => l.includes('"gone.js"') && l.includes('file not found')), warns().join('\n'));
  assert.ok(warns().some((l) => l.includes('unsupported-format')), 'OpenClaw\'s own attachment error is reported too');
  assert.ok(warns().every((l) => !l.includes('/home/node') && !l.includes(s.tmp)), 'no paths in the log');
  const n = warns().length;
  await sync(s, [reply(`Вот файл.\nMEDIA:${gone}`, { delivery: [gone], displayError: true })]);
  assert.equal(warns().length, n, 'the same row read again is not warned again');

  // Another account's rows: warned without the name.
  const before = s.logs.length;
  rowAttachments(reply(`MEDIA:${WS}/private-name.pdf`, { id: 'oc-other' }), s.files, 2);
  assert.ok(s.logs.slice(before).length >= 1 && s.logs.slice(before).every((l) => !l.includes('private-name')));
  await s.close();
});

test('a file OpenClaw attached as managed media is not copied again from its workspace path', async () => {
  const s = await setup();
  fs.writeFileSync(path.join(s.workspace, 'plan.pdf'), '%PDF-1.7 edited later');
  const id = 'eea147c9-ad1d-44a3-b184-0346d9a2130d';
  const r = reply('PDF готов.', { delivery: [`${WS}/plan.pdf`] });
  r.openclawDisplayContent = [{ type: 'text', text: 'PDF готов.' }, {
    type: 'attachment',
    attachment: { artifactId: `artifact_managed_media_${id}`, url: `/api/chat/media/outgoing/${encodeURIComponent(s.chat.session_key)}/${id}/full`, kind: 'document', label: 'plan.pdf', mimeType: 'application/pdf', sizeBytes: 10 },
  }];
  s.files.fetchManaged = async () => new Response('%PDF-1.7\n', { status: 200 });
  const atts = rowAttachments(r, s.files, 1);
  assert.deepEqual(atts.map((a) => a.name), ['plan.pdf']);
  assert.equal(s.files.row(atts[0].fileId).origin, 'managed');
  assert.equal(s.files.db.prepare("SELECT COUNT(*) n FROM files WHERE origin = 'copied'").get().n, 0);
  await s.close();
});

test('resync reads a chat again and attaches the files its earlier replies named', async () => {
  const s = await setup();
  const agentPath = `${WS}/project-a/form-fill.js`;
  const rows = [row('user', 'give me the script', { id: 'oc-u1' }), reply(`Скрипт приложен файлом.\n\nMEDIA:${agentPath}`, { delivery: [agentPath] })];
  s.oc.histories.set(s.chat.session_key, rows);
  await s.bridge.syncChat(s.chat); // the file is not there yet (as before the fix: not attached)
  assert.equal(s.bridge.store.lastMessage(s.chat.id).attachments, '[]');
  fs.writeFileSync(path.join(s.workspace, 'project-a', 'form-fill.js'), 'x();');
  const events = [];
  s.bridge.on('message', (m) => events.push(m));
  const out = await s.bridge.resyncChat(s.chat.id, 50);
  assert.deepEqual(out.messagesWithFiles, { before: 0, after: 1 });
  const msg = s.bridge.store.lastMessage(s.chat.id);
  assert.deepEqual(JSON.parse(msg.attachments).map((a) => a.name), ['form-fill.js']);
  assert.ok(events.some((m) => m.id === msg.id && m.attachments.length === 1), 'the apps are told');
  await assert.rejects(s.bridge.resyncChat(99999), /Chat not found/);
  await s.close();
});

test('a file OpenClaw could not attach (attachment_error, name only) is found in the stored row and attached', async () => {
  const { DatabaseSync } = await import('node:sqlite');
  const zlib = await import('node:zlib');
  const { RawTranscript } = await import('../src/transcript-raw.js');
  const s = await setup();
  const agentPath = `${WS}/project-a/form-fill.js`;
  fs.writeFileSync(path.join(s.workspace, 'project-a', 'form-fill.js'), 'fill();');
  // OpenClaw's agent database: the row as stored has the directive and the delivery facts (compressed, as live).
  const dbFile = path.join(s.tmp, 'openclaw-agent.sqlite');
  const adb = new DatabaseSync(dbFile);
  adb.exec('CREATE TABLE transcript_event_identities (session_id TEXT, event_id TEXT, seq INTEGER); CREATE TABLE transcript_events (session_id TEXT, seq INTEGER, event_json TEXT, event_zstd BLOB)');
  const stored = { type: 'message', id: 'oc-79', message: { role: 'assistant', content: [{ type: 'text', text: `Скрипт приложен файлом.\n\nMEDIA:${agentPath}` }], openclawDelivery: { mediaUrls: [agentPath] } } };
  adb.prepare('INSERT INTO transcript_event_identities VALUES (?, ?, ?)').run('s1', 'oc-79', 589);
  adb.prepare('INSERT INTO transcript_events VALUES (?, ?, NULL, ?)').run('s1', 589, zlib.zstdCompressSync(Buffer.from(JSON.stringify(stored))));
  adb.close();
  const raw = new RawTranscript({ file: dbFile });
  let reads = 0;
  s.files.rawMessage = (id) => { reads++; return raw.message(id); };
  // What chat.history shows: the directive is gone, only OpenClaw's error with the file's name.
  const shown = {
    role: 'assistant', content: [{ type: 'text', text: 'Скрипт приложен файлом.' }, { type: 'attachment_error', attachment: { code: 'unsupported-format', kind: 'document', label: 'form-fill.js', mimeType: 'text/javascript' } }],
    timestamp: Date.now(), __openclaw: { id: 'oc-79', runId: 'r1' },
  };
  const list = await sync(s, [shown]);
  const bot = list.find((m) => m.role === 'assistant');
  assert.deepEqual(bot.attachments.map((a) => a.name), ['form-fill.js']);
  assert.equal(bot.text, 'Скрипт приложен файлом.');
  assert.deepEqual(s.logs.filter((l) => l.includes('WARN')), []);
  assert.equal(raw.message('missing-id'), null);
  assert.equal(new RawTranscript({ file: path.join(s.tmp, 'none.sqlite') }).message('oc-79'), null, 'no database: nothing, no throw');
  // A row without an error never reads the stored row.
  const before = reads;
  rowAttachments(reply('Просто текст.', { id: 'oc-plain' }), s.files, 1);
  assert.equal(reads, before);
  await s.close();
});

test('resync pages back through the history and updates only messages Suslik already has', async () => {
  const s = await setup();
  const agentPath = `${WS}/project-a/form-fill.js`;
  const filler = (i) => ({ role: 'toolResult', content: [{ type: 'text', text: `tool ${i}` }], __openclaw: { id: `t${i}` } });
  const history = [row('user', 'give me the script', { id: 'oc-u1' }), reply(`Готово.\nMEDIA:${agentPath}`, { id: 'oc-old' }), ...Array.from({ length: 250 }, (_, i) => filler(i))];
  s.oc.histories.set(s.chat.session_key, history);
  await s.bridge.syncChat(s.chat, 1000);
  const count = () => s.bridge.store.db.prepare('SELECT COUNT(*) n FROM messages WHERE chat_id = ?').get(s.chat.id).n;
  const n = count();
  // The old reply is older than the newest page; a row Suslik never stored stays out.
  s.oc.histories.set(s.chat.session_key, [reply('never stored', { id: 'oc-unknown' }), ...history]);
  fs.writeFileSync(path.join(s.workspace, 'project-a', 'form-fill.js'), 'x();');
  const pages = [];
  const request = s.oc.request.bind(s.oc);
  s.oc.request = (m, p) => { if (m === 'chat.history') pages.push(p.offset); return request(m, p); };
  const out = await s.bridge.resyncChat(s.chat.id, 2000);
  assert.deepEqual(pages, [0, 200, 253], 'paged back until an empty page: the reply is older than the newest 200 rows');
  assert.equal(out.read, 253);
  assert.equal(out.messagesWithFiles.after, 1);
  assert.equal(count(), n, 'nothing added');
  await s.close();
});
