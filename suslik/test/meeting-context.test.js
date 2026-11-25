// SPDX-License-Identifier: AGPL-3.0-only
import { test } from 'node:test';
import assert from 'node:assert/strict';
import { openDb, Store } from '../src/db.js';
import { Bridge, displayText } from '../src/bridge.js';
import { loadConfig } from './test-config.js';
import { buildMeetingContext, chatTitle, meetingDate, shares, transcriptLines, trimLines, withContext } from '../src/meeting-context.js';
import { FakeOpenClaw } from './fake-openclaw.js';

const settle = async () => { for (let i = 0; i < 20; i++) await new Promise((r) => setTimeout(r, 0)); };

const rec = (id, title, extra = {}) => ({
  id, title, meeting_start: '2026-10-29T14:05:00', duration_s: 1500, participants: ['Person B', 'Alex'],
  description: `Summary of ${title}.`, key_points: ['retention first'], decisions: ['send the deck'],
  action_items: [{ task: 'Send metrics', owner: 'Alex', due: 'Fri' }], ...extra,
});
/** A transcript of `n` lines, each about `len` characters, one every 10 s. */
const detail = (n, len = 80, word = 'line') => ({
  speakers: [{ speaker: 0, label: 'Person B' }, { speaker: 1, label: null }],
  turns: Array.from({ length: n }, (_, i) => ({ speaker: i % 2, start: i * 10, end: i * 10 + 9, text: `${word} ${i} ` + 'x'.repeat(len) })),
});

test('transcript lines carry the time and the speaker', () => {
  const lines = transcriptLines({ speakers: [{ speaker: 0, label: 'Person B' }], turns: [{ speaker: 0, start: 62, end: 70, text: ' hello\n there ' }, { speaker: 3, start: 3725, end: 3730, text: 'bye' }, { speaker: 0, start: 1, text: '  ' }] });
  assert.deepEqual(lines.map((l) => l.text), ['[1:02] Person B: hello there', '[1:02:05] Speaker 3: bye']);
});

test('dates and titles', () => {
  assert.equal(meetingDate('2026-10-29T14:05:00'), 'Oct 29, 14:05');
  assert.equal(meetingDate('2026-10-29T14:05:00', 'ru'), '29 окт., 14:05');
  assert.equal(meetingDate(null), '');
  assert.equal(meetingDate('2026-10-29T14:05:00', 'en', { time: false }), 'Oct 29');
  assert.equal(chatTitle([rec('a', 'Weekly sync')]), 'Weekly sync');
  assert.equal(chatTitle([rec('a', 'Pitch'), rec('b', 'Retro')]), 'Pitch + Retro');
  assert.equal(chatTitle([rec('a', 'A'), rec('b', 'B'), rec('c', 'C')]), '3 meetings');
  assert.equal(chatTitle([rec('a', 'A'), rec('b', 'B'), rec('c', 'C')], 'ru'), '3 встречи');
  assert.equal(chatTitle(Array.from({ length: 5 }, (_, i) => rec(`r${i}`, 'T')), 'ru'), '5 встреч');
  assert.equal(chatTitle(Array.from({ length: 11 }, (_, i) => rec(`r${i}`, 'T')), 'ru'), '11 встреч');
  assert.equal(chatTitle(Array.from({ length: 21 }, (_, i) => rec(`r${i}`, 'T')), 'ru'), '21 встреча');
});

test('shares: short transcripts keep everything, long ones split the rest equally', () => {
  assert.deepEqual(shares([100, 200], 1000), [100, 200]);
  assert.deepEqual(shares([100, 5000, 9000], 1000), [100, 450, 450]);
  assert.deepEqual(shares([0, 5000], 1000), [0, 1000]);
  assert.deepEqual(shares([3000, 3000, 3000], 3000), [1000, 1000, 1000]);
});

test('trimLines keeps whole lines from the start and the end, and names the cut span', () => {
  const lines = transcriptLines(detail(200));
  const all = trimLines(lines, 1e9, 'rec-1');
  assert.equal(all.cut, false);
  assert.equal(all.text.split('\n').length, 200);
  const t = trimLines(lines, 5000, 'rec-1');
  assert.equal(t.cut, true);
  assert.ok(t.text.length <= 5000, `${t.text.length} > 5000`);
  const out = t.text.split('\n');
  assert.match(out[0], /^\[0:00\] Person B: line 0 /);
  assert.match(out[out.length - 1], /line 199 /, 'the end of the meeting is kept');
  const marker = out.find((l) => l.startsWith('[…'));
  assert.match(marker, /lines \d+:\d\d–\d+:\d\d left out to fit; full text: .*discuss\.py transcript rec-1 --from \d+:\d\d --to \d+:\d\d\]$/);
  const head = out.indexOf(marker);
  assert.ok(head > (out.length - 1) / 2, 'most of the share goes to the beginning');
});

