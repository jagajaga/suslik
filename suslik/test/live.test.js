// SPDX-License-Identifier: AGPL-3.0-only

// Live meeting assistant (src/live.js): frames are text only and checked field by field, the bot answers through
// one OpenClaw session per call, and the end of a call becomes a meeting in the meetings service without any audio.
import { test } from 'node:test';
import assert from 'node:assert/strict';
import crypto from 'node:crypto';
import { spawnSync } from 'node:child_process';
import fs from 'node:fs';
import os from 'node:os';
import path from 'node:path';
import { fileURLToPath } from 'node:url';
import WebSocket from 'ws';
import { openDb, Store } from '../src/db.js';
import { Auth } from '../src/auth.js';
import { Bridge } from '../src/bridge.js';
import { buildServer } from '../src/server.js';
import { LiveSessions, LiveError, liveStatus, ACTIVE_MS, RETRY_MINUTES, parseFrame, clock, transcriptLines, quotesFor, parseSummary, meetingBody, FRAMES, MAX_FRAME, QUICK, CATCH_UP_SECONDS, catchUpWindow, askMessage } from '../src/live.js';
import { loadConfig } from './test-config.js';
import { FakeOpenClaw } from './fake-openclaw.js';
import { until } from './wait.js';
import { LiveMemory } from '../src/live-memory.js';
import { sources } from './live-memory-guards.js';

const HERE = path.dirname(fileURLToPath(import.meta.url));
const sleep = (ms) => new Promise((r) => setTimeout(r, ms));

const seg = (seq, speaker, t0, text, extra = {}) => ({ type: 'live.segment', session: 'S1', seq, speaker, t0, t1: t0 + 3, text, ...extra });

test('parseFrame accepts the documented frames', () => {
  assert.equal(parseFrame(JSON.stringify({ type: 'live.start', id: 'a1', lang: 'auto', app: 'zoom', event: { title: 'Pilot', attendees: [{ name: 'Ann', email: 'a@x.io' }] } })).type, 'live.start');
  assert.equal(parseFrame(JSON.stringify(seg(1, 'them', 2.5, 'Hello'))).seq, 1);
  assert.equal(parseFrame(JSON.stringify({ type: 'live.ask', id: 'q1', session: 'S1', question: 'Сколько?', via: 'voice' })).question, 'Сколько?');
  assert.equal(parseFrame(JSON.stringify({ type: 'live.end', id: 'e', session: 'S1', discard: false })).type, 'live.end');
  assert.equal(parseFrame(JSON.stringify({ type: 'live.lang', session: 'S1', lang: 'ru' })).lang, 'ru');
});

test('parseFrame refuses anything that could be sound, and closes the socket for it', () => {
  const fatal = (raw, bin = false) => assert.throws(() => parseFrame(raw, bin), (e) => e instanceof LiveError && e.fatal && e.status === 415);
  fatal(Buffer.from([0, 1, 2, 3]), true);
  fatal(JSON.stringify({ ...seg(1, 'me', 0, 'hi'), audio: 'UklGRg==' }));
  fatal(JSON.stringify({ type: 'live.start', id: 'a', event: { title: 'x', pcm: [1, 2] } }));
  fatal(JSON.stringify({ type: 'live.segment', samples: [0.1, 0.2] }));
  // Too big: closed too (1009), not a sound check.
  assert.throws(() => parseFrame(JSON.stringify({ ...seg(1, 'me', 0, 'x'), text: 'y'.repeat(MAX_FRAME) })), (e) => e.fatal && e.status === 413);
});

test('parseFrame refuses unknown fields, unknown types and bad values without closing', () => {
  const bad = (f, re) => assert.throws(() => parseFrame(JSON.stringify(f)), (e) => e instanceof LiveError && !e.fatal && e.status === 400 && re.test(e.message));
  bad({ ...seg(1, 'me', 0, 'hi'), extra: 1 }, /unknown field extra/);
  bad({ type: 'live.upload', id: 'x' }, /Unknown frame type/);
  bad(seg(1, 'host', 0, 'hi'), /bad speaker/);
  bad(seg(0, 'me', 0, 'hi'), /bad seq/);
  bad(seg(1, 'me', 0, ''), /bad text/);
  bad(seg(1, 'me', 0, 'x'.repeat(2001)), /bad text/);
  bad({ ...seg(1, 'me', 10, 'hi'), t1: 5 }, /t1 before t0/);
  bad({ type: 'live.ask', id: 'q', session: 'S1', question: 'x'.repeat(1001) }, /bad question/);
  bad({ type: 'live.ask', id: 'q', session: 'S1' }, /question is required/);
  bad({ type: 'live.start', id: 'a', event: { attendees: [{ name: 'A', phone: '1' }] } }, /bad event/);
  bad({ type: 'live.join', id: 'j', session: 'S1' }, /unknown field session/);
  bad({ type: 'live.start', id: 'a', mode: 'party' }, /bad mode/);
  // Every frame type lists its fields: the guard above is the only door.
  for (const spec of Object.values(FRAMES)) assert.ok(Object.keys(spec).length >= 1);
  assert.equal(parseFrame(JSON.stringify(seg(1, 'room', 0, 'В комнате'))).speaker, 'room');
});

test('clock, transcript lines and quotes', () => {
  assert.equal(clock(5), '00:05');
  assert.equal(clock(754.9), '12:34');
  assert.equal(clock(3725), '1:02:05');
  const segs = [
    { seq: 1, speaker: 'them', t0: 5, t1: 12, text: 'The pilot is 40 thousand for three months.' },
    { seq: 2, speaker: 'me', t0: 21, t1: 24, text: 'What does that include?' },
    { seq: 3, speaker: 'them', t0: 30, t1: 38, text: 'Setup, training for 20 people and support. Payment upfront.' },
  ];
  assert.equal(transcriptLines(segs, 'Alex'), '[00:05] Them: The pilot is 40 thousand for three months.\n[00:21] Me (Alex): What does that include?\n[00:30] Them: Setup, training for 20 people and support. Payment upfront.');
  const q = quotesFor('$40k for 3 months [00:05], upfront [00:31]; again [00:06] and nowhere [09:00].', segs);
  assert.deepEqual(q.map((x) => [x.t, x.speaker]), [[5, 'them'], [30, 'them']]);
});

test('parseSummary reads the JSON record, inside a fence or not, and refuses junk', () => {
  const s = parseSummary('```json\n{"title":"Pilot pricing","description":"d","key_points":["a",""],"decisions":[],"action_items":[{"task":"Send the offer","owner":"me","due":null},{"owner":"x"}],"speakers":[{"speaker":"them","name":null,"role":"vendor"},{"speaker":"host"}],"language":"en"}\n```');
  assert.equal(s.title, 'Pilot pricing');
  assert.deepEqual(s.key_points, ['a']);
  assert.deepEqual(s.action_items, [{ task: 'Send the offer', owner: 'me', due: null }]);
  assert.deepEqual(s.speakers, [{ speaker: 'them', name: null, role: 'vendor', evidence: null }]);
  assert.equal(parseSummary('no json here'), null);
  assert.equal(parseSummary('{"description":"no title"}'), null);
});

/** The bot: answers each chat.send on its session key with a delta, then a final. */
function bot (oc, answer) {
  oc.onSend = async (params) => {
    const text = typeof answer === 'function' ? answer(params) : answer;
    setTimeout(() => {
      oc.push('chat', { sessionKey: params.sessionKey, runId: params.idempotencyKey, state: 'delta', deltaText: text.slice(0, 5) });
      oc.push('chat', { sessionKey: params.sessionKey, runId: params.idempotencyKey, state: 'final', message: { role: 'assistant', content: [{ type: 'text', text }] } });
    }, 5);
  };
}

