// SPDX-License-Identifier: AGPL-3.0-only

// Read aloud with ElevenLabs (src/tts.js): owner only, streamed, cached per text and voice, limited, no markup read.
import { test } from 'node:test';
import assert from 'node:assert/strict';
import crypto from 'node:crypto';
import fs from 'node:fs';
import os from 'node:os';
import path from 'node:path';
import { openDb, Store } from '../src/db.js';
import { Auth, totpAt } from '../src/auth.js';
import { Bridge } from '../src/bridge.js';
import { buildServer, buildInternalServer } from '../src/server.js';
import { loadConfig } from './test-config.js';
import { Tts, speechText, clip, textLanguage, TTS_VOICES, PREVIEW_TEXT } from '../src/tts.js';
import { FakeOpenClaw } from './fake-openclaw.js';
import { until } from './wait.js';

const SECRET = Buffer.from('12345678901234567890');
const KEY = 'test-elevenlabs-key';

/** ElevenLabs stand-in: records calls, answers with audio in several chunks (or an error). */
function fakeEleven () {
  const calls = [];
  const fake = {
    calls,
    reply: null, // (call) => Response | null for the default
    chunks: [Buffer.from('ID3-a'), Buffer.from('frame-b'), Buffer.from('frame-c')],
    gapMs: 0,
    fetch: async (url, init) => {
      const call = { url: String(url), headers: init.headers, body: JSON.parse(init.body) };
      calls.push(call);
      const custom = fake.reply?.(call);
      if (custom) return custom;
      const chunks = fake.chunks;
      let i = 0;
      const body = new ReadableStream({
        async pull (c) {
          if (fake.gapMs) await new Promise((r) => setTimeout(r, fake.gapMs));
          if (i < chunks.length) c.enqueue(new Uint8Array(chunks[i++])); else c.close();
        },
      });
      return new Response(body, { status: 200, headers: { 'content-type': 'audio/mpeg' } });
    },
  };
  return fake;
}

const errorResponse = (status, detail) => new Response(JSON.stringify({ detail }), { status, headers: { 'content-type': 'application/json' } });

async function setup (env = {}) {
  const dataDir = fs.mkdtempSync(path.join(os.tmpdir(), 'suslik-tts-'));
  const config = loadConfig({
    SUSLIK_PACE_MS: '0', SUSLIK_SECRET_KEY: crypto.randomBytes(32).toString('hex'), SUSLIK_DATA_DIR: dataDir,
    SUSLIK_APP_DIR: path.join(dataDir, 'app'), SUSLIK_ELEVENLABS_KEY: KEY, SUSLIK_ELEVENLABS_API: 'https://el.test', ...env,
  });
  const db = openDb(':memory:');
  const store = new Store(db);
  const auth = new Auth({ db, config });
  auth.setPassword('owner password 123');
  auth.setTotpSecret(SECRET);
  const oc = new FakeOpenClaw();
  const bridge = new Bridge({ store, oc, config });
  const eleven = fakeEleven();
  const logs = [];
  const tts = new Tts({ db, store, config, fetch: eleven.fetch, log: (l) => logs.push(l) });
  const app = buildServer({ config, auth, bridge, store, tts });
  const internal = buildInternalServer({ auth, bridge, db, tts });
  const login = await app.inject({ method: 'POST', url: '/api/v1/auth/login', payload: { password: 'owner password 123', totp: totpAt(SECRET, Math.floor(Date.now() / 30_000)), deviceName: 'phone' } });
  assert.equal(login.statusCode, 200, login.body);
  const h = { authorization: `Bearer ${login.json().token}` };
  return { app, internal, auth, store, db, tts, eleven, logs, h, config };
}

/** An owner chat: the owner asked, the bot answered in [parts] messages. */
function chatWith (t, parts, userId = 1) {
  const chat = t.store.createChat({ sessionKey: `agent:main:suslik:${crypto.randomUUID()}`, userId });
  t.store.addMessage(chat.id, { role: 'user', text: 'old question' });
  t.store.addMessage(chat.id, { role: 'assistant', text: 'An older answer, not part of this one.' });
  t.store.addMessage(chat.id, { role: 'user', text: 'question' });
  let last;
  for (const p of parts) last = t.store.addMessage(chat.id, { role: 'assistant', text: p });
  return { chat, last };
}