test('everything fits: full transcripts, nothing said about trimming', () => {
  const recs = [rec('rec-00000001', 'Pitch'), rec('rec-00000002', 'Retro')];
  const ctx = buildMeetingContext(recs, { 'rec-00000001': detail(20, 40, 'alpha'), 'rec-00000002': detail(30, 40, 'beta') }, { budget: 150_000 });
  assert.equal(ctx.trimmed, false);
  assert.equal(ctx.title, 'Pitch + Retro');
  assert.match(ctx.prompt, /## \[1\] Pitch — Oct 29, 14:05 · 25 min\nid: rec-00000001\nparticipants: Person B, Alex\nsummary: Summary of Pitch\./);
  assert.match(ctx.prompt, /decisions:\n {2}- send the deck/);
  assert.match(ctx.prompt, /action items:\n {2}- Send metrics \(Alex, Fri\)/);
  assert.match(ctx.prompt, /alpha 19 /);
  assert.match(ctx.prompt, /beta 29 /);
  assert.doesNotMatch(ctx.prompt, /\[… \d+ line/);
  assert.match(ctx.message, /^📎 \*\*Context: 2 meetings\*\*\n\n1\. \[Pitch\]\(suslik:\/\/meeting\/rec-00000001\) — Oct 29 · 25 min\n2\. \[Retro\]\(suslik:\/\/meeting\/rec-00000002\)/);
  assert.match(ctx.message, /full transcripts/);
  assert.doesNotMatch(ctx.message, /✂️/);
});

test('over the budget: summaries stay whole, transcripts are trimmed to fit, and the message says so', () => {
  const recs = [rec('rec-00000001', 'Short'), rec('rec-00000002', 'Long'), rec('rec-00000003', 'Longer')];
  const details = { 'rec-00000001': detail(10, 40, 'short'), 'rec-00000002': detail(400, 120, 'long'), 'rec-00000003': detail(900, 120, 'longer') };
  const ctx = buildMeetingContext(recs, details, { budget: 30_000, lang: 'ru' });
  assert.ok(ctx.prompt.length <= 30_000, `${ctx.prompt.length} > 30000`);
  assert.equal(ctx.trimmed, true);
  for (const r of recs) assert.ok(ctx.prompt.includes(`summary: Summary of ${r.title}.`), r.title);
  assert.match(ctx.prompt, /short 9 /, 'the short transcript is whole');
  const [s, l, xl] = ctx.stats;
  assert.equal(s.kept, s.total);
  assert.ok(l.kept < l.total && xl.kept < xl.total);
  assert.ok(Math.abs(l.kept - xl.kept) < 1500, 'the long ones get about the same share');
  assert.match(ctx.prompt, /long 0 [\s\S]*\[… \d+ lines [\s\S]*long 399 /);
  assert.match(ctx.message, /^📎 \*\*Контекст: 3 встречи\*\*/);
  assert.match(ctx.message, /✂️ Расшифровки вместе слишком длинные: я вижу сводки целиком и расшифровки, сокращённые до \d+%/);
});

test('a budget too small for excerpts gives summaries only; a missing transcript is named', () => {
  const recs = Array.from({ length: 20 }, (_, i) => rec(`rec-000000${String(i).padStart(2, '0')}`, `M${i}`));
  const details = Object.fromEntries(recs.slice(1).map((r) => [r.id, detail(300)]));
  const ctx = buildMeetingContext(recs, details, { budget: 20_000 });
  assert.equal(ctx.trimmed, true);
  assert.match(ctx.prompt, /### Transcript of \[1\]\n\(transcript could not be loaded/);
  assert.match(ctx.prompt, /\(transcript left out to fit: use the summary/);
  assert.equal(ctx.title, '20 meetings');
});

test('the hidden preface never shows in the app', () => {
  const sent = withContext('# Context of this chat\nsecret transcript line', 'What did Bryan say?');
  assert.equal(displayText(sent), 'What did Bryan say?');
  assert.equal(displayText('[His message:] alone stays'), '[His message:] alone stays');
});

function discussionServer (calls, { failDetail = null } = {}) {
  const rows = { 'rec-00000001': rec('rec-00000001', 'Pitch'), 'rec-00000002': rec('rec-00000002', 'Retro') };
  return async (method, path, body) => {
    calls.push([method, path, body]);
    if (path === '/v1/discussions') return { start_payload: 'discuss-h1', recordings: body.recording_ids.map((id) => ({ id, title: rows[id].title })) };
    if (path.startsWith('/v1/discussions/threads/')) return { recordings: body?.x ?? Object.values(rows).reverse() }; // out of order on purpose
    const m = /^\/v1\/recordings\/([^/]+)\/detail$/.exec(path);
    if (m) {
      if (m[1] === failDetail) throw new Error('Meetings: 502');
      return detail(5, 30, m[1] === 'rec-00000001' ? 'pitchline' : 'retroline');
    }
    return { remembered: true };
  };
}

test('POST discussions on several meetings: a chat named after them, its context in the first prompt only, then cleared', async () => {
  const store = new Store(openDb(':memory:'));
  const oc = new FakeOpenClaw();
  const bridge = new Bridge({ store, oc, config: loadConfig({ SUSLIK_PACE_MS: '0' }) });
  oc.connect();
  await settle();
  const calls = [];
  const chat = await bridge.discussMeetings(['rec-00000001', 'rec-00000002'], 1, discussionServer(calls), { lang: 'en' });
  const topic = 2_000_000_000 + chat.id;
  assert.ok(topic < 2 ** 31, 'the meetings service takes topic ids below 2^31');
  assert.deepEqual(calls.slice(0, 3).map((c) => c[1]), ['/v1/discussions', '/v1/discussions/discuss-h1/thread', `/v1/discussions/threads/${topic}`]);
  assert.deepEqual(calls.slice(3).map((c) => c[1]).sort(), ['/v1/recordings/rec-00000001/detail', '/v1/recordings/rec-00000002/detail']);
  assert.equal(oc.calls.find((c) => c.method === 'sessions.create').params.key, `agent:main:suslik:meeting:${topic}`);
  assert.equal(chat.title, 'Pitch + Retro');
  assert.deepEqual(chat.meetingIds, ['rec-00000001', 'rec-00000002'], 'in the order picked');
  assert.match(chat.lastMessage.text, /^📎 \*\*Context: 2 meetings\*\*\n\n1\. \[Pitch\]\(suslik:\/\/meeting\/rec-00000001\)/);
  assert.deepEqual(chat.context, { meetings: 2, trimmed: false, chars: store.chatById(chat.id).meeting_context.length });
  assert.ok(bridge.listChats(1).some((c) => c.id === chat.id && c.title === 'Pitch + Retro'), 'in the chat list');

  await bridge.sendText(chat.id, { clientId: 'c1', text: 'Compare them' }, 1);
  const first = oc.calls.filter((c) => c.method === 'chat.send').at(-1).params;
  assert.equal(first.sessionKey, store.chatById(chat.id).session_key);
  assert.match(first.message, /^\[Suslik meeting context[^\n]*\n# Context of this chat: 2 meetings/);
  assert.match(first.message, /pitchline 4 [\s\S]*retroline 4 /, 'both transcripts');
  assert.match(first.message, /\n\[His message:\]\nCompare them$/);
  assert.equal((await bridge.history(chat.id, 0, 10, 1)).messages.at(-1).text, 'Compare them', 'the app shows only what he wrote');
  assert.equal(store.chatById(chat.id).meeting_context, '', 'cleared once it is in the session');

  await bridge.sendText(chat.id, { clientId: 'c2', text: 'And the next steps?' }, 1);
  const second = oc.calls.filter((c) => c.method === 'chat.send').at(-1).params;
  assert.equal(second.message, 'And the next steps?', 'later turns rely on the session history (and the hook), not a second copy');
  assert.equal(second.sessionKey, first.sessionKey, 'same session: the context stays applied');
});

test('POST discussions: a transcript that fails to load leaves its meeting with the summary; the chat still opens', async () => {
  const store = new Store(openDb(':memory:'));
  const oc = new FakeOpenClaw();
  const bridge = new Bridge({ store, oc, config: loadConfig({ SUSLIK_PACE_MS: '0' }) });
  oc.connect();
  await settle();
  const chat = await bridge.discussMeetings(['rec-00000002', 'rec-00000001'], 1, discussionServer([], { failDetail: 'rec-00000002' }), { lang: 'ru' });
  assert.equal(chat.title, 'Retro + Pitch');
  const ctx = store.chatById(chat.id).meeting_context;
  assert.match(ctx, /## \[1\] Retro[\s\S]*summary: Summary of Retro\.[\s\S]*\(transcript could not be loaded/);
  assert.match(ctx, /pitchline 4 /);
  assert.match(chat.lastMessage.text, /^📎 \*\*Контекст: 2 встречи\*\*/);
});

test('discussMeetings refuses other accounts, bad ids and a server without meetings', async () => {
  const store = new Store(openDb(':memory:'));
  const oc = new FakeOpenClaw();
  const bridge = new Bridge({ store, oc, config: loadConfig({ SUSLIK_PACE_MS: '0' }) });
  oc.connect();
  await settle();
  await assert.rejects(bridge.discussMeetings(['rec-00000001'], 2, discussionServer([])), /owner/);
  await assert.rejects(bridge.discussMeetings(['../etc'], 1, discussionServer([])), /recordingIds/);
  await assert.rejects(bridge.discussMeetings(['rec-00000001'], 1, null), /not enabled/);
});

test('POST discussions is idempotent: one chat per client key (also while the first is running), and per selection without one', async () => {
  const store = new Store(openDb(':memory:'));
  const oc = new FakeOpenClaw();
  const bridge = new Bridge({ store, oc, config: loadConfig({ SUSLIK_PACE_MS: '0' }) });
  oc.connect();
  await settle();
  const calls = [];
  const server = discussionServer(calls);
  const ids = ['rec-00000001', 'rec-00000002'];
  // Five taps while the first request is still running (what made chats 178-182 on 2026-11-03).
  const taps = await Promise.all(Array.from({ length: 5 }, () => bridge.discussMeetings(ids, 1, server, { clientKey: 'tap-1' })));
  assert.equal(new Set(taps.map((c) => c.id)).size, 1, 'one chat');
  assert.equal(calls.filter((c) => c[1] === '/v1/discussions').length, 1, 'the meetings service asked once');
  assert.equal(oc.calls.filter((c) => c.method === 'sessions.create').length, 1, 'one OpenClaw session');
  // The same key later (a retry after a lost answer): the same chat, nothing made.
  const again = await bridge.discussMeetings(ids, 1, server, { clientKey: 'tap-1' });
  assert.equal(again.id, taps[0].id);
  assert.equal(again.reused, true);
  assert.equal(calls.filter((c) => c[1] === '/v1/discussions').length, 1);
  // A new key is a new request: a new chat.
  const other = await bridge.discussMeetings(ids, 1, server, { clientKey: 'tap-2' });
  assert.notEqual(other.id, taps[0].id);
  // No key (an older app): the same selection, in any order, within two minutes is the same chat.
  const old = await Promise.all([bridge.discussMeetings(ids, 1, server), bridge.discussMeetings([...ids].reverse(), 1, server)]);
  assert.equal(old[0].id, old[1].id);
  assert.equal((await bridge.discussMeetings(ids, 1, server)).id, old[0].id);
  store.db.prepare("UPDATE discussion_requests SET created_at = created_at - 121 WHERE req_key LIKE 'ids:%'").run();
  assert.notEqual((await bridge.discussMeetings(ids, 1, server)).id, old[0].id, 'asked again later: a new chat');
  // A deleted chat is not handed back.
  await bridge.deleteChat(taps[0].id, 1);
  assert.notEqual((await bridge.discussMeetings(ids, 1, server, { clientKey: 'tap-1' })).id, taps[0].id);
});

test('POST discussions that failed is not remembered: the same key tries again', async () => {
  const store = new Store(openDb(':memory:'));
  const oc = new FakeOpenClaw();
  const bridge = new Bridge({ store, oc, config: loadConfig({ SUSLIK_PACE_MS: '0' }) });
  oc.connect();
  await settle();
  let down = true;
  const ok = discussionServer([]);
  const server = async (m, p, b) => { if (down) throw new Error('Meetings: 502'); return ok(m, p, b); };
  await assert.rejects(bridge.discussMeetings(['rec-00000001'], 1, server, { clientKey: 'k' }), /502/);
  down = false;
  const chat = await bridge.discussMeetings(['rec-00000001'], 1, server, { clientKey: 'k' });
  assert.ok(chat.id && !chat.reused);
});
