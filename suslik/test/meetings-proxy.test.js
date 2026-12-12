// SPDX-License-Identifier: AGPL-3.0-only
import { test } from 'node:test';
import assert from 'node:assert/strict';
import http from 'node:http';
import crypto from 'node:crypto';
import fs from 'node:fs';
import os from 'node:os';
import path from 'node:path';
import { openDb, Store } from '../src/db.js';
import { Auth, totpAt } from '../src/auth.js';
import { Bridge } from '../src/bridge.js';
import { buildServer } from '../src/server.js';
import { loadConfig } from './test-config.js';
import { FakeOpenClaw } from './fake-openclaw.js';
import { execFileSync } from 'node:child_process';

const SECRET = Buffer.from('12345678901234567890');

/** A real voice sample as the meetings service serves it with ?format=m4a (AAC in MP4, index first); null without ffmpeg. */
const SAMPLE = (() => {
  try {
    const dir = fs.mkdtempSync(path.join(os.tmpdir(), 'suslik-sample-'));
    const f = path.join(dir, 's.m4a');
    execFileSync('ffmpeg', ['-v', 'error', '-f', 'lavfi', '-i', 'sine=frequency=330:duration=3', '-ac', '1', '-c:a', 'aac', '-b:a', '48k', '-movflags', '+faststart', f]);
    return fs.readFileSync(f);
  } catch { return null; }
})();

/** What ffmpeg decodes from these bytes (every frame; a broken file throws): codec and duration. */
function decode (bytes) {
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), 'suslik-got-'));
  const f = path.join(dir, 'got.m4a');
  fs.writeFileSync(f, bytes);
  execFileSync('ffmpeg', ['-v', 'error', '-xerror', '-i', f, '-f', 'null', '-']);
  const j = JSON.parse(execFileSync('ffprobe', ['-v', 'error', '-show_entries', 'format=duration:stream=codec_name', '-of', 'json', f]).toString());
  return { codec: j.streams[0].codec_name, duration: Number(j.format.duration) };
}