const speak = (t, payload, headers = t.h) => t.app.inject({ method: 'POST', url: '/api/v1/tts', headers, payload });

test('speech text: markup gone, chips and links by title, code skipped, tables and lists as sentences', () => {
  const md = [
    '# Итоги встречи',
    '',
    'Я обновил **deploy script** и проверил `pull request` на [GitHub](https://github.com/example/suslik-android/pull/12).',
    'Источник: [Встреча с Грегом](suslik://meeting/rec-1) и _заметка_ ~~старая~~.',
    '',
    '- [x] Собрать APK',
    '- Отправить [Bryan](suslik://person/p_bryan) the deck',
    '1. Первый шаг',
    '',
    '```bash',
    'DOCKER_HOST=ssh://suslik.example.com bash deploy/deploy.sh',
    '```',
    '',
    '| Модель | Цена |',
    '|---|---:|',
    '| Flash | $0.04 |',
    '',
    '> [!note] Цитата из письма',
    '---',
    'Подробнее: https://elevenlabs.io/docs/models#v4 и snake_case_name без курсива.',
    'MEDIA: /tmp/report.pdf',
  ].join('\n');
  const s = speechText(md);
  assert.equal(s, [
    'Итоги встречи.',
    'Я обновил deploy script и проверил pull request на GitHub. Источник: Встреча с Грегом и заметка старая.',
    'Собрать APK.',
    'Отправить Bryan the deck.',
    'Первый шаг.',
    'Блок кода пропущен.',
    'Модель, Цена.',
    'Flash, $0.04.',
    'Цитата из письма',
    'Подробнее: elevenlabs.io и snake_case_name без курсива.',
  ].join('\n\n'));
  for (const bad of ['**', '`', '](', 'suslik://', 'https://', '|', '```', '# ', 'MEDIA']) assert.ok(!s.includes(bad), `no ${bad}`);
  assert.equal(speechText('Run this:\n```js\nconsole.log(1)\n```\nDone.'), 'Run this:\n\nCode block skipped.\n\nDone.', 'English note for an English answer');
  assert.equal(speechText('```\nonly code, unfinished'), 'Code block skipped.');
  assert.equal(speechText('*bold-ish* and 2*3*4 = 24'), 'bold-ish and 2*3*4 = 24', 'a multiplication is not italics');
  assert.equal(textLanguage('Привет, world'), 'ru');
  assert.equal(textLanguage('Deploy the gateway, потом'), 'en');
});

test('clip: long answers are cut at a sentence end within the limit', () => {
  const text = 'Первое предложение. Второе предложение подлиннее. Третье.';
  assert.deepEqual(clip(text, 100), { text, truncated: false });
  assert.deepEqual(clip(text, 45), { text: 'Первое предложение.', truncated: true });
  const words = clip('word '.repeat(50).trim(), 33);
  assert.ok(words.truncated && words.text.length <= 33 && !words.text.endsWith(' ') && words.text.endsWith('word'));
});