async function setup (t, { meetingsApi, graphs = null, memory = null, config = {}, dbPath = ':memory:', heartbeatMs = 0, log = () => {} } = {}) {
  const appDir = fs.mkdtempSync(path.join(os.tmpdir(), 'suslik-live-'));
  const cfg = loadConfig({ SUSLIK_PACE_MS: '0', SUSLIK_SECRET_KEY: crypto.randomBytes(32).toString('hex'), SUSLIK_APP_DIR: appDir });
  const db = openDb(dbPath);
  const store = new Store(db);
  const auth = new Auth({ db, config: cfg });
  const oc = new FakeOpenClaw();
  oc.connect();
  const bridge = new Bridge({ store, oc, config: cfg });
  const ms = { calls: [] };
  const msCall = meetingsApi === null ? null : async (method, p, body) => {
    ms.calls.push({ method, path: p, body });
    if (meetingsApi) return meetingsApi(method, p, body);
    if (p.startsWith('/v1/calendar/current')) return { event: null, upcoming: [] };
    return { id: '20261120-live-1', status: 'queued' };
  };
  const live = new LiveSessions({ db, oc, config: { ...cfg.live, ...config }, ownerName: 'Alex', graphs, meetingsApi: msCall, memory, log });
  const app = buildServer({ config: cfg, auth, bridge, store, live, heartbeatMs });
  await app.listen({ port: 0, host: '127.0.0.1' });
  const sockets = [];
  let closed = false;
  // A gateway going away (a deploy): its sockets close, the database file stays.
  const stop = async () => { if (closed) return; closed = true; await app.close(); for (const s of sockets) s.terminate(); if (dbPath !== ':memory:') db.close(); };
  t.after(stop);
  const owner = auth.issueToken('MacBook').token;
  const tester = auth.createTestUser('t');
  const testToken = auth.issueToken('probe', tester.id, { account: 't', method: 'password' }).token;
  const connect = (token = owner) => {
    const ws = new WebSocket(`ws://127.0.0.1:${app.server.address().port}/api/v1/live`, { headers: { authorization: `Bearer ${token}` } });
    sockets.push(ws);
    const got = [];
    const waiters = [];
    ws.on('message', (d) => {
      const f = JSON.parse(d);
      got.push(f);
      for (const w of [...waiters]) if (w.match(f)) { waiters.splice(waiters.indexOf(w), 1); w.resolve(f); }
    });
    const next = (match, ms = 10_000) => {
      const have = got.find((f) => match(f) && !f.__taken);
      if (have) { have.__taken = true; return Promise.resolve(have); }
      return new Promise((resolve, reject) => {
        const w = { match, resolve: (f) => { f.__taken = true; clearTimeout(timer); resolve(f); } };
        const timer = setTimeout(() => { waiters.splice(waiters.indexOf(w), 1); reject(new Error(`no frame matched; got ${JSON.stringify(got.map((f) => f.type + (f.state ? ':' + f.state : '')))}`)); }, ms);
        waiters.push(w);
      });
    };
    const open = new Promise((resolve, reject) => { ws.once('open', resolve); ws.once('error', reject); ws.once('unexpected-response', (_req, res) => reject(Object.assign(new Error(`HTTP ${res.statusCode}`), { status: res.statusCode }))); });
    const send = (f) => ws.send(JSON.stringify(f));
    const closed = new Promise((resolve) => ws.once('close', (code, reason) => resolve({ code, reason: String(reason) })));
    return { ws, got, next, open, send, closed };
  };
  return { app, db, oc, live, ms, connect, testToken, stop };
}

async function started (c, extra = {}) {
  c.send({ type: 'live.start', id: 's', lang: 'auto', app: 'zoom', ...extra });
  return (await c.next((f) => f.type === 'live.started' && f.id === 's')).session;
}

test('the owner starts a call, sends segments (acked, stored once), asks and gets a streamed answer with quotes', async (t) => {
  const s = await setup(t);
  bot(s.oc, (p) => (/Reply with just: ready/.test(p.message) ? 'ready' : 'The pilot is $40k for three months [00:05], payment upfront [00:30].'));
  const c = s.connect();
  await c.open;
  const session = await started(c, { event: { title: 'Pilot with Northwind', attendees: [{ name: 'Ann Lee', email: 'ann@northwind.example' }] } });
  assert.match(session.id, /^[0-9a-f-]{36}$/);
  assert.equal(session.state, 'open');
  const ctx = await c.next((f) => f.type === 'live.context');
  assert.equal(ctx.event.title, 'Pilot with Northwind');
  assert.deepEqual(ctx.people, [{ name: 'Ann Lee', email: 'ann@northwind.example' }]);
  // Warm-up: one session per call with the live model, primed with the context.
  await until(() => s.live.row(session.id)?.primed, { what: 'the bot warmed up' });
  const create = s.oc.calls.find((x) => x.method === 'sessions.create');
  assert.equal(create.params.key, `agent:main:suslik:live:${session.id}`);
  assert.equal(create.params.model, 'anthropic/claude-sonnet-5-5');
  assert.equal(create.params.thinkingLevel, 'low');
  const sends = () => s.oc.calls.filter((x) => x.method === 'chat.send');
  assert.equal(sends().length, 1);
  assert.match(sends()[0].params.message, /Pilot with Northwind/);
  assert.match(sends()[0].params.message, /Ann Lee <ann@northwind\.example>/);

  const lines = [[1, 'them', 5, 'The pilot is 40 thousand for three months.'], [2, 'me', 21, 'What does that include?'], [3, 'them', 30, 'Setup, training for 20 people and support. Payment upfront.']];
  for (const [seq, sp, t0, text] of lines) c.send({ type: 'live.segment', session: session.id, seq, speaker: sp, t0, t1: t0 + 6, text, lang: 'en' });
  c.send({ type: 'live.segment', session: session.id, seq: 2, speaker: 'me', t0: 21, t1: 27, text: 'What does that include?' }); // resent after a reconnect
  const ack = await c.next((f) => f.type === 'live.ack');
  assert.equal(ack.seq, 3);
  assert.deepEqual(ack.seqs, [1, 2, 3]);
  assert.equal(s.db.prepare('SELECT COUNT(*) AS n FROM live_segments').get().n, 3);

  c.send({ type: 'live.ask', id: 'q1', session: session.id, question: 'How much and when do we pay?', via: 'typed' });
  assert.equal((await c.next((f) => f.type === 'live.answer' && f.state === 'thinking')).id, 'q1');
  assert.equal((await c.next((f) => f.type === 'live.answer' && f.state === 'delta')).text, 'The p');
  const done = await c.next((f) => f.type === 'live.answer' && f.state === 'done');
  assert.equal(done.text, 'The pilot is $40k for three months [00:05], payment upfront [00:30].');
  assert.deepEqual(done.quotes.map((q) => [q.t, q.speaker]), [[5, 'them'], [30, 'them']]);
  const ask = sends()[1].params.message;
  assert.match(ask, /\[00:05\] Them: The pilot is 40 thousand/);
  assert.match(ask, /\[00:21\] Me \(Alex\): What does that include\?/);
  assert.match(ask, /His question \(typed\): How much and when do we pay\?/);
  assert.doesNotMatch(ask, /Reply with just: ready/); // primed once, at the start

  // The next question carries only what was said since.
  c.send({ type: 'live.segment', session: session.id, seq: 4, speaker: 'them', t0: 44, t1: 50, text: 'We did the same with Globex.' });
  await c.next((f) => f.type === 'live.ack' && f.seq === 4);
  c.send({ type: 'live.ask', id: 'q2', session: session.id, question: 'Кто такие Globex?', via: 'voice' });
  await c.next((f) => f.type === 'live.answer' && f.id === 'q2' && f.state === 'done');
  const ask2 = sends()[2].params.message;
  assert.match(ask2, /\[00:44\] Them: We did the same with Globex\./);
  assert.doesNotMatch(ask2, /40 thousand/);
  assert.match(ask2, /His question \(spoken\): Кто такие Globex\?/);
});

test('ending a call: the bot writes the record, the meetings service gets the transcript (no audio), the gateway keeps nothing', async (t) => {
  const record = { title: 'Northwind pilot', description: 'Pricing of the pilot.', key_points: ['$40k, 3 months'], decisions: [], action_items: [{ task: 'Send the offer', owner: 'me', due: null }], speakers: [{ speaker: 'them', name: 'Ann Lee', role: 'vendor', evidence: 'invite' }], language: 'en' };
  const s = await setup(t);
  bot(s.oc, (p) => (/The call is over/.test(p.message) ? `Here it is:\n${JSON.stringify(record)}` : 'ready'));
  const c = s.connect();
  await c.open;
  const session = await started(c, { lang: 'en', event: { title: 'Pilot', attendees: [{ name: 'Ann Lee', email: 'ann@northwind.example' }] } });
  for (let i = 1; i <= 6; i++) c.send({ type: 'live.segment', session: session.id, seq: i, speaker: i % 2 ? 'them' : 'me', t0: i * 10, t1: i * 10 + 5, text: `Line number ${i} of the call with a few words.` });
  await c.next((f) => f.type === 'live.ack' && f.seq === 6);
  c.send({ type: 'live.end', id: 'e1', session: session.id });
  assert.equal((await c.next((f) => f.type === 'live.ended' && f.state === 'saving')).id, 'e1');
  const saved = await c.next((f) => f.type === 'live.ended' && f.state !== 'saving', 5000);
  assert.equal(saved.state, 'saved');
  assert.deepEqual(saved.session.meeting, { id: '20261120-live-1', title: 'Northwind pilot', link: 'suslik://meeting/20261120-live-1' });

  const post = s.ms.calls.find((x) => x.method === 'POST');
  assert.equal(post.path, '/v1/transcripts');
  assert.deepEqual(Object.keys(post.body).sort(), ['duration_s', 'external_id', 'language', 'owner_speaker', 'participants', 'segments', 'source', 'started_at', 'summary', 'title'].sort());
  assert.equal(post.body.external_id, `live:${session.id}`);
  assert.equal(post.body.source, 'live');
  assert.equal(post.body.owner_speaker, 'me');
  assert.equal(post.body.language, 'en');
  assert.equal(post.body.segments.length, 6);
  assert.deepEqual(Object.keys(post.body.segments[0]).sort(), ['end', 'speaker', 'start', 'text']);
  assert.equal(post.body.summary.title, 'Northwind pilot');
  // The meetings service's schema: strings, never null.
  assert.deepEqual(post.body.summary.action_items, [{ task: 'Send the offer', owner: 'me', due: '' }]);
  assert.equal(post.body.event, undefined); // no times: not an event the meetings service takes (the title still names it)
  assert.deepEqual(post.body.participants, [{ name: 'Ann Lee', email: 'ann@northwind.example' }]);
  assert.ok(post.body.duration_s >= 65);
  // Text only, all the way: nothing in the body is binary or base64-sized.
  assert.doesNotMatch(JSON.stringify(post.body), /audio|pcm|wav|base64/i);
  // The meetings service has the transcript: the gateway's copy is gone, and the bot's session is archived.
  assert.equal(s.db.prepare('SELECT COUNT(*) AS n FROM live_segments').get().n, 0);
  await until(() => s.oc.calls.some((x) => x.method === 'sessions.patch' && x.params.archived === true && x.params.key === `agent:main:suslik:live:${session.id}`), { what: "the bot's session archived" });
  // Ending again answers with the saved state.
  c.send({ type: 'live.end', id: 'e2', session: session.id });
  assert.equal((await c.next((f) => f.type === 'live.ended' && f.id === 'e2')).state, 'saved');
});