/** A stand-in for the meetings service: records what reached it, answers like it. */
function fakeMeetings () {
  const seen = [];
  const slow = [];
  const server = http.createServer((req, res) => {
    const chunks = [];
    req.on('data', (c) => chunks.push(c));
    req.on('end', () => {
      const body = Buffer.concat(chunks);
      seen.push({ method: req.method, url: req.url, headers: req.headers, body });
      if (req.url.startsWith('/speedtest')) {
        if (!/[?&]k=good/.test(req.url)) { res.writeHead(403); res.end('{"detail":"expired"}'); return; }
        if (req.method === 'GET') { res.writeHead(200, { 'content-type': 'text/html' }); res.end('<script>const up = "/speedtest/up?k=" + 1;</script>'); return; }
        res.writeHead(200, { 'content-type': 'application/json' }); res.end(JSON.stringify({ bytes: body.length })); return;
      }
      if (req.headers.authorization !== 'Bearer ms-secret') { res.writeHead(401); res.end('{"detail":"bad token"}'); return; }
      if (req.method === 'POST' && req.url === '/v1/speedtest/link') { res.writeHead(200, { 'content-type': 'application/json' }); res.end('{"url":"http://meetings:8000/speedtest?k=good","expires":123}'); return; }
      if (req.method === 'POST' && req.url === '/v1/discussions') {
        const ids = JSON.parse(body.toString()).recording_ids;
        res.writeHead(200, { 'content-type': 'application/json' }); res.end(JSON.stringify({ start_payload: 'd_abc', recordings: ids.map((id) => ({ id, title: `T ${id}` })) })); return;
      }
      if (req.method === 'POST' && /^\/v1\/discussions\/d_abc\/thread$/.test(req.url)) { res.writeHead(200, { 'content-type': 'application/json' }); res.end('{"ok":true}'); return; }
      if (req.method === 'GET' && req.url.startsWith('/v1/discussions/threads/')) {
        res.writeHead(200, { 'content-type': 'application/json' });
        res.end(JSON.stringify({ recordings: ['rec-aaaaaaaa', 'rec-bbbbbbbb'].map((id) => ({ id, title: `T ${id}`, meeting_start: '2026-10-30T09:00:00', duration_s: 600, description: `about ${id}` })) })); return;
      }
      const det = /^\/v1\/recordings\/(rec-[a-z]+)\/detail$/.exec(req.url);
      if (det) { res.writeHead(200, { 'content-type': 'application/json' }); res.end(JSON.stringify({ speakers: [], turns: [{ speaker: 0, start: 5, end: 9, text: `words of ${det[1]}` }] })); return; }
      if (SAMPLE && req.url === '/v1/voices/voice-0001/sample?format=m4a') { // as uvicorn's FileResponse answers it
        const m = /bytes=(\d+)-(\d*)/.exec(req.headers.range || '');
        if (m) {
          const a = Number(m[1]); const b = m[2] ? Number(m[2]) : SAMPLE.length - 1;
          res.writeHead(206, { 'content-type': 'audio/mp4', 'accept-ranges': 'bytes', 'content-range': `bytes ${a}-${b}/${SAMPLE.length}`, 'content-length': b - a + 1 });
          res.end(SAMPLE.subarray(a, b + 1)); return;
        }
        res.writeHead(200, { 'content-type': 'audio/mp4', 'accept-ranges': 'bytes', 'content-length': SAMPLE.length, etag: '"s1"' });
        res.end(SAMPLE); return;
      }
      if (req.url === '/v1/recordings') { res.writeHead(200, { 'content-type': 'application/json', 'content-length': 28 }); res.end('{"recordings":[{"id":"r1"}]}'); return; }
      // A long recording: the first bytes now, the rest when the test says (held open until then).
      if (req.url === '/v1/recordings/r1/long-audio') {
        res.writeHead(200, { 'content-type': 'audio/mp4' });
        res.write('first');
        slow.push(() => res.end('rest'));
        return;
      }
      if (req.url.startsWith('/v1/recordings/r1/audio')) {
        const audio = Buffer.from('0123456789');
        // Its own validator for a media file, as Starlette's FileResponse has.
        if (req.headers['if-none-match'] === '"audio-v1"') { res.writeHead(304, { etag: '"audio-v1"' }); res.end(); return; }
        const m = /bytes=(\d+)-(\d+)/.exec(req.headers.range || '');
        if (m) {
          const a = Number(m[1]), b = Number(m[2]);
          res.writeHead(206, { 'content-type': 'audio/mp4', 'content-range': `bytes ${a}-${b}/10`, 'accept-ranges': 'bytes' });
          res.end(audio.subarray(a, b + 1));
        } else { res.writeHead(200, { 'content-type': 'audio/mp4', etag: '"audio-v1"' }); res.end(audio); }
        return;
      }
      // voice tasks, as the meetings service's voice_tasks.py answers them
      const naming = /^\/v1\/(?:recordings\/[^/]+\/speakers\/\d+|voices\/[^/]+)\/(name|not|merge)(\?async=true)?$/.exec(req.url);
      if (req.method === 'POST' && naming) {
        if (!naming[2]) { res.writeHead(200, { 'content-type': 'application/json' }); res.end('{"relabelled":2}'); return; }
        const id = `vt-${seen.filter((s) => /async=true/.test(s.url)).length}`;
        res.writeHead(202, { 'content-type': 'application/json' });
        res.end(JSON.stringify({ id, kind: naming[1], voice: null, status: 'running', steps: [{ key: 'saving', state: 'running', done: 0, total: 0 }], matches: [] })); return;
      }
      if (req.method === 'GET' && req.url === '/v1/voices/tasks') {
        res.writeHead(200, { 'content-type': 'application/json' });
        res.end(JSON.stringify({ tasks: [{ id: 'vt-2', status: 'running' }, { id: 'vt-1', status: 'done' }, { id: 'vt-other', status: 'done' }] })); return;
      }
      const task = /^\/v1\/voices\/tasks\/([^/]+)$/.exec(req.url);
      if (req.method === 'GET' && task) {
        if (task[1] === 'vt-gone') { res.writeHead(404, { 'content-type': 'application/json' }); res.end('{"detail":"unknown task"}'); return; }
        res.writeHead(200, { 'content-type': 'application/json' });
        res.end(JSON.stringify({ id: task[1], status: 'running', voice: 'voice-0007', steps: [{ key: 'relabelling', state: 'running', done: 1, total: 4 }] })); return;
      }
      if (/^\/v1\/people\/p_1(\/not-person)?$/.test(req.url)) { res.writeHead(200, { 'content-type': 'application/json' }); res.end('{"id":"p_1"}'); return; }
      if (req.method === 'POST' && req.url === '/v1/uploads') { res.writeHead(201, { location: '/v1/uploads/abc', 'tus-resumable': '1.0.0', 'upload-offset': '0' }); res.end(); return; }
      if (req.method === 'PATCH' && req.url === '/v1/uploads/abc') {
        res.writeHead(204, { 'upload-offset': String(Number(req.headers['upload-offset']) + body.length), 'tus-resumable': '1.0.0' }); res.end(); return;
      }
      res.writeHead(404); res.end();
    });
  });
  return { server, seen, slow };
}