test('auth: signed in, owner only; a test account only with the admin grant, which goes with it', async () => {
  const t = await setup();
  const { chat, last } = chatWith(t, ['Hello there.']);
  assert.equal((await speak(t, { chatId: chat.id, messageId: last.id }, {})).statusCode, 401);
  assert.equal((await t.app.inject({ url: '/api/v1/tts/voices' })).statusCode, 401);

  const user = t.auth.createTestUser('tts-probe');
  const th = { authorization: `Bearer ${t.auth.issueToken('probe', user.id, { account: 'tts-probe', method: 'password' }).token}` };
  const own = chatWith(t, ['Тест для пробы.'], user.id);
  const refused = await speak(t, { chatId: own.chat.id, messageId: own.last.id }, th);
  assert.equal(refused.statusCode, 403);
  assert.deepEqual(refused.json(), { error: 'Read aloud with ElevenLabs is only available to the owner', code: 'tts_forbidden' });
  assert.equal((await t.app.inject({ url: '/api/v1/tts/voices', headers: th })).statusCode, 403);
  assert.equal(t.eleven.calls.length, 0);

  // The owner's chat is not the test account's, granted or not; its own chat is fine once granted.
  assert.equal((await t.internal.inject({ method: 'POST', url: '/internal/tts-grants/1' })).statusCode, 404, 'only test accounts get a grant');
  assert.equal((await t.internal.inject({ method: 'POST', url: `/internal/tts-grants/${user.id}` })).statusCode, 200);
  assert.equal((await speak(t, { chatId: chat.id, messageId: last.id }, th)).statusCode, 404, "never another account's chat");
  const ok = await speak(t, { chatId: own.chat.id, messageId: own.last.id }, th);
  assert.equal(ok.statusCode, 200, ok.body);
  t.auth.deleteUser(user.id);
  assert.equal(t.tts.allowed(user.id), false, 'grant removed with the account');

  // The key goes to ElevenLabs only, never to the app.
  const r = await speak(t, { chatId: chat.id, messageId: last.id });
  assert.equal(r.statusCode, 200);
  assert.equal(t.eleven.calls.at(-1).headers['xi-api-key'], KEY);
  assert.ok(!JSON.stringify(r.headers).includes(KEY) && !r.body.includes(KEY));
  const info = await t.app.inject({ url: '/api/v1/tts/voices', headers: t.h });
  assert.ok(!info.body.includes(KEY));
  assert.equal(info.json().voices[0].id, TTS_VOICES[0].id);
  assert.deepEqual(info.json().limits, { perRequest: 5000, perDay: 40000 });
});

test('the whole answer back to the owner, streamed, then a cache hit that costs nothing', async () => {
  const t = await setup();
  const { chat, last } = chatWith(t, ['Часть **первая** про `deploy`.', 'Part two, [docs](https://elevenlabs.io/docs).']);
  const r1 = await speak(t, { chatId: chat.id, messageId: last.id });
  assert.equal(r1.statusCode, 200, r1.body);
  assert.equal(r1.headers['content-type'], 'audio/mpeg');
  assert.equal(r1.headers['x-tts-cache'], 'miss');
  assert.equal(r1.rawPayload.toString(), 'ID3-aframe-bframe-c');
  assert.equal(t.eleven.calls.length, 1);
  const call = t.eleven.calls[0];
  assert.equal(call.url, `https://el.test/v1/text-to-speech/${TTS_VOICES[0].id}/stream?output_format=mp3_44100_64`);
  assert.deepEqual(call.body, { text: 'Часть первая про deploy.\n\nPart two, docs.', model_id: 'eleven_v4_turbo' });
  assert.equal(r1.headers['x-tts-chars'], String(call.body.text.length));

  // Wait for the file to land (the tee renames it after the last chunk).
  await until(() => !t.tts.inflight.size, { what: 'the clip written to the cache' });
  const r2 = await speak(t, { chatId: chat.id, messageId: last.id });
  assert.equal(r2.statusCode, 200);
  assert.equal(r2.headers['x-tts-cache'], 'hit');
  assert.equal(r2.rawPayload.toString(), 'ID3-aframe-bframe-c');
  assert.equal(r2.headers['content-length'], String(r2.rawPayload.length));
  assert.equal(t.eleven.calls.length, 1, 'no second ElevenLabs call');
  const ranged = await speak(t, { chatId: chat.id, messageId: last.id }, { ...t.h, range: 'bytes=5-' });
  assert.equal(ranged.statusCode, 206);
  assert.equal(ranged.rawPayload.toString(), 'frame-bframe-c');

  // Another voice is another file; the same text in another chat is the same file.
  const other = TTS_VOICES[3].id;
  assert.equal((await speak(t, { chatId: chat.id, messageId: last.id, voice: other })).headers['x-tts-cache'], 'miss');
  assert.equal(t.eleven.calls.at(-1).url.includes(`/${other}/`), true);
  assert.equal((await speak(t, { chatId: chat.id, messageId: last.id, voice: 'nope' })).statusCode, 400);
  const usage = t.tts.usage()[0];
  assert.equal(usage.chars, call.body.text.length * 2, 'hits cost no characters');
  assert.equal(usage.hits, 2);
  assert.ok(t.logs.some((l) => /^tts: chat=\d+ msg=\d+ user=1 chars=\d+ voice=Sarah model=eleven_v4_turbo cache=miss upstream_ms=\d+ day=\d+\/40000$/.test(l)), t.logs.join('\n'));
  assert.ok(!t.logs.join('\n').includes('первая'), 'never the text in the log');
});