test('a call with almost nothing said, or ended with discard, is not kept', async (t) => {
  const s = await setup(t);
  bot(s.oc, 'ready');
  const c = s.connect();
  await c.open;
  const a = await started(c);
  c.send({ type: 'live.segment', session: a.id, seq: 1, speaker: 'me', t0: 1, t1: 2, text: 'Hello?' });
  await c.next((f) => f.type === 'live.ack');
  c.send({ type: 'live.end', id: 'e', session: a.id });
  assert.equal((await c.next((f) => f.type === 'live.ended' && f.id === 'e')).state, 'discarded');
  assert.equal(s.ms.calls.filter((x) => x.method === 'POST').length, 0);
  assert.equal(s.db.prepare('SELECT COUNT(*) AS n FROM live_segments').get().n, 0);
  c.send({ type: 'live.segment', session: a.id, seq: 2, speaker: 'me', t0: 3, t1: 4, text: 'late' });
  assert.equal((await c.next((f) => f.type === 'live.error' && f.of === 'live.segment')).status, 409);
});

test('meetings service down: the call is kept as failed and saved on the next try', async (t) => {
  let fail = true;
  const s = await setup(t, { meetingsApi: async (method, p) => {
    if (p.startsWith('/v1/calendar')) return { event: null };
    if (fail) throw Object.assign(new Error('meetings 502'), { status: 502 });
    return { id: 'M2', status: 'queued' };
  } });
  bot(s.oc, (p) => (/The call is over/.test(p.message) ? '{"title":"T"}' : 'ready'));
  const c = s.connect();
  await c.open;
  const a = await started(c);
  for (let i = 1; i <= 3; i++) c.send({ type: 'live.segment', session: a.id, seq: i, speaker: 'them', t0: i, t1: i + 1, text: 'one two three four five six seven eight' });
  await c.next((f) => f.type === 'live.ack' && f.seq === 3);
  c.send({ type: 'live.end', id: 'e1', session: a.id });
  assert.equal((await c.next((f) => f.type === 'live.ended' && f.id === 'e1' && f.state !== 'saving', 5000)).state, 'failed');
  assert.equal(s.db.prepare('SELECT COUNT(*) AS n FROM live_segments').get().n, 3);
  fail = false;
  c.send({ type: 'live.end', id: 'e2', session: a.id });
  const ok = await c.next((f) => f.type === 'live.ended' && f.id === 'e2' && f.state !== 'saving', 5000);
  assert.equal(ok.state, 'saved');
  assert.equal(ok.session.meeting.id, 'M2');
});

test('binary frames (audio) close the socket and store nothing; JSON with an audio field too', async (t) => {
  const s = await setup(t);
  bot(s.oc, 'ready');
  const c = s.connect();
  await c.open;
  const a = await started(c);
  c.ws.send(Buffer.from(new Int16Array([0, 1000, -1000, 0]).buffer), { binary: true });
  const err = await c.next((f) => f.type === 'live.error');
  assert.equal(err.status, 415);
  assert.match(err.error, /Audio is never accepted/);
  const closed = await c.closed;
  assert.equal(closed.code, 1003);
  assert.equal(s.db.prepare('SELECT COUNT(*) AS n FROM live_segments').get().n, 0);

  const c2 = s.connect();
  await c2.open;
  c2.send({ type: 'live.segment', session: a.id, seq: 1, speaker: 'me', t0: 0, t1: 1, text: 'hi', audioBase64: 'UklGRiQAAABXQVZF' });
  assert.equal((await c2.next((f) => f.type === 'live.error')).status, 415);
  assert.equal((await c2.closed).code, 1003);
  assert.equal(s.db.prepare('SELECT COUNT(*) AS n FROM live_segments').get().n, 0);
});

test('a frame the check refuses still names its id and type, so the app is not left waiting', async (t) => {
  const s = await setup(t);
  bot(s.oc, 'ready');
  const c = s.connect();
  await c.open;
  const a = await started(c);
  c.send({ type: 'live.end', id: 'e9', session: a.id, colour: 'red' });
  const err = await c.next((f) => f.type === 'live.error' && f.id === 'e9');
  assert.equal(err.status, 400);
  assert.equal(err.of, 'live.end');
  assert.match(err.error, /^live\.end: unknown field colour/);
  c.ws.send('{"type":"live.nope","id":"x1"}');
  const unknown = await c.next((f) => f.type === 'live.error' && f.id === 'x1');
  assert.equal(unknown.of, undefined);
});

test('owner only; another account is refused before the socket opens', async (t) => {
  const s = await setup(t);
  const c = s.connect(s.testToken);
  await assert.rejects(c.open, (e) => e.status === 403);
  const anon = s.connect('nope');
  await assert.rejects(anon.open, (e) => e.status === 401);
});

test('another owner session cannot be used by guessing its id, and limits hold', async (t) => {
  const s = await setup(t, { config: { asksPerMinute: 2, startsPerDay: 3 } });
  bot(s.oc, 'ok');
  const c = s.connect();
  await c.open;
  const a = await started(c);
  c.send({ type: 'live.ask', id: 'x', session: '00000000-0000-0000-0000-000000000000', question: 'hi' });
  assert.equal((await c.next((f) => f.type === 'live.error' && f.id === 'x')).status, 404);
  for (const id of ['q1', 'q2']) {
    c.send({ type: 'live.ask', id, session: a.id, question: 'hi' });
    await c.next((f) => f.type === 'live.answer' && f.id === id && f.state === 'done');
  }
  c.send({ type: 'live.ask', id: 'q3', session: a.id, question: 'hi' });
  const limited = await c.next((f) => f.type === 'live.error' && f.id === 'q3');
  assert.equal(limited.status, 429);
  assert.ok(limited.retryAfterMs > 0);
  // A new start ends the open one; the day's limit counts starts.
  await started(c);
  await started(c);
  c.send({ type: 'live.start', id: 'z' });
  assert.equal((await c.next((f) => f.type === 'live.error' && f.id === 'z')).status, 429);
  assert.equal(s.db.prepare("SELECT COUNT(*) AS n FROM live_sessions WHERE state = 'open'").get().n, 1);
});

test('a session idle past the limit is ended and saved by the sweep', async (t) => {
  let now = Date.now();
  const s = await setup(t);
  s.live.now = () => now;
  bot(s.oc, (p) => (/The call is over/.test(p.message) ? '{"title":"Swept"}' : 'ready'));
  const c = s.connect();
  await c.open;
  const a = await started(c);
  for (let i = 1; i <= 3; i++) c.send({ type: 'live.segment', session: a.id, seq: i, speaker: 'them', t0: i, t1: i + 1, text: 'one two three four five six seven eight' });
  await c.next((f) => f.type === 'live.ack' && f.seq === 3);
  await s.live.sweep();
  assert.equal(s.live.row(a.id).state, 'open');
  now += 46 * 60_000;
  await s.live.sweep();
  assert.equal(s.live.row(a.id).state, 'saved');
});

test('the start brings the calendar event and what the graph knows about the people', async (t) => {
  const graphs = {
    enabled: true,
    get: async (view, q) => {
      assert.equal(view, 'path');
      if (q.to === 'Ann Lee') {
        return { nodes: [{ id: 'you', pin: [-1, 0] }, { id: 'p_ann', pin: [1, 0] }],
          summary: { direct: true, places: [{ name: 'Northwind team' }], mutualTotal: 2, directEvidence: [{ kind: 'dm', count: 40, date: '2026-11-02' }, { kind: 'attended', title: 'Q3 review', count: 1, date: '2026-10-01' }] } };
      }
      throw Object.assign(new Error('unknown'), { status: 404 });
    },
  };
  const s = await setup(t, { graphs, meetingsApi: async (method, p) => {
    assert.match(p, /^\/v1\/calendar\/current\?at=/);
    return { event: { title: 'Northwind sync', start: '2026-11-20T15:00:00+01:00', attendees: [{ name: 'Ann Lee', email: 'ann@nw.example' }, { name: 'Bob Unknown' }] } };
  } });
  bot(s.oc, 'ready');
  const c = s.connect();
  await c.open;
  const session = await started(c);
  const ctx = await c.next((f) => f.type === 'live.context');
  assert.equal(ctx.event.title, 'Northwind sync');
  assert.deepEqual(ctx.people[0], { name: 'Ann Lee', email: 'ann@nw.example', personId: 'p_ann', brief: 'knows him directly: dm ×40 (last 2026-11-02); attended "Q3 review" (last 2026-10-01); shared: Northwind team; 2 mutual contacts' });
  assert.deepEqual(ctx.people[1], { name: 'Bob Unknown' });
  await until(() => s.live.row(session.id)?.primed, { what: 'the bot warmed up' });
  assert.match(s.oc.calls.find((x) => x.method === 'chat.send').params.message, /Ann Lee <ann@nw\.example> \(p_ann\): knows him directly/);
});