async function setup ({ graphs = null } = {}) {
  const fake = fakeMeetings();
  await new Promise((r) => fake.server.listen(0, '127.0.0.1', r));
  const tmp = fs.mkdtempSync(path.join(os.tmpdir(), 'suslik-ms-'));
  const config = loadConfig({ SUSLIK_PACE_MS: '0', SUSLIK_SECRET_KEY: crypto.randomBytes(32).toString('hex'), SUSLIK_DATA_DIR: tmp,
    SUSLIK_MEETINGS_URL: `http://127.0.0.1:${fake.server.address().port}`, SUSLIK_MEETINGS_TOKEN: 'ms-secret', SUSLIK_BASE_PATH: '/secure/suslik-app' });
  const db = openDb(':memory:');
  const store = new Store(db);
  const auth = new Auth({ db, config });
  auth.setPassword('owner password 123');
  auth.setTotpSecret(SECRET);
  const oc = new FakeOpenClaw();
  const bridge = new Bridge({ store, oc, config });
  const app = buildServer({ config, auth, bridge, store, graphs });
  const r = await app.inject({ method: 'POST', url: '/api/v1/auth/login', payload: { password: 'owner password 123', totp: totpAt(SECRET, Math.floor(Date.now() / 30_000)) } });
  const h = { authorization: `Bearer ${r.json().token}` };
  const test = auth.createTestUser('t');
  const testToken = auth.issueToken('probe', test.id, { account: 't', method: 'password' }).token;
  return { app, fake, h, testToken, oc, store };
}