test('two plays at once make one ElevenLabs request; an app that leaves still gets the file cached', async () => {
  const t = await setup();
  t.eleven.gapMs = 15;
  const { chat, last } = chatWith(t, ['One answer to read twice.']);
  const [a, b] = await Promise.all([speak(t, { chatId: chat.id, messageId: last.id }), speak(t, { chatId: chat.id, messageId: last.id })]);
  assert.equal(t.eleven.calls.length, 1);
  assert.deepEqual([a.rawPayload.toString(), b.rawPayload.toString()], ['ID3-aframe-bframe-c', 'ID3-aframe-bframe-c']);
  assert.deepEqual([a.headers['x-tts-cache'], b.headers['x-tts-cache']].sort(), ['hit', 'miss']);

  // The stream itself, read only partly and dropped: the download completes into the cache.
  const { chat: c2, last: l2 } = chatWith(t, ['Another answer, abandoned.']);
  const r = await t.tts.speak({ userId: 1, chatId: c2.id, messageId: l2.id });
  r.stream.once('data', () => r.stream.destroy());
  for (let i = 0; i < 100 && t.tts.inflight.size; i++) await new Promise((res) => setTimeout(res, 10));
  const again = await t.tts.speak({ userId: 1, chatId: c2.id, messageId: l2.id });
  assert.equal(again.headers['x-tts-cache'], 'hit');
  again.stream.destroy();
});

test('limits: long answers cut per request, a daily cap, and clear errors for a bad key, quota and no key', async () => {
  const t = await setup({ SUSLIK_TTS_MAX_CHARS: '60', SUSLIK_TTS_DAY_CHARS: '100' });
  const long = 'Это первое предложение ответа. А это второе, которое уже не влезет в лимит запроса.';
  const { chat, last } = chatWith(t, [long]);
  const r = await speak(t, { chatId: chat.id, messageId: last.id });
  assert.equal(r.statusCode, 200);
  assert.equal(t.eleven.calls[0].body.text, 'Это первое предложение ответа.');
  assert.equal(r.headers['x-tts-truncated'], '1');

  const { chat: c2, last: l2 } = chatWith(t, ['Ещё один ответ на шестьдесят символов почти ровно, да.']);
  assert.equal((await speak(t, { chatId: c2.id, messageId: l2.id })).statusCode, 200);
  const { chat: c3, last: l3 } = chatWith(t, ['Третий ответ за день, который превысит дневной лимит.']);
  const capped = await speak(t, { chatId: c3.id, messageId: l3.id });
  assert.equal(capped.statusCode, 429);
  assert.equal(capped.json().code, 'tts_day_limit');
  assert.match(capped.json().error, /limit is used up \(\d+ of 100 characters\)/);
  assert.equal(t.eleven.calls.length, 2, 'refused before ElevenLabs');
  // A cached one still plays after the cap.
  for (let i = 0; i < 50 && t.tts.inflight.size; i++) await new Promise((res) => setTimeout(res, 10));
  assert.equal((await speak(t, { chatId: chat.id, messageId: last.id })).statusCode, 200);

  const t2 = await setup();
  const { chat: k, last: kl } = chatWith(t2, ['Answer.']);
  t2.eleven.reply = () => errorResponse(401, { status: 'invalid_api_key', message: 'Invalid API key' });
  assert.deepEqual((await speak(t2, { chatId: k.id, messageId: kl.id })).json(), { error: 'ElevenLabs refused the API key', code: 'tts_key' });
  t2.eleven.reply = () => errorResponse(401, { status: 'quota_exceeded', message: 'This request exceeds your quota' });
  const q = await speak(t2, { chatId: k.id, messageId: kl.id });
  assert.equal(q.statusCode, 402);
  assert.equal(q.json().code, 'tts_quota');
  t2.eleven.reply = (c) => (c.body.model_id === 'eleven_v4_turbo' ? errorResponse(400, { status: 'model_not_found', message: 'model not available' }) : null);
  const fb = await speak(t2, { chatId: k.id, messageId: kl.id });
  assert.equal(fb.statusCode, 200, 'the fallback model');
  assert.equal(t2.eleven.calls.at(-1).body.model_id, 'eleven_flash_v2_5');
  assert.equal(t2.tts.usage()[0].chars, 'Answer.'.length, 'refused requests cost nothing');

  const t3 = await setup({ SUSLIK_ELEVENLABS_KEY: '' });
  const { chat: n, last: nl } = chatWith(t3, ['Answer.']);
  const off = await speak(t3, { chatId: n.id, messageId: nl.id });
  assert.equal(off.statusCode, 503);
  assert.equal(off.json().code, 'tts_off');
});