// Knowledge first (owner, 2026-12-08: "support me with knowledge about me, not just replies"): before every question
// and quick action the gateway looks his records up and the bot's turn carries them; the warm-up carries rich briefs.
test('every question and quick action reaches the bot with what his records hold; the first words are timed', async (t) => {
  const src = sources();
  const logs = [];
  const memory = new LiveMemory({ ...src, timeoutMs: 500 });
  const s = await setup(t, { memory, log: (l) => logs.push(l), meetingsApi: async (method, p) => {
    if (p.startsWith('/v1/calendar/current')) return { event: { title: 'Northwind sync', attendees: [{ name: 'Ann Lee', email: 'ann@nw.example' }] } };
    return src.meetingsApi(method, p);
  } });
  bot(s.oc, (p) => (/Reply with just: ready/.test(p.message) ? 'ready' : 'Ann promised the deck (from your 12 Nov call) [00:05].'));
  const c = s.connect();
  await c.open;
  const a = await started(c);
  const ctx = await c.next((f) => f.type === 'live.context');
  assert.deepEqual(ctx.people[0], { name: 'Ann Lee', email: 'ann@nw.example', personId: 'p_ann', brief: 'knows him directly: dm ×40 (last 2026-11-02)' });   // the app's fields, as before
  await until(() => s.live.row(a.id)?.primed, { what: 'the bot warmed up' });
  const warm = s.oc.calls.find((x) => x.method === 'chat.send').params.message;
  assert.match(warm, /Support him with what he knows/);
  assert.match(warm, /say plainly that his memory has nothing on it/);
  assert.match(warm, /who they are to him: Runs the Northwind pilot/);
  assert.match(warm, /open items: .*Send the deck/);
  c.send({ type: 'live.segment', session: a.id, seq: 1, speaker: 'them', t0: 5, t1: 9, text: 'The pilot budget is forty thousand' });
  c.send({ type: 'live.ask', id: 'q1', session: a.id, question: 'What did Ann promise last time?' });
  await c.next((f) => f.type === 'live.answer' && f.id === 'q1' && f.state === 'done');
  const sends = () => s.oc.calls.filter((x) => x.method === 'chat.send').map((x) => x.params.message);
  const asked = sends().at(-1);
  assert.match(asked, /\[From his records: looked up just now/);
  assert.ok(asked.indexOf('[From his records') < asked.indexOf('His question'), 'the records come before the question');
  assert.match(asked, /▸ \[Gmail\/Northwind\/budget\.md\] 2026-12-03/);
  assert.match(asked, /Pilot budget/);
  assert.equal(src.calls.ask[0].q, 'Northwind sync');   // the start's search for the call's title and people
  const q1 = src.calls.ask.find((x) => x.q === 'What did Ann promise last time?');
  assert.ok(q1.terms.includes('Ann Lee') && q1.terms.includes('budget'), q1.terms.join(','));   // the people and the last minute
  c.send({ type: 'live.ask', id: 'q2', session: a.id, action: 'actions', question: 'Action items' });
  await c.next((f) => f.type === 'live.answer' && f.id === 'q2' && f.state === 'done');
  assert.match(sends().at(-1), /\[From his records/);
  assert.match(sends().at(-1), /open item from his records/);
  assert.ok(logs.some((l) => /ask q1 answered in \d+ ms \(first words at \d+ ms\)/.test(l)), logs.join('\n'));
  assert.ok(logs.some((l) => /memory in \d+ ms: passages 2, packChars \d+, notes 1, people 1/.test(l)), logs.join('\n'));
  assert.ok(!logs.some((l) => /Pilot budget|forty thousand|Runs the Northwind/.test(l)), 'the log has counts, never what was found');
});

test('bot errors reach the app as an answer error, not a dead socket', async (t) => {
  const s = await setup(t);
  bot(s.oc, 'ready');
  const c = s.connect();
  await c.open;
  const a = await started(c);
  await until(() => s.live.row(a.id)?.primed, { what: 'the bot warmed up' });
  s.oc.onSend = async (params) => { setTimeout(() => s.oc.push('chat', { sessionKey: params.sessionKey, state: 'error', errorMessage: 'rate limited' }), 5); };
  c.send({ type: 'live.ask', id: 'q', session: a.id, question: 'hi' });
  const e = await c.next((f) => f.type === 'live.answer' && f.state === 'error');
  assert.equal(e.error, 'The bot stopped with an error. Ask again in a moment.');   // the bot's own words stay in the log
  c.send({ type: 'live.segment', session: a.id, seq: 1, speaker: 'me', t0: 0, t1: 1, text: 'still here' });
  assert.equal((await c.next((f) => f.type === 'live.ack')).seq, 1);
});

// Guards: the live module never touches the disk (no audio file can be written from it), and the gateway has exactly
// one live route.
test('guard: src/live.js has no file system access and the live route is registered once', () => {
  const src = fs.readFileSync(path.join(HERE, '../src/live.js'), 'utf8');
  const code = src.replace(/\/\/.*$/gm, '');
  assert.doesNotMatch(code, /from 'node:fs'|from 'fs'|require\(|writeFile|createWriteStream|appendFile/);
  const server = fs.readFileSync(path.join(HERE, '../src/server.js'), 'utf8');
  assert.equal((server.match(/registerLive\(/g) || []).length, 1);
  assert.doesNotMatch(server.replace(/\/\/.*$/gm, ''), /api\/v1\/live/); // only src/live.js serves it
});

// The meetings service refuses nulls where it wants strings and events without timed start/end (the first live run, 2026-11-20:
// 422 on event.start and summary.speakers[1].name).
test('meetingBody matches the meetings service: no nulls, events only with timed start and end', () => {
  const segs = [{ speaker: 'them', t0: 1, t1: 4, text: 'Hello there' }];
  const summary = parseSummary('{"title":"Pilot","speakers":[{"speaker":"me","name":"Alex"},{"speaker":"them","name":null,"role":null}],"action_items":[{"task":"Send it","owner":null,"due":null}],"language":"en"}');
  const b = meetingBody({ id: 'X', startedAt: Date.parse('2026-11-20T10:00:00Z'), endedAt: Date.parse('2026-11-20T10:05:00Z'), language: 'en', segments: segs, summary,
    event: { title: 'Sync', start: '2026-11-20T11:00:00+01:00', end: '2026-11-20T11:30:00+01:00', attendees: [{ name: 'Ann', email: null }, { email: 'b@x.example' }, {}] } });
  const nulls = [];
  const walk = (v, p) => { if (v === null) nulls.push(p); else if (v && typeof v === 'object') for (const [k, x] of Object.entries(v)) walk(x, `${p}.${k}`); };
  walk(b, 'body');
  assert.deepEqual(nulls, []);
  assert.equal(b.duration_s, 300);
  assert.deepEqual(b.event.attendees, [{ name: 'Ann', email: '' }, { name: '', email: 'b@x.example' }]);
  assert.deepEqual(b.participants, [{ name: 'Ann' }, { name: 'b@x.example', email: 'b@x.example' }]);
  assert.deepEqual(b.summary.speakers[1], { speaker: 'them', name: '', role: '', evidence: '' });
  assert.equal(b.title, 'Pilot');
  for (const ev of [{ title: 'Only a title' }, { start: '2026-11-20', end: '2026-11-21' }, { start: '2026-11-20T11:00:00', end: '2026-11-20T12:00:00' }]) {
    const x = meetingBody({ id: 'Y', startedAt: 0, endedAt: 1000, language: 'en', segments: segs, event: ev });
    assert.equal(x.event, undefined, JSON.stringify(ev));
  }
  assert.equal(meetingBody({ id: 'Z', startedAt: 0, endedAt: 1000, language: 'en', segments: segs, event: { title: 'Named by the invite' } }).title, 'Named by the invite');
});

// In person (the Android phone on the table): one microphone, speakers not told apart ("room").
test('a room session: in-person rules for the bot, Room lines, and a meeting with the room as its speaker', async (t) => {
  const s = await setup(t);
  bot(s.oc, (p) => (/is over/.test(p.message) ? '{"title":"Budget at the office","speakers":[{"speaker":"room","name":null,"role":"team"}],"language":"ru"}' : (/Reply with just: ready/.test(p.message) ? 'ready' : 'Бюджет 2 млн [00:04].')));
  const c = s.connect();
  await c.open;
  const session = await started(c, { mode: 'room', lang: 'ru', app: 'Android (in person)' });
  assert.equal(session.mode, 'room');
  await until(() => s.live.row(session.id)?.primed, { what: 'the bot warmed up' });
  const sends = () => s.oc.calls.filter((x) => x.method === 'chat.send');
  assert.match(sends()[0].params.message, /in an in-person meeting right now; his phone on the table hears the room/);
  assert.match(sends()[0].params.message, /"Room" is everyone at the table, Alex included/);
  assert.match(sends()[0].params.message, /^In-person meeting: no calendar event/m);
  for (let i = 1; i <= 4; i++) c.send({ type: 'live.segment', session: session.id, seq: i, speaker: 'room', t0: i * 4, t1: i * 4 + 3, text: `Обсуждаем бюджет на следующий квартал, пункт ${i}.`, lang: 'ru' });
  await c.next((f) => f.type === 'live.ack' && f.seq === 4);
  c.send({ type: 'live.ask', id: 'q', session: session.id, question: 'Какой бюджет?', via: 'typed' });
  const done = await c.next((f) => f.type === 'live.answer' && f.state === 'done');
  assert.deepEqual(done.quotes.map((q) => q.speaker), ['room']);
  assert.match(sends()[1].params.message, /\[live meeting, now at 00:19\]/);
  assert.match(sends()[1].params.message, /\[00:04\] Room: Обсуждаем бюджет/);
  c.send({ type: 'live.end', id: 'e', session: session.id });
  assert.equal((await c.next((f) => f.type === 'live.ended' && f.state !== 'saving', 5000)).state, 'saved');
  assert.match(sends()[2].params.message, /The meeting is over/);
  assert.match(sends()[2].params.message, /"speaker": "room"/);
  const post = s.ms.calls.find((x) => x.method === 'POST').body;
  assert.deepEqual([...new Set(post.segments.map((x) => x.speaker))], ['room']);
  assert.equal(post.owner_speaker, 'me'); // he is not told apart: the meetings service names nobody as him
  assert.equal(post.language, 'ru');
  assert.deepEqual(post.summary.speakers.map((x) => x.speaker), ['room']);
});

// Companion: his phone follows the call on his Mac (transcript, questions and answers, the end) and asks from it.
test('a joined device follows the open session, asks from it, and the device that started it sees nothing new', async (t) => {
  const s = await setup(t);
  bot(s.oc, (p) => (/Reply with just: ready/.test(p.message) ? 'ready' : /is over/.test(p.message) ? '{"title":"Pilot"}' : `Answer to: ${p.message.split('His question')[1].slice(0, 40)} [00:05]`));
  const phone = s.connect();
  await phone.open;
  phone.send({ type: 'live.join', id: 'j1' });
  const none = await phone.next((f) => f.type === 'live.joined');
  assert.deepEqual([none.id, none.session, none.segments, none.answers], ['j1', null, [], []]);

  const mac = s.connect();
  await mac.open;
  const session = await started(mac, { app: 'zoom', event: { title: 'Pilot', attendees: [{ name: 'Ann Lee' }] } });
  assert.equal((await phone.next((f) => f.type === 'live.opened')).session.id, session.id);
  assert.equal((await phone.next((f) => f.type === 'live.context')).event.title, 'Pilot');
  mac.send({ type: 'live.segment', session: session.id, seq: 1, speaker: 'them', t0: 5, t1: 9, text: 'The pilot is 40 thousand.' });
  mac.send({ type: 'live.segment', session: session.id, seq: 1, speaker: 'them', t0: 5, t1: 9, text: 'The pilot is 40 thousand.' }); // resent: stored once, shown once
  mac.send({ type: 'live.segment', session: session.id, seq: 2, speaker: 'me', t0: 10, t1: 12, text: 'For how long?' });
  await mac.next((f) => f.type === 'live.ack' && f.seq === 2);
  const tr1 = await phone.next((f) => f.type === 'live.transcript');
  const tr2 = await phone.next((f) => f.type === 'live.transcript');
  assert.deepEqual([tr1.session, tr1.segments[0].seq, tr2.segments[0].seq, tr2.segments[0].speaker], [session.id, 1, 2, 'me']);
  await sleep(30);
  assert.equal(phone.got.filter((f) => f.type === 'live.transcript').length, 2);

  // The phone asks discreetly: the answer comes to the phone; the Mac's socket gets no new frame types.
  phone.send({ type: 'live.ask', id: 'p1', session: session.id, question: 'How much is the pilot?', via: 'typed' });
  const pdone = await phone.next((f) => f.type === 'live.answer' && f.id === 'p1' && f.state === 'done');
  assert.match(pdone.text, /How much is the pilot/);
  assert.deepEqual(pdone.quotes.map((q) => q.t), [5]);
  await sleep(20);
  assert.equal(phone.got.filter((f) => f.id === 'p1' && f.state === 'done').length, 1); // its own answer once, not echoed back
  assert.ok(!phone.got.some((f) => f.type === 'live.question' && f.id === 'p1'));
  // The Mac asks: the phone sees the question and the same answer.
  mac.send({ type: 'live.ask', id: 'm1', session: session.id, question: 'And the duration?', via: 'voice' });
  const mdone = await mac.next((f) => f.type === 'live.answer' && f.id === 'm1' && f.state === 'done');
  const q = await phone.next((f) => f.type === 'live.question' && f.id === 'm1');
  assert.deepEqual([q.session, q.question, q.via], [session.id, 'And the duration?', 'voice']);
  const seen = await phone.next((f) => f.type === 'live.answer' && f.id === 'm1' && f.state === 'done');
  assert.deepEqual([seen.session, seen.text, seen.quotes], [session.id, mdone.text, mdone.quotes]);
  assert.deepEqual([...new Set(mac.got.map((f) => f.type))].sort(), ['live.ack', 'live.answer', 'live.context', 'live.started']);
  assert.ok(!mac.got.some((f) => f.id === 'p1'));

  // A device joining late gets what was said and asked so far.
  const late = s.connect();
  await late.open;
  late.send({ type: 'live.join', id: 'j2' });
  const j = await late.next((f) => f.type === 'live.joined');
  assert.equal(j.session.id, session.id);
  assert.deepEqual(j.segments.map((x) => [x.seq, x.speaker, x.text]), [[1, 'them', 'The pilot is 40 thousand.'], [2, 'me', 'For how long?']]);
  assert.deepEqual(j.answers.map((a) => [a.id, a.question, a.via, a.state]), [['p1', 'How much is the pilot?', 'typed', 'done'], ['m1', 'And the duration?', 'voice', 'done']]);
  assert.equal(j.answers[1].text, mdone.text);

  // The Mac ends the call: joined devices hear it end and get the meeting.
  for (let i = 3; i <= 6; i++) mac.send({ type: 'live.segment', session: session.id, seq: i, speaker: 'them', t0: i * 10, t1: i * 10 + 5, text: 'a few more words said in this call here' });
  await mac.next((f) => f.type === 'live.ack' && f.seq === 6);
  mac.send({ type: 'live.end', id: 'e', session: session.id });
  assert.equal((await phone.next((f) => f.type === 'live.ended' && f.state === 'saving')).session.id, session.id);
  const ended = await phone.next((f) => f.type === 'live.ended' && f.state === 'saved', 5000);
  assert.equal(ended.session.meeting.link, 'suslik://meeting/20261120-live-1');
  // Joined: only frames for him, and nothing that could carry sound.
  assert.doesNotMatch(JSON.stringify(phone.got), /audio|pcm|wav/i);
  late.send({ type: 'live.join', id: 'j3' });
  assert.equal((await late.next((f) => f.type === 'live.joined' && f.id === 'j3')).session, null);
});

test('a joined device hears a session the sweep ends, and stops hearing once its socket closes', async (t) => {
  let now = Date.now();
  const s = await setup(t);
  s.live.now = () => now;
  bot(s.oc, (p) => (/is over/.test(p.message) ? '{"title":"Swept"}' : 'ready'));
  const mac = s.connect();
  await mac.open;
  const a = await started(mac);
  const phone = s.connect();
  await phone.open;
  phone.send({ type: 'live.join', id: 'j' });
  assert.equal((await phone.next((f) => f.type === 'live.joined')).session.id, a.id);
  for (let i = 1; i <= 3; i++) mac.send({ type: 'live.segment', session: a.id, seq: i, speaker: 'them', t0: i, t1: i + 1, text: 'one two three four five six seven eight' });
  await mac.next((f) => f.type === 'live.ack' && f.seq === 3);
  now += 46 * 60_000;
  await s.live.sweep();
  assert.equal((await phone.next((f) => f.type === 'live.ended' && f.state === 'saved', 5000)).session.id, a.id);
  phone.ws.close();
  await phone.closed;
  await until(() => s.live.watchers.get(1).size === 0, { what: 'the closed phone to stop watching' });
});

test('sessions stored before rooms existed read as calls, and rooms start on the old table', async () => {
  const db = openDb(':memory:');
  db.exec(`CREATE TABLE live_sessions (id TEXT PRIMARY KEY, user_id INTEGER NOT NULL, started_at INTEGER NOT NULL, last_at INTEGER NOT NULL, ended_at INTEGER, state TEXT NOT NULL DEFAULT 'open', lang TEXT NOT NULL DEFAULT 'auto', app TEXT, event TEXT, people TEXT, oc_key TEXT, oc_session_id TEXT, primed INTEGER NOT NULL DEFAULT 0, told_through INTEGER NOT NULL DEFAULT 0, meeting_id TEXT, meeting_title TEXT, error TEXT)`);
  db.prepare('INSERT INTO live_sessions (id, user_id, started_at, last_at) VALUES (?, 1, 1, 1)').run('old');
  const live = new LiveSessions({ db, oc: null });
  assert.equal(live.view(live.row('old')).mode, 'call');
  assert.equal((await live.start(1, { id: 'n', mode: 'room' })).mode, 'room');
});

// ---- quick actions (owner: Fireflies' Live Assist buttons: suggest questions, catch up, summary, action items)

test('quick actions: live.ask names one of the four actions; its question (the label) may be left out', () => {
  assert.deepEqual(Object.keys(QUICK), ['questions', 'catchup', 'summary', 'actions']);
  for (const action of Object.keys(QUICK)) {
    assert.equal(parseFrame(JSON.stringify({ type: 'live.ask', id: 'q', session: 'S1', action })).action, action);
    assert.equal(parseFrame(JSON.stringify({ type: 'live.ask', id: 'q', session: 'S1', action, question: 'Итоги на сейчас', via: 'typed' })).question, 'Итоги на сейчас');
  }
  const bad = (f, re) => assert.throws(() => parseFrame(JSON.stringify(f)), (e) => e instanceof LiveError && !e.fatal && e.status === 400 && re.test(e.message));
  bad({ type: 'live.ask', id: 'q', session: 'S1', action: 'translate' }, /bad action/);
  bad({ type: 'live.ask', id: 'q', session: 'S1', action: 'toString' }, /bad action/);
  bad({ type: 'live.ask', id: 'q', session: 'S1', action: 'summary', question: '' }, /bad question/);
  bad({ type: 'live.ask', id: 'q', session: 'S1' }, /question is required/);
});

test('catch up: the last minute by the transcript clock, from the latest end back 60 s', () => {
  assert.equal(CATCH_UP_SECONDS, 60);
  const at = (seq, speaker, t0, t1) => ({ seq, speaker, t0, t1, text: `line ${seq}` });
  const segs = [
    at(1, 'them', 2, 20),
    at(2, 'me', 25, 39.9), // ended just before the window
    at(3, 'them', 30, 40), // ends exactly where the window opens: not in it
    at(4, 'them', 35, 41), // still being said when the window opens: in it
    at(5, 'me', 60, 70),
    at(6, 'them', 72, 100), // the latest end (them's recognizer runs late): the window is 40–100
    at(7, 'me', 85, 90),
  ];
  const w = catchUpWindow(segs);
  assert.deepEqual([w.from, w.to], [40, 100]);
  assert.deepEqual(w.segments.map((x) => x.seq), [4, 5, 6, 7]);
  // A call shorter than a minute: all of it.
  assert.deepEqual(catchUpWindow(segs.slice(0, 2)).segments.map((x) => x.seq), [1, 2]);
  assert.equal(catchUpWindow(segs.slice(0, 2)).from, 0);
  // Long silence: still the last minute of talk, not an empty window.
  const late = catchUpWindow([at(1, 'them', 10, 20), at(2, 'me', 600, 605)]);
  assert.deepEqual([late.from, late.to, late.segments.map((x) => x.seq)], [545, 605, [2]]);
  // A single moment with no length is kept; nothing said: nothing.
  assert.deepEqual(catchUpWindow([at(1, 'me', 0, 0)]).segments.map((x) => x.seq), [1]);
  assert.deepEqual(catchUpWindow([]), { from: 0, to: 0, segments: [] });
});

test('quick actions: each one routes to its own ask, in the language of its label; a question stays a question', () => {
  const segs = [
    { seq: 1, speaker: 'them', t0: 5, t1: 12, text: 'The pilot is forty thousand.' },
    { seq: 2, speaker: 'me', t0: 70, t1: 75, text: 'Who signs the contract?' },
    { seq: 3, speaker: 'them', t0: 80, t1: 90, text: 'Ann will send the draft by Friday.' },
  ];
  const base = { at: '01:30', news: transcriptLines(segs, 'Alex'), ownerName: 'Alex', segments: segs };
  const marks = { questions: /suggest questions\. Give Alex 3–5 sharp questions/, catchup: /catch up\. .*last minute of the call, 00:30–01:30/, summary: /summary so far\. Summarize the call/, actions: /action items\. Who owes what so far/ };
  for (const [action, re] of Object.entries(marks)) {
    const m = askMessage({ ...base, action, question: QUICK[action].label });
    assert.match(m, re, action);
    for (const [other, re2] of Object.entries(marks)) if (other !== action) assert.doesNotMatch(m, re2, `${action} also asks ${other}`);
    assert.doesNotMatch(m, /His question/);
    assert.match(m, /^\[live call, now at 01:30\]\nNew transcript since you last looked:\n\[00:05\] Them: The pilot/); // the news as for any ask
  }
  // Catch up spells out the last minute only (the news above it is the whole new transcript).
  const catchup = askMessage({ ...base, action: 'catchup', question: QUICK.catchup.label }).split('Quick action:')[1];
  assert.match(catchup, /\[01:10\] Me \(Alex\): Who signs the contract\?\n\[01:20\] Them: Ann will send the draft by Friday\./);
  assert.doesNotMatch(catchup, /forty thousand/);
  assert.match(catchup, /Retell only these lines, in 2–3 short lines/);
  assert.match(catchup, /Nothing said before 00:30, even if it is related\./);
  // Language: the label's (Russian buttons → Russian answers); questions to ask: the call's own language.
  assert.match(askMessage({ ...base, action: 'summary', question: 'Итоги на сейчас' }), /"Решения:".*In Russian;/);
  assert.match(askMessage({ ...base, action: 'summary', question: 'Summarize so far' }), /"Decisions:".*In English;/);
  assert.match(askMessage({ ...base, action: 'actions', question: 'Задачи' }), /In Russian;/);
  assert.match(askMessage({ ...base, action: 'catchup', question: 'Что я пропустил (последняя минута)' }), /In Russian;/);
  assert.match(askMessage({ ...base, action: 'questions', question: 'Подсказать вопросы' }), /in the language the call is held in/);
  // Rooms are meetings.
  assert.match(askMessage({ ...base, mode: 'room', action: 'catchup', question: 'Catch up' }), /last minute of the meeting/);
  // A typed or spoken question is untouched by all this.
  assert.match(askMessage({ ...base, question: 'Who is Ann?', via: 'voice' }), /\n\nHis question \(spoken\): Who is Ann\?$/);
  assert.doesNotMatch(askMessage({ ...base, question: 'Who is Ann?' }), /Quick action/);
});

test('quick actions over the socket: streamed into the usual answer card, the last minute cut on the server, joined devices see the label', async (t) => {
  const s = await setup(t);
  bot(s.oc, (p) => (/Reply with just: ready/.test(p.message) ? 'ready' : /Quick action: catch up/.test(p.message) ? '• Ann will send the draft by Friday [02:20].\n• Alex asked who signs [02:10].' : '• Pilot is $40k [00:05].'));
  const phone = s.connect();
  await phone.open;
  phone.send({ type: 'live.join', id: 'j' });
  await phone.next((f) => f.type === 'live.joined');
  const c = s.connect();
  await c.open;
  const session = await started(c);
  // Nothing said yet: Catch up answers at once, without the bot.
  await until(() => s.live.row(session.id)?.primed, { what: 'the bot warmed up' });
  const before = s.oc.calls.filter((x) => x.method === 'chat.send').length;
  c.send({ type: 'live.ask', id: 'c0', session: session.id, action: 'catchup', question: 'Что я пропустил (последняя минута)' });
  const empty = await c.next((f) => f.type === 'live.answer' && f.id === 'c0' && f.state === 'done');
  assert.deepEqual([empty.text, empty.quotes], ['Пока ничего не сказано.', []]);
  assert.equal(s.oc.calls.filter((x) => x.method === 'chat.send').length, before);

  const lines = [[1, 'them', 5, 12, 'The pilot is forty thousand for three months.'], [2, 'me', 40, 45, 'And support?'], [3, 'them', 70, 79, 'Support is included.'],
    [4, 'me', 130, 135, 'Who signs the contract?'], [5, 'them', 140, 150, 'Ann will send the draft by Friday.']];
  for (const [seq, speaker, t0, t1, text] of lines) c.send({ type: 'live.segment', session: session.id, seq, speaker, t0, t1, text });
  await c.next((f) => f.type === 'live.ack' && f.seq === 5);

  c.send({ type: 'live.ask', id: 'c1', session: session.id, action: 'catchup', question: 'Catch up (last 1 min)', via: 'typed' });
  assert.equal((await c.next((f) => f.type === 'live.answer' && f.id === 'c1' && f.state === 'thinking')).id, 'c1');
  assert.equal((await c.next((f) => f.type === 'live.answer' && f.id === 'c1' && f.state === 'delta')).text, '• Ann');
  const done = await c.next((f) => f.type === 'live.answer' && f.id === 'c1' && f.state === 'done');
  assert.deepEqual(done.quotes.map((q) => [q.t, q.speaker]), [[140, 'them'], [130, 'me']]);
  const msg = s.oc.calls.filter((x) => x.method === 'chat.send').at(-1).params.message;
  const minute = msg.split('Quick action:')[1];
  assert.match(minute, /01:30–02:30/);
  assert.match(minute, /\[02:10\] Me \(Alex\): Who signs the contract\?\n\[02:20\] Them: Ann will send/);
  assert.doesNotMatch(minute, /forty thousand|And support|Support is included/);
  assert.match(msg.split('Quick action:')[0], /\[00:05\] Them: The pilot is forty thousand/); // the bot still gets everything new
  // The phone sees which button it was, under its label.
  const q = await phone.next((f) => f.type === 'live.question' && f.id === 'c1');
  assert.deepEqual([q.question, q.action, q.via], ['Catch up (last 1 min)', 'catchup', 'typed']);

  // No label sent: the gateway's own; a device joining later gets the action too.
  c.send({ type: 'live.ask', id: 's1', session: session.id, action: 'summary' });
  await c.next((f) => f.type === 'live.answer' && f.id === 's1' && f.state === 'done');
  assert.match(s.oc.calls.filter((x) => x.method === 'chat.send').at(-1).params.message, /Quick action: summary so far\. .*"Decisions:"/);
  const late = s.connect();
  await late.open;
  late.send({ type: 'live.join', id: 'j2' });
  const j = await late.next((f) => f.type === 'live.joined' && f.id === 'j2');
  assert.deepEqual(j.answers.map((a) => [a.id, a.question, a.action || null]), [['c0', 'Что я пропустил (последняя минута)', 'catchup'], ['c1', 'Catch up (last 1 min)', 'catchup'], ['s1', 'Summarize so far', 'summary']]);
  // Quick actions are asks: the same limits.
  assert.equal(s.live.asksMinute.hits.get(1).length, 3);
});

// Surviving restarts (a deploy during a call; the gateway ended it with fewer than 20
// words and the transcript was gone). The gateway keeps a call in SQLite across its own restarts, ends it only once it
// has every segment the app made, and finishes saves a restart cut short.
const words = (i) => `segment ${i} has more than a handful of words in it`;
const tmpDb = () => path.join(fs.mkdtempSync(path.join(os.tmpdir(), 'suslik-live-db-')), 'suslik.sqlite');

test('a gateway restart mid-call: the app resumes the same session, sends what it lacks, and the call is saved whole', async (t) => {
  const dbPath = tmpDb();
  const before = await setup(t, { dbPath });
  bot(before.oc, (p) => (/The call is over/.test(p.message) ? '{"title":"Pilot"}' : 'ready'));
  const c = before.connect();
  await c.open;
  const a = await started(c);
  for (let i = 1; i <= 4; i++) c.send({ type: 'live.segment', session: a.id, seq: i, speaker: i % 2 ? 'them' : 'me', t0: i * 5, t1: i * 5 + 3, text: words(i) });
  await c.next((f) => f.type === 'live.ack' && f.seq === 4);
  const oc = before.live.row(a.id).oc_key;
  await before.stop();
  assert.equal((await c.closed).code !== undefined, true);

  const after = await setup(t, { dbPath, meetingsApi: async (method, p) => (p.startsWith('/v1/calendar') ? { event: null } : { id: 'M9', status: 'queued' }) });
  bot(after.oc, (p) => (/The call is over/.test(p.message) ? '{"title":"Pilot"}' : 'ready'));
  const c2 = after.connect();
  await c2.open;
  c2.send({ type: 'live.resume', id: 'r', session: a.id });
  const resumed = (await c2.next((f) => f.type === 'live.started' && f.id === 'r')).session;
  assert.equal(resumed.state, 'open');
  assert.equal(resumed.lastSeq, 4);
  assert.equal(resumed.stored, 4);
  assert.equal(after.live.row(a.id).oc_key, oc, 'the bot session is the same one');
  // The app sends again what was never acked (3 and 4 were, but a resend is harmless), then the rest.
  for (let i = 3; i <= 8; i++) c2.send({ type: 'live.segment', session: a.id, seq: i, speaker: 'them', t0: i * 5, t1: i * 5 + 3, text: words(i) });
  await c2.next((f) => f.type === 'live.ack' && f.seq === 8);
  c2.send({ type: 'live.end', id: 'e', session: a.id, count: 8 });
  const ended = await c2.next((f) => f.type === 'live.ended' && f.id === 'e' && f.state !== 'saving', 5000);
  assert.equal(ended.state, 'saved');
  const body = after.ms.calls.find((x) => x.method === 'POST').body;
  assert.deepEqual(body.segments.map((x) => x.text), [1, 2, 3, 4, 5, 6, 7, 8].map(words));
});

// 2026-12-04: the owner's question was answered by the bot, but the app had reconnected meanwhile; the answer went to
// the socket it had lost and the card never got it.
test('an answer goes to the socket that carries the call now, and a resume lists the call\'s questions', async (t) => {
  const s = await setup(t);
  let release;
  const held = new Promise((r) => { release = r; });
  s.oc.onSend = async (params) => {
    if (!/Reply with just: ready/.test(params.message)) await held;
    const text = /Reply with just: ready/.test(params.message) ? 'ready' : 'Ann asked for the pilot price [00:05].';
    s.oc.push('chat', { sessionKey: params.sessionKey, runId: params.idempotencyKey, state: 'final', message: { role: 'assistant', content: [{ type: 'text', text }] } });
  };
  const c = s.connect();
  await c.open;
  const a = await started(c);
  c.send({ type: 'live.segment', session: a.id, seq: 1, speaker: 'them', t0: 5, t1: 8, text: 'What is the pilot price?' });
  await c.next((f) => f.type === 'live.ack' && f.seq === 1);
  c.send({ type: 'live.ask', id: 'q-lost', session: a.id, question: 'What did Ann ask?' });
  await c.next((f) => f.type === 'live.answer' && f.id === 'q-lost' && f.state === 'thinking');
  // The app's socket goes while the bot answers; it comes back on a new one and resumes the call.
  c.ws.terminate();
  await c.closed;
  const c2 = s.connect();
  await c2.open;
  c2.send({ type: 'live.resume', id: 'r', session: a.id });
  const resumed = (await c2.next((f) => f.type === 'live.started' && f.id === 'r')).session;
  assert.deepEqual(resumed.answers, [{ id: 'q-lost', state: 'thinking' }]);
  release();
  const done = await c2.next((f) => f.type === 'live.answer' && f.id === 'q-lost' && f.state === 'done');
  assert.equal(done.text, 'Ann asked for the pilot price [00:05].');
  assert.deepEqual(done.quotes.map((q) => q.t), [5]);
  // A later resume has the finished answer, for an app that missed it again.
  c2.send({ type: 'live.resume', id: 'r2', session: a.id });
  const again = (await c2.next((f) => f.type === 'live.started' && f.id === 'r2')).session;
  assert.deepEqual(again.answers.map((x) => [x.id, x.state, x.text]), [['q-lost', 'done', 'Ann asked for the pilot price [00:05].']]);
});

test('end with a count waits for every segment: 409 with what is stored, the call stays open, then it is saved', async (t) => {
  const s = await setup(t);
  bot(s.oc, (p) => (/The call is over/.test(p.message) ? '{"title":"T"}' : 'ready'));
  const c = s.connect();
  await c.open;
  const a = await started(c);
  for (const i of [1, 2, 5]) c.send({ type: 'live.segment', session: a.id, seq: i, speaker: 'them', t0: i, t1: i + 1, text: words(i) });
  await c.next((f) => f.type === 'live.ack' && f.seq === 5);
  c.send({ type: 'live.end', id: 'e1', session: a.id, count: 5 });
  const refused = await c.next((f) => f.type === 'live.error' && f.id === 'e1');
  assert.equal(refused.status, 409);
  assert.equal(refused.of, 'live.end');
  assert.equal(refused.stored, 3);
  assert.equal(s.live.row(a.id).state, 'open');
  assert.equal(s.ms.calls.filter((x) => x.method === 'POST').length, 0);
  for (const i of [3, 4]) c.send({ type: 'live.segment', session: a.id, seq: i, speaker: 'me', t0: i, t1: i + 1, text: words(i) });
  await c.next((f) => f.type === 'live.ack' && f.seq === 4);
  c.send({ type: 'live.end', id: 'e2', session: a.id, count: 5 });
  assert.equal((await c.next((f) => f.type === 'live.ended' && f.id === 'e2' && f.state !== 'saving', 5000)).state, 'saved');
  assert.equal(s.ms.calls.find((x) => x.method === 'POST').body.segments.length, 5);
  // Ending again answers with the state it has: no second meeting.
  c.send({ type: 'live.end', id: 'e3', session: a.id, count: 5 });
  assert.equal((await c.next((f) => f.type === 'live.ended' && f.id === 'e3')).state, 'saved');
  assert.equal(s.ms.calls.filter((x) => x.method === 'POST').length, 1);
  // Under 20 words, but not all here yet: refused rather than thrown away.
  const b = await started(c);
  c.send({ type: 'live.segment', session: b.id, seq: 1, speaker: 'me', t0: 1, t1: 2, text: 'Hello?' });
  await c.next((f) => f.type === 'live.ack' && f.seq === 1);
  c.send({ type: 'live.end', id: 'e4', session: b.id, count: 2 });
  assert.equal((await c.next((f) => f.type === 'live.error' && f.id === 'e4')).status, 409);
  assert.equal(s.live.row(b.id).state, 'open');
  assert.equal(s.db.prepare('SELECT COUNT(*) AS n FROM live_segments WHERE session_id = ?').get(b.id).n, 1);
});

test('a save a restart cut short is saved again by the sweep, with the record the bot already wrote', async (t) => {
  const dbPath = tmpDb();
  let release;
  const hold = new Promise((r) => { release = r; });
  const before = await setup(t, { dbPath, meetingsApi: async (method, p) => { if (p.startsWith('/v1/calendar')) return { event: null }; await hold; return { id: 'never' }; } });
  let summaries = 0;
  bot(before.oc, (p) => (/The call is over/.test(p.message) ? (summaries++, '{"title":"Budget review"}') : 'ready'));
  const c = before.connect();
  await c.open;
  const a = await started(c);
  for (let i = 1; i <= 3; i++) c.send({ type: 'live.segment', session: a.id, seq: i, speaker: 'them', t0: i, t1: i + 1, text: words(i) });
  await c.next((f) => f.type === 'live.ack' && f.seq === 3);
  c.send({ type: 'live.end', id: 'e', session: a.id, count: 3 });
  await c.next((f) => f.type === 'live.ended' && f.state === 'saving');
  await until(() => before.live.row(a.id).summary, { what: 'the summary made before the deploy' });
  assert.equal(summaries, 1);
  await before.stop(); // the deploy, mid-save
  release();

  const after = await setup(t, { dbPath });
  bot(after.oc, (p) => (/The call is over/.test(p.message) ? (summaries++, '{"title":"Other"}') : 'ready'));
  assert.equal(after.live.row(a.id).state, 'failed');
  assert.match(after.live.row(a.id).error, /restart/);
  await after.live.sweep();
  const row = after.live.row(a.id);
  assert.equal(row.state, 'saved');
  assert.equal(row.meeting_title, 'Budget review');
  assert.equal(summaries, 1, 'the bot is not asked again');
  assert.equal(after.ms.calls.find((x) => x.method === 'POST').body.segments.length, 3);
});

test('failed saves are retried by the sweep on a backoff, and stop after the last planned try', async (t) => {
  let now = Date.now();
  const s = await setup(t, { meetingsApi: async (method, p) => { if (p.startsWith('/v1/calendar')) return { event: null }; throw Object.assign(new Error('meetings 502'), { status: 502 }); } });
  s.live.now = () => now;
  bot(s.oc, (p) => (/The call is over/.test(p.message) ? '{"title":"T"}' : 'ready'));
  const c = s.connect();
  await c.open;
  const a = await started(c);
  for (let i = 1; i <= 3; i++) c.send({ type: 'live.segment', session: a.id, seq: i, speaker: 'them', t0: i, t1: i + 1, text: words(i) });
  await c.next((f) => f.type === 'live.ack' && f.seq === 3);
  c.send({ type: 'live.end', id: 'e', session: a.id, count: 3 });
  assert.equal((await c.next((f) => f.type === 'live.ended' && f.id === 'e' && f.state !== 'saving', 5000)).state, 'failed');
  const posts = () => s.ms.calls.filter((x) => x.method === 'POST').length;
  assert.equal(posts(), 1);
  await s.live.sweep();
  assert.equal(posts(), 1, 'not before its time');
  for (let i = 0; i < RETRY_MINUTES.length; i++) {
    now += RETRY_MINUTES[i] * 60_000;
    await s.live.sweep();
    assert.equal(posts(), i + 2);
  }
  assert.equal(s.live.row(a.id).retry_at, null);
  now += 24 * 3_600_000;
  await s.live.sweep();
  assert.equal(posts(), RETRY_MINUTES.length + 1, 'no more automatic tries');
  assert.equal(s.db.prepare('SELECT COUNT(*) AS n FROM live_segments WHERE session_id = ?').get(a.id).n, 3, 'the transcript is still kept');
});

test('live status: a call heard from lately counts, a quiet one or a failed save does not, a save in progress does; pongs keep a call fresh', async (t) => {
  let now = Date.now();
  // The heartbeat runs on a mocked interval moved by hand: a real 40 ms beat on a stalled CI box came round before
  // the pong to the last one was read, and dropped a live socket.
  t.mock.timers.enable({ apis: ['setInterval'] });
  const s = await setup(t, { heartbeatMs: 40 });
  s.live.now = () => now;
  bot(s.oc, 'ready');
  assert.deepEqual(liveStatus(s.db, now), { active: 0, sessions: [] });
  const c = s.connect();
  await c.open;
  const a = await started(c);
  let st = liveStatus(s.db, now);
  assert.equal(st.active, 1);
  assert.deepEqual(Object.keys(st.sessions[0]).sort(), ['active', 'app', 'id', 'lastSeenSecondsAgo', 'mode', 'segments', 'startedAt', 'state']);
  assert.equal(st.sessions[0].id, a.id);
  now += ACTIVE_MS + 1000;
  // The socket answers the gateway's pings: seen just now.
  t.mock.timers.tick(40);
  await until(() => liveStatus(s.db, now).active === 1, { what: `the pong to count (${JSON.stringify(liveStatus(s.db, now))})` });
  c.ws.terminate();
  now += ACTIVE_MS + 1000;
  st = liveStatus(s.db, now);
  assert.equal(st.active, 0);
  assert.equal(st.sessions[0].state, 'open');
  s.db.prepare("UPDATE live_sessions SET state = 'saving' WHERE id = ?").run(a.id);
  assert.equal(liveStatus(s.db, now).active, 1);
  s.db.prepare("UPDATE live_sessions SET state = 'failed' WHERE id = ?").run(a.id);
  assert.equal(liveStatus(s.db, now).active, 0);
  s.db.prepare("UPDATE live_sessions SET state = 'saved' WHERE id = ?").run(a.id);
  assert.deepEqual(liveStatus(s.db, now).sessions, []);
});

test('live status reads a database from before seen_at, and one without live tables', () => {
  const db = openDb(':memory:');
  assert.deepEqual(liveStatus(db), { active: 0, sessions: [] });
  const now = Date.now();
  // The tables as deployed before 2026-11-25.
  db.exec(`CREATE TABLE live_sessions (id TEXT PRIMARY KEY, user_id INTEGER NOT NULL, started_at INTEGER NOT NULL, last_at INTEGER NOT NULL,
    ended_at INTEGER, state TEXT NOT NULL DEFAULT 'open', lang TEXT NOT NULL DEFAULT 'auto', mode TEXT NOT NULL DEFAULT 'call', app TEXT,
    event TEXT, people TEXT, oc_key TEXT, oc_session_id TEXT, primed INTEGER NOT NULL DEFAULT 0, told_through INTEGER NOT NULL DEFAULT 0,
    meeting_id TEXT, meeting_title TEXT, error TEXT);
    CREATE TABLE live_segments (session_id TEXT NOT NULL, seq INTEGER NOT NULL, speaker TEXT NOT NULL, t0 REAL NOT NULL, t1 REAL NOT NULL,
    text TEXT NOT NULL, lang TEXT, PRIMARY KEY (session_id, seq));`);
  db.prepare("INSERT INTO live_sessions (id, user_id, started_at, last_at, app) VALUES ('old', 1, ?, ?, 'Zoom')").run(now - 60_000, now - 30_000);
  assert.equal(liveStatus(db, now).active, 1);
  // Opening it as the gateway does adds the new columns and keeps the session.
  const live = new LiveSessions({ db, oc: null, now: () => now + 20 * 60_000 });
  assert.equal(live.row('old').state, 'open');
  assert.equal(liveStatus(db, now + 20 * 60_000).active, 0, 'quiet for 20 min');
  live.seen('old');
  assert.equal(liveStatus(db, now + 20 * 60_000).active, 1, 'a pong on the migrated table');
});

test('suslik-admin live status: one line of JSON, exit 3 while a call goes on, 0 when none', () => {
  // The data folder inside a folder of its own: the CLI's config makes its keys next to it (dataDir/../keys).
  const dir = path.join(fs.mkdtempSync(path.join(os.tmpdir(), 'suslik-live-cli-')), 'data');
  const env = { ...process.env, SUSLIK_DATA_DIR: dir, SUSLIK_SECRET_KEY: crypto.randomBytes(32).toString('hex'), NODE_NO_WARNINGS: '1' };
  const run = () => spawnSync(process.execPath, [path.join(HERE, '../src/cli.js'), 'live', 'status'], { env, encoding: 'utf8' });
  const db = openDb(path.join(dir, 'suslik.sqlite'));
  new LiveSessions({ db, oc: null }); // eslint-disable-line no-new
  let r = run();
  assert.equal(r.status, 0, r.stderr);
  assert.deepEqual(JSON.parse(r.stdout), { active: 0, sessions: [] });
  db.prepare("INSERT INTO live_sessions (id, user_id, started_at, last_at, state) VALUES ('c1', 1, ?, ?, 'open')").run(Date.now(), Date.now());
  r = run();
  assert.equal(r.status, 3, r.stderr);
  assert.equal(r.stdout.trim().split('\n').length, 1);
  assert.equal(JSON.parse(r.stdout).sessions[0].id, 'c1');
  db.close();
});