test('POST /api/v1/discussions: several meetings become one chat with their context, through the meetings service with its token', async (t) => {
  const { app, fake, h, testToken, oc, store } = await setup();
  t.after(() => fake.server.close());
  oc.connect();
  await new Promise((r) => setTimeout(r, 10));
  const payload = { recordingIds: ['rec-aaaaaaaa', 'rec-bbbbbbbb'], lang: 'ru' };
  assert.equal((await app.inject({ method: 'POST', url: '/api/v1/discussions', payload })).statusCode, 401);
  assert.equal((await app.inject({ method: 'POST', url: '/api/v1/discussions', headers: { authorization: `Bearer ${testToken}` }, payload })).statusCode, 403, 'owner only');
  const r = await app.inject({ method: 'POST', url: '/api/v1/discussions', headers: h, payload });
  assert.equal(r.statusCode, 200, r.body);
  const chat = r.json();
  assert.deepEqual(chat.meetingIds, ['rec-aaaaaaaa', 'rec-bbbbbbbb']);
  assert.equal(chat.context.meetings, 2);
  assert.equal(chat.context.trimmed, false);
  assert.match(chat.lastMessage.text, /^📎 \*\*Context: 2 meetings\*\*\n\n1\. \[T rec-aaaaaaaa\]\(suslik:\/\/meeting\/rec-aaaaaaaa\) — Oct 30 · 10 min/, 'an older app\'s lang: "ru" gets English');
  assert.ok(fake.seen.filter((s) => /\/detail$/.test(s.url)).every((s) => s.headers.authorization === 'Bearer ms-secret'));
  const ctx = store.chatById(chat.id).meeting_context;
  assert.match(ctx, /about rec-aaaaaaaa[\s\S]*\[0:05\] Speaker 0: words of rec-aaaaaaaa[\s\S]*words of rec-bbbbbbbb/);
  const list = await app.inject({ method: 'GET', url: '/api/v1/chats', headers: h });
  assert.ok(list.json().chats.some((c) => c.id === chat.id), 'shown in the chats list');
  assert.equal((await app.inject({ method: 'POST', url: '/api/v1/discussions', headers: h, payload: { recordingIds: [] } })).statusCode, 400);
});

test('meetings proxy: Suslik auth outside, the meetings service\'s token inside, Range and tus pass through', async (t) => {
  const { app, fake, h, testToken } = await setup();
  t.after(() => fake.server.close());

  assert.equal((await app.inject({ method: 'GET', url: '/api/v1/meetings/v1/recordings' })).statusCode, 401, 'no Suslik token, no meetings');
  assert.equal((await app.inject({ method: 'GET', url: '/api/v1/meetings/v1/recordings', headers: { authorization: `Bearer ${testToken}` } })).statusCode, 403, 'owner only');

  const list = await app.inject({ method: 'GET', url: '/api/v1/meetings/v1/recordings', headers: h });
  assert.equal(list.statusCode, 200);
  assert.deepEqual(list.json(), { recordings: [{ id: 'r1' }] });
  assert.equal(fake.seen.at(-1).headers.authorization, 'Bearer ms-secret', "the gateway swaps in the meetings service's token");
  assert.ok(!JSON.stringify(list.headers).includes('ms-secret'), 'never handed to the app');

  const part = await app.inject({ method: 'GET', url: '/api/v1/meetings/v1/recordings/r1/audio', headers: { ...h, range: 'bytes=2-5' } });
  assert.equal(part.statusCode, 206);
  assert.equal(part.headers['content-range'], 'bytes 2-5/10');
  assert.equal(part.body, '2345');

  const created = await app.inject({ method: 'POST', url: '/api/v1/meetings/v1/uploads', headers: { ...h, host: 'suslik.example.com', 'x-forwarded-proto': 'https', 'tus-resumable': '1.0.0', 'upload-length': '6', 'upload-metadata': 'filename dGVzdC5tNGE=' } });
  assert.equal(created.statusCode, 201);
  assert.equal(created.headers.location, 'https://suslik.example.com/secure/suslik-app/api/v1/meetings/v1/uploads/abc',
    'tus Location points back through the proxy, absolute (the uploader appends a relative one to its own base)');
  assert.equal(fake.seen.at(-1).headers['upload-length'], '6');

  const chunk = await app.inject({ method: 'PATCH', url: '/api/v1/meetings/v1/uploads/abc', headers: { ...h, 'tus-resumable': '1.0.0', 'upload-offset': '0', 'content-type': 'application/offset+octet-stream' }, payload: Buffer.from('abcdef') });
  assert.equal(chunk.statusCode, 204);
  assert.equal(chunk.headers['upload-offset'], '6');
  assert.equal(fake.seen.at(-1).body.toString(), 'abcdef', 'the raw chunk reached the meetings service');

});