test('not a finished bot message: 404 / 409 / 422; a preview reads the fixed sample once per voice', async () => {
  const t = await setup();
  const { chat, last } = chatWith(t, ['```\ncode only\n```']);
  const user = t.store.addMessage(chat.id, { role: 'user', text: 'mine' });
  assert.equal((await speak(t, { chatId: chat.id, messageId: user.id })).statusCode, 404);
  assert.equal((await speak(t, { chatId: 9999, messageId: 1 })).statusCode, 404);
  assert.equal((await speak(t, { chatId: chat.id })).statusCode, 400);
  const streaming = t.store.addMessage(chat.id, { role: 'assistant', text: 'still writ', streaming: true });
  assert.equal((await speak(t, { chatId: chat.id, messageId: streaming.id })).json().code, 'tts_streaming');
  assert.equal((await speak(t, { chatId: chat.id, messageId: last.id })).statusCode, 200, 'a code-only answer says so');
  assert.equal(t.eleven.calls.at(-1).body.text, 'Code block skipped.');
  const { chat: e, last: el } = chatWith(t, ['  ']);
  assert.equal((await speak(t, { chatId: e.id, messageId: el.id })).json().code, 'tts_empty');

  const p1 = await t.app.inject({ method: 'POST', url: '/api/v1/tts/preview', headers: t.h, payload: { voice: TTS_VOICES[1].id } });
  assert.equal(p1.statusCode, 200);
  assert.equal(t.eleven.calls.at(-1).body.text, PREVIEW_TEXT);
  for (let i = 0; i < 50 && t.tts.inflight.size; i++) await new Promise((res) => setTimeout(res, 10));
  const p2 = await t.app.inject({ method: 'POST', url: '/api/v1/tts/preview', headers: t.h, payload: { voice: TTS_VOICES[1].id } });
  assert.equal(p2.headers['x-tts-cache'], 'hit');
});

test('cache: over its cap the least recently played files go', async () => {
  const t = await setup({ SUSLIK_TTS_CACHE_MB: String(40 / 2 ** 20) }); // 40 bytes: two files of 19
  const ids = [];
  for (const text of ['First answer.', 'Second answer.', 'Third answer.']) {
    const { chat, last } = chatWith(t, [text]);
    ids.push([chat.id, last.id]);
    await speak(t, { chatId: chat.id, messageId: last.id });
    for (let i = 0; i < 50 && t.tts.inflight.size; i++) await new Promise((res) => setTimeout(res, 10));
    await new Promise((res) => setTimeout(res, 15)); // distinct mtimes
  }
  const files = fs.readdirSync(t.config.tts.cacheDir);
  assert.equal(files.length, 2);
  assert.equal(t.eleven.calls.length, 3);
  await speak(t, { chatId: ids[0][0], messageId: ids[0][1] });
  assert.equal(t.eleven.calls.length, 4, 'the oldest was dropped');
  await speak(t, { chatId: ids[2][0], messageId: ids[2][1] });
  assert.equal(t.eleven.calls.length, 4, 'the newest is still there');
});