test('meetings proxy: JSON reads revalidate at the gateway (ETag, 304, compressed); media keep the meetings service\'s own validator', async (t) => {
  const { app, fake, h } = await setup();
  t.after(() => fake.server.close());
  const call = (url, headers = {}) => app.inject({ method: 'GET', url: `/api/v1/meetings${url}`, headers: { ...h, ...headers } });

  const list = await call('/v1/recordings');
  assert.equal(list.statusCode, 200);
  assert.match(list.headers.etag, /^W\//, 'the gateway validates the JSON: the meetings service has no ETags of its own');
  assert.equal(list.headers['cache-control'], 'private, no-cache');
  const again = await call('/v1/recordings', { 'if-none-match': list.headers.etag });
  assert.equal(again.statusCode, 304);
  assert.equal(again.rawPayload.length, 0);
  assert.equal(again.headers.etag, list.headers.etag);
  assert.equal(again.headers['content-length'], undefined, "not the meetings service's length of the body it did not send");
  assert.equal(fake.seen.at(-1).headers['if-none-match'], list.headers.etag, 'still passed on: a meetings service that validates may answer itself');

  const detail = await call('/v1/recordings/rec-abc/detail', { 'accept-encoding': 'gzip' });
  assert.equal(detail.statusCode, 200);
  assert.ok(detail.headers.etag);
  assert.equal(Number(detail.headers['content-length'] ?? detail.rawPayload.length), detail.rawPayload.length, 'no stale upstream length');
  assert.deepEqual(detail.json().turns[0].text, 'words of rec-abc');

  const audio = await call('/v1/recordings/r1/audio');
  assert.equal(audio.statusCode, 200);
  assert.equal(audio.headers.etag, '"audio-v1"', "the media file's own validator, not a gateway hash");
  assert.equal(audio.body, '0123456789');
  const audio304 = await call('/v1/recordings/r1/audio', { 'if-none-match': '"audio-v1"' });
  assert.equal(audio304.statusCode, 304, 'answered by the meetings service and passed through');
  assert.equal(audio304.headers.etag, '"audio-v1"');
  const part = await call('/v1/recordings/r1/audio', { range: 'bytes=1-3', 'if-none-match': list.headers.etag });
  assert.equal(part.statusCode, 206);
  assert.equal(part.body, '123');
  assert.equal(part.headers.etag, undefined);
});

test('meetings proxy: media stream through as they come, never held back to be validated', async (t) => {
  const { app, fake, h } = await setup();
  t.after(() => fake.server.close());
  await app.listen({ port: 0, host: '127.0.0.1' });
  t.after(() => app.close());
  const res = await new Promise((resolve, reject) => {
    const req = http.get(`http://127.0.0.1:${app.server.address().port}/api/v1/meetings/v1/recordings/r1/long-audio`, { headers: h }, resolve);
    req.on('error', reject);
  });
  assert.equal(res.statusCode, 200, 'the answer started while the meetings service is still sending');
  const first = await new Promise((resolve) => res.once('data', resolve));
  assert.equal(first.toString(), 'first');
  fake.slow.forEach((end) => end());
  let rest = '';
  for await (const c of res) rest += c;
  assert.equal(rest, 'rest');
});

test('meetings proxy: a change to the people registry drops the cached graphs, a read or a refused change does not', async (t) => {
  let forgot = 0;
  const graphs = { enabled: false, forget: () => { forgot += 1; } };
  const { app, fake, h } = await setup({ graphs });
  t.after(() => fake.server.close());
  const call = (method, url, payload) => app.inject({ method, url: `/api/v1/meetings${url}`, headers: h, ...(payload ? { payload } : {}) });
  assert.equal((await call('GET', '/v1/people/p_1')).statusCode, 200);
  assert.equal((await call('POST', '/v1/people/p_2/not-person', { what: 'bot' })).statusCode, 404);
  assert.equal(forgot, 0);
  assert.equal((await call('POST', '/v1/people/p_1/not-person', { what: 'bot' })).statusCode, 200);
  assert.equal(forgot, 1);
  assert.equal((await call('DELETE', '/v1/people/p_1/not-person')).statusCode, 200);
  assert.equal(forgot, 2);
  assert.equal((await call('GET', '/v1/recordings')).statusCode, 200);
  assert.equal(forgot, 2);
});

test('meetings proxy: a write retried with its Idempotency-Key reaches the meetings service once', async (t) => {
  const { app, fake, h } = await setup();
  t.after(() => fake.server.close());
  const key = crypto.randomUUID();
  const call = () => app.inject({ method: 'POST', url: '/api/v1/meetings/v1/people/p_1/not-person', headers: { ...h, 'content-type': 'application/json', 'idempotency-key': key }, payload: { what: 'bot' } });
  const first = await call();
  assert.equal(first.statusCode, 200);
  const again = await call();
  assert.equal(again.statusCode, 200);
  assert.equal(again.headers['idempotent-replayed'], 'true');
  assert.deepEqual(again.json(), first.json());
  assert.equal(fake.seen.filter((s) => s.url === '/v1/people/p_1/not-person').length, 1);
});

test('meetings proxy: speed test link for the phone browser, key only, no tokens on the way', async (t) => {
  const { app, fake, h, testToken } = await setup();
  t.after(() => fake.server.close());
  assert.equal((await app.inject({ method: 'POST', url: '/api/v1/meetings/v1/speedtest/link' })).statusCode, 401, 'the link needs the session');
  assert.equal((await app.inject({ method: 'POST', url: '/api/v1/meetings/v1/speedtest/link', headers: { authorization: `Bearer ${testToken}` } })).statusCode, 403, 'owner only');
  const link = await app.inject({ method: 'POST', url: '/api/v1/meetings/v1/speedtest/link', headers: { ...h, host: 'suslik.example.com', 'x-forwarded-proto': 'https' } });
  assert.equal(link.statusCode, 200);
  assert.equal(link.json().url, 'https://suslik.example.com/secure/suslik-app/api/v1/meetings/speedtest?k=good', 'reachable from the phone, not the meetings service\'s internal address');
  assert.equal(link.json().expires, 123);

  assert.equal((await app.inject({ method: 'GET', url: '/api/v1/meetings/speedtest' })).statusCode, 403, 'no key, no page');
  assert.equal((await app.inject({ method: 'GET', url: '/api/v1/meetings/speedtest?k=bad' })).statusCode, 403, 'the meetings service checks the key');
  const page = await app.inject({ method: 'GET', url: '/api/v1/meetings/speedtest?k=good' });
  assert.equal(page.statusCode, 200);
  assert.ok(page.body.includes('"/secure/suslik-app/api/v1/meetings/speedtest/up?k="'), 'the page posts through the proxy');
  assert.equal(fake.seen.at(-1).headers.authorization, undefined, "the meetings service's token is not used for the page");

  const up = await app.inject({ method: 'POST', url: '/api/v1/meetings/speedtest/up?k=good', headers: { 'content-type': 'text/plain' }, payload: 'x'.repeat(1000) });
  assert.equal(up.statusCode, 200);
  assert.equal(up.json().bytes, 1000);
});

test('meetings proxy: a naming task says which meeting, speaker and person it was asked for, through restarts of the app', async (t) => {
  const { app, fake, h } = await setup();
  t.after(() => fake.server.close());
  const named = await app.inject({ method: 'POST', url: '/api/v1/meetings/v1/recordings/rec%2Dx/speakers/3/name?async=true', headers: { ...h, 'content-type': 'application/json' },
    payload: { name: 'Person A', person_id: 'p_ian' } });
  assert.equal(named.statusCode, 202, named.body);
  assert.equal(named.json().id, 'vt-1');
  assert.deepEqual({ ...named.json().asked, at: 0 }, { action: 'name', recording: 'rec-x', speaker: 3, voice: null, person: 'p_ian', name: 'Person A', at: 0 });
  assert.equal(named.headers['cache-control'], 'no-store');
  assert.deepEqual(JSON.parse(fake.seen.at(-1).body.toString()), { name: 'Person A', person_id: 'p_ian' }, 'the body still reaches the meetings service whole');
  assert.equal(fake.seen.at(-1).headers.authorization, 'Bearer ms-secret');

  const voice = await app.inject({ method: 'POST', url: '/api/v1/meetings/v1/voices/voice-0007/name?async=true', headers: { ...h, 'content-type': 'application/json' }, payload: { name: 'Ann' } });
  assert.equal(voice.statusCode, 202);
  assert.deepEqual({ ...voice.json().asked, at: 0 }, { action: 'name', recording: null, speaker: null, voice: 'voice-0007', person: null, name: 'Ann', at: 0 });

  const list = await app.inject({ method: 'GET', url: '/api/v1/meetings/v1/voices/tasks', headers: h });
  assert.equal(list.statusCode, 200);
  const byId = Object.fromEntries(list.json().tasks.map((x) => [x.id, x]));
  assert.equal(byId['vt-1'].asked.recording, 'rec-x', 'an app that restarts finds the row it was naming');
  assert.equal(byId['vt-2'].asked.voice, 'voice-0007');
  assert.equal(byId['vt-other'].asked, undefined, 'a task asked elsewhere passes unchanged');

  const one = await app.inject({ method: 'GET', url: '/api/v1/meetings/v1/voices/tasks/vt-1', headers: h });
  assert.equal(one.json().asked.speaker, 3);
  assert.equal(one.json().steps[0].total, 4, "the meetings service's progress passes through");
  const gone = await app.inject({ method: 'GET', url: '/api/v1/meetings/v1/voices/tasks/vt-gone', headers: h });
  assert.equal(gone.statusCode, 404, 'a task the meetings service forgot stays forgotten');

  const sync = await app.inject({ method: 'POST', url: '/api/v1/meetings/v1/voices/voice-0007/name', headers: { ...h, 'content-type': 'application/json' }, payload: { name: 'Ann' } });
  assert.deepEqual(sync.json(), { relabelled: 2 }, 'the synchronous call is untouched');
});

test('meetings proxy: a voice sample comes through whole and in Range pieces, bytes unchanged, and decodes', { skip: !SAMPLE && 'ffmpeg not installed' }, async (t) => {
  const { app, fake, h } = await setup();
  t.after(() => fake.server.close());
  const url = '/api/v1/meetings/v1/voices/voice-0001/sample?format=m4a';
  assert.equal((await app.inject({ method: 'GET', url })).statusCode, 401, 'no Suslik token, no sample');
  const whole = await app.inject({ method: 'GET', url, headers: { ...h, 'accept-encoding': 'gzip, br' } });
  assert.equal(whole.statusCode, 200);
  assert.equal(whole.headers['content-type'], 'audio/mp4');
  assert.equal(whole.headers['content-encoding'], undefined, 'audio is never re-encoded by the gateway');
  assert.equal(Number(whole.headers['content-length']), SAMPLE.length);
  assert.ok(whole.rawPayload.equals(SAMPLE), 'the same bytes the meetings service sent');
  const got = decode(whole.rawPayload);
  assert.equal(got.codec, 'aac');
  assert.ok(got.duration > 2.5 && got.duration < 3.5, `${got.duration}`);
  const head = await app.inject({ method: 'GET', url, headers: { ...h, range: 'bytes=0-999' } });
  const tail = await app.inject({ method: 'GET', url, headers: { ...h, range: 'bytes=1000-' } });
  assert.equal(head.statusCode, 206);
  assert.equal(tail.statusCode, 206);
  assert.equal(tail.headers['content-range'], `bytes 1000-${SAMPLE.length - 1}/${SAMPLE.length}`);
  assert.equal(decode(Buffer.concat([head.rawPayload, tail.rawPayload])).codec, 'aac');
  assert.equal(fake.seen.at(-1).headers.authorization, 'Bearer ms-secret');
});
