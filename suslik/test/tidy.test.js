// SPDX-License-Identifier: AGPL-3.0-only
import { test } from 'node:test';
import assert from 'node:assert/strict';
import crypto from 'node:crypto';
import { openDb, Store } from '../src/db.js';
import { Bridge } from '../src/bridge.js';
import { Folders } from '../src/folders.js';
import { Auth, totpAt } from '../src/auth.js';
import { buildServer } from '../src/server.js';
import { Tidy, cluster, boundJobs, topicOf, parseVerify, chatText, headline, namesIn, CLUSTER_SIM } from '../src/tidy.js';
import { buildDigestContext, digestInput, parseDigest, plainDigest } from '../src/chat-merge.js';
import { loadConfig } from './test-config.js';
import { FakeOpenClaw } from './fake-openclaw.js';

const tick = () => new Promise((r) => setTimeout(r, 0));
const settle = async () => { for (let i = 0; i < 20; i++) await tick(); };

// Vectors by topic: chats about one thing point the same way (a little apart), different things are orthogonal.
const TOPICS = ['golvik', 'northwind', 'sudoku', 'lamp'];
function fakeVector (text) {
  const t = text.toLowerCase();
  const i = TOPICS.findIndex((k) => t.includes(k));
  const v = [0, 0, 0, 0, 0];
  if (i < 0) v[4] = 1; else { v[i] = 1; v[4] = (text.length % 7) / 40; }
  return v;
}

function setup ({ verify = null, digest = null, hint = true } = {}) {
  const store = new Store(openDb(':memory:'));
  const oc = new FakeOpenClaw();
  oc.cronJobs = [];
  const config = loadConfig({ SUSLIK_PACE_MS: '0' });
  const bridge = new Bridge({ store, oc, config });
  const calls = [];
  const embedded = [];
  const ask = async (system, text, schema, opts) => {
    calls.push({ purpose: opts.purpose, text });
    if (opts.purpose === 'verify') {
      if (verify) return JSON.stringify(verify(text));
      const ids = [...text.matchAll(/#(\d+) "([^"]*)"/g)].filter((m) => /golvik/i.test(m[2])).map((m) => Number(m[1]));
      return JSON.stringify({ groups: ids.length > 1 ? [{ ids, about: 'the Golvik trip', title: 'Golvik trip', reason: 'All plan the same 3–6 March trip' }] : [] });
    }
    if (opts.purpose === 'digest') {
      if (digest) return JSON.stringify(digest(text));
      return JSON.stringify({ summary: `About ${/Chat "([^"]+)"/.exec(text)[1]}`, decisions: ['Booked Skyway 3 March'], open: ['Which hotel?'] });
    }
    if (opts.purpose === 'hint') return JSON.stringify({ same: hint });
    throw new Error('unexpected ' + opts.purpose);
  };
  const embed = async (texts) => { embedded.push(...texts); return texts.map(fakeVector); };
  const folders = new Folders({ store, bridge, ask: async () => '{}' });
  const tidy = new Tidy({ store, bridge, folders, config, ask, embed });
  const folder = folders.create(1, { title: 'Travel', emoji: '✈️' });
  return { store, oc, bridge, folders, tidy, folder, calls, embedded, config };
}

async function chat (s, title, lines, { folder = true, userId = 1 } = {}) {
  const c = await s.bridge.createChat('', userId);
  s.store.updateChat(c.id, { title, title_locked: 1, session_key: `agent:main:suslik:${title.replace(/\W+/g, '-')}-${c.id}`, session_id: `sid-${c.id}` });
  for (const [role, text] of lines) s.store.addMessage(c.id, { role, text });
  if (folder) s.folders.addChat(userId, s.folder.id, c.id, { emit: false });
  return c.id;
}

async function golvik (s) {
  const a = await chat(s, 'Flights to Golvik', [['user', 'Find flights to Golvik 3 March'], ['assistant', 'Skyway at 9:40']]);
  const b = await chat(s, 'Golvik hotel', [['user', 'A hotel in Golvik near the harbour'], ['assistant', 'Three options']]);
  const c = await chat(s, 'Dinner in Golvik', [['user', 'Book dinner in Golvik on the 4th'], ['assistant', 'Booked a table by the harbour']]);
  const q = await chat(s, 'Northwind invoice', [['user', 'Pay the Northwind invoice'], ['assistant', 'Done']]);
  return { a, b, c, q };
}

// ---------------------------------------------------------------- pure parts

test('clustering: close chats join, far ones stay apart, the size is bounded', () => {
  const v = (x, y) => { const n = Math.hypot(x, y); return [x / n, y / n]; };
  const items = [{ id: 1, v: v(1, 0) }, { id: 2, v: v(1, 0.1) }, { id: 3, v: v(1, 0.2) }, { id: 4, v: v(0, 1) }, { id: 5, v: v(0.1, 1) }, { id: 6, v: v(1, 1) }];
  const groups = cluster(items, { sim: 0.95 });
  assert.deepEqual(groups.map((g) => g.ids.sort()), [[4, 5], [1, 2, 3]].map((x) => x.sort()).sort((a, b) => a.length - b.length));
  assert.ok(groups.every((g) => g.score >= 0.95));
  assert.deepEqual(cluster(items, { sim: 0.95, max: 2 }).flatMap((g) => g.ids).length, 4, 'at most two per group');
  assert.ok(CLUSTER_SIM > 0.5 && CLUSTER_SIM < 1);
});

test('automations bound to a chat: a session target can move, a creating conversation or its Telegram topic cannot', () => {
  const key = 'agent:main:main:thread:88:4417';
  assert.equal(topicOf(key), '4417');
  assert.equal(topicOf('agent:main:suslik:x'), '');
  const jobs = [
    { id: 'a', name: 'Golvik check', enabled: true, sessionTarget: `session:${key}` },
    { id: 'b', name: 'Watchdog', enabled: true, sessionTarget: 'current', sessionKey: key },
    { id: 'c', name: 'Topic report', enabled: true, sessionTarget: 'isolated', delivery: { mode: 'announce', to: 'telegram:88:topic:4417' } },
    { id: 'd', name: 'Thread report', enabled: true, sessionTarget: 'isolated', delivery: { threadId: 4417 } },
    { id: 'e', name: 'Off', enabled: false, sessionTarget: `session:${key}` },
    { id: 'f', name: 'Elsewhere', enabled: true, sessionTarget: 'session:agent:main:other' },
    { id: 'g', name: 'Main', enabled: true, sessionTarget: 'main' },
  ];
  assert.deepEqual(boundJobs(jobs, key).map((j) => [j.id, j.movable]), [['a', true], ['b', false], ['c', false], ['d', false]]);
  assert.deepEqual(boundJobs(jobs, 'draft:1'), []);
});

test('the model\'s groups are kept to the candidate chats, two or more, each chat once', () => {
  const raw = JSON.stringify({ groups: [
    { ids: [1, 2, 99], about: 'These chats are all about the Golvik trip.', title: '🏔️ "Golvik trip"', reason: 'same trip' },
    { ids: [2, 3], about: 'x', title: 'y', reason: '' },
    { ids: [4], about: 'one', title: 'one', reason: '' },
  ] });
  assert.deepEqual(parseVerify(raw, [1, 2, 3, 4]), [{ ids: [1, 2], about: 'the Golvik trip', title: 'Golvik trip', reason: 'same trip' }]);
  assert.equal(headline(4, 'the Golvik trip'), 'These 4 chats are all about the Golvik trip');
  assert.equal(chatText('T', [{ role: 'user', text: 'q1' }, { role: 'assistant', text: 'a1' }, { role: 'user', text: 'q2' }]), 'T\nq1\nq2\na1');
});

test('digests: the first question and the newest turns go in, the answer is cleaned, links lead back', () => {
  const m = (role, text, date = 1794000000, attachments = '[]') => ({ role, text, date, attachments });
  const msgs = [m('user', 'start here'), ...Array.from({ length: 50 }, (_, i) => m('assistant', `answer ${i} ${'x'.repeat(400)}`)), m('user', 'last question')];
  const input = digestInput(msgs, 3000);
  assert.ok(input.startsWith('Owner: start here') && input.endsWith('Owner: last question') && /messages left out/.test(input) && input.length <= 3100);
  assert.equal(parseDigest('nope'), null);
  assert.deepEqual(parseDigest(JSON.stringify({ summary: ' s ', decisions: Array(9).fill('d'), open: [] })), { summary: 's', decisions: Array(5).fill('d'), open: [] });
  assert.deepEqual(plainDigest([m('user', 'first'), m('assistant', 'a'), m('user', 'second')]), { summary: 'first', decisions: [], open: ['second'] });
  const ctx = buildDigestContext([
    { id: 7, title: 'Flights [Skyway]', messages: [m('user', 'fly', 1794000000, JSON.stringify([{ name: 'ticket.pdf' }]))], digest: { summary: 'Flights booked.', decisions: ['Skyway 3 March'], open: [] } },
    { id: 9, title: 'Hotel', messages: [m('user', 'hotel')], digest: null },
  ]);
  assert.match(ctx.message, /^I combined 2 chats into this one/);
  assert.match(ctx.message, /\*\*\[Flights Skyway\]\(suslik:\/\/chat\/7\)\*\*[^\n]*\nFlights booked\.\nDecided: Skyway 3 March\nFiles: ticket\.pdf/);
  assert.match(ctx.message, /suslik:\/\/chat\/9\)[\s\S]*\nhotel/);
  assert.match(ctx.prompt, /digest of each \(not the transcript\)[\s\S]*Chat "Flights \[Skyway\]" \(chat 7/);
  assert.match(buildDigestContext([{ id: 1, title: 'A', messages: [m('user', 'x')], digest: null }], { lang: 'ru' }).message, /Я объединил 1 чата/);
});

// ---------------------------------------------------------------- computing

test('groups: precomputed per folder, judged once by the model, only changed chats embedded again', async () => {
  const s = setup();
  s.oc.connect();
  await settle();
  const { a, b, c, q } = await golvik(s);
  const r = await s.tidy.compute(1);
  assert.equal(r.made, 1);
  const v = await s.tidy.view(1);
  assert.equal(v.groups.length, 1);
  const g = v.groups[0];
  assert.deepEqual(new Set(g.chatIds), new Set([a, b, c]));
  assert.ok(!g.chatIds.includes(q));
  assert.equal(g.headline, 'These 3 chats are all about the Golvik trip');
  assert.equal(g.title, 'Golvik trip');
  assert.equal(g.reason, 'All plan the same 3–6 March trip');
  assert.deepEqual(g.folderIds, [s.folder.id]);
  assert.ok(g.chats.every((x) => x.state === 'ok' && x.checked && x.title && x.when));
  assert.ok(v.computedAt > 0);

  const embeddedBefore = s.embedded.length;
  const verifiesBefore = s.calls.filter((x) => x.purpose === 'verify').length;
  await s.tidy.compute(1);
  assert.equal(s.embedded.length, embeddedBefore, 'nothing changed: nothing embedded');
  assert.equal(s.calls.filter((x) => x.purpose === 'verify').length, verifiesBefore, 'the same set is not judged twice');
  s.store.addMessage(b, { role: 'user', text: 'Golvik hotel: also a sauna?' });
  await s.tidy.compute(1);
  assert.equal(s.embedded.length, embeddedBefore + 1, 'only the changed chat');
});

test('chats outside the folder, archived, deleted or another account\'s are never grouped', async () => {
  const s = setup();
  const a = await chat(s, 'Golvik flights', [['user', 'Golvik?'], ['assistant', 'yes']]);
  await chat(s, 'Golvik out', [['user', 'Golvik too'], ['assistant', 'ok']], { folder: false });
  const arch = await chat(s, 'Golvik old', [['user', 'Golvik old'], ['assistant', 'ok']]);
  s.store.updateChat(arch, { archived: 1 });
  await chat(s, 'Golvik other', [['user', 'Golvik x'], ['assistant', 'ok']], { userId: 2, folder: false });
  await s.tidy.compute(1);
  assert.deepEqual((await s.tidy.view(1)).groups, []);
  assert.ok(a);
});

test('"Not these" is remembered: the set and sets mostly inside it are not offered again', async () => {
  const s = setup();
  const { a, b, c } = await golvik(s);
  await s.tidy.compute(1);
  const g = (await s.tidy.view(1)).groups[0];
  const v = await s.tidy.dismiss(1, g.id);
  assert.deepEqual(v.groups, []);
  // A fourth Golvik chat: a new candidate set, mostly the dismissed one.
  await chat(s, 'Golvik weather', [['user', 'Golvik weather in March'], ['assistant', 'Rain']]);
  const verifies = s.calls.filter((x) => x.purpose === 'verify').length;
  await s.tidy.compute(1);
  assert.deepEqual((await s.tidy.view(1)).groups, []);
  assert.equal(s.calls.filter((x) => x.purpose === 'verify').length, verifies, 'not even asked');
  assert.deepEqual(new Set(JSON.parse(s.store.db.prepare('SELECT chat_ids FROM tidy_groups WHERE id = ?').get(g.id).chat_ids)), new Set([a, b, c]));
});

// ---------------------------------------------------------------- combining

test('combine: one new chat with a digest per source, in the folder; the originals archived, never deleted; undo', async () => {
  const s = setup();
  s.oc.connect();
  await settle();
  const { a, b, c } = await golvik(s);
  await s.tidy.compute(1);
  const g = (await s.tidy.view(1)).groups[0];
  const r = await s.tidy.combine(1, g.id, { chatIds: [a, b], folderId: s.folder.id, clientKey: 'k1' });
  const made = r.chat;
  assert.equal(made.title, 'Golvik trip');
  assert.deepEqual(made.sourceChatIds, [a, b]);
  assert.ok(s.folders.members(s.folder.id).includes(made.id), 'in the folder it was combined from');
  const first = s.store.messagesBefore(made.id, 0, 10);
  assert.equal(first.length, 1);
  assert.match(first[0].text, new RegExp(`suslik://chat/${a}\\)[\\s\\S]*Booked Skyway 3 March[\\s\\S]*Which hotel\\?[\\s\\S]*suslik://chat/${b}\\)`));
  assert.ok(first[0].text.length < 1500, 'a digest, not the transcripts');
  assert.ok(s.store.chatById(a).archived && s.store.chatById(b).archived && !s.store.chatById(c).archived);
  assert.ok(!s.store.chatById(a).deleted);
  assert.equal(s.calls.filter((x) => x.purpose === 'digest').length, 2);
  // The same tap again: the same result.
  assert.equal((await s.tidy.combine(1, g.id, { chatIds: [a, b], clientKey: 'k1' })).chat.id, made.id);
  await assert.rejects(s.tidy.combine(1, g.id, { chatIds: [a, b] }), /already combined/);
  const v = await s.tidy.view(1);
  assert.deepEqual(v.groups, [], 'done: no longer suggested');
  assert.equal(v.recent.length, 1);
  assert.equal(v.recent[0].text, 'Combined 2 chats into “Golvik trip”');
  assert.ok(v.recent[0].undo.removeLabel && v.recent[0].undo.keepLabel);

  // The first message he sends there carries the digests to the bot, once.
  await s.bridge.sendText(made.id, { clientId: 'c1', text: 'what is left?' });
  await settle();
  assert.match(s.oc.calls.filter((x) => x.method === 'chat.send').pop().params.message, /digest of each[\s\S]*Booked Skyway 3 March[\s\S]*what is left\?/);

  await s.tidy.undo(1, v.recent[0].id, { keepNew: false });
  assert.ok(!s.store.chatById(a).archived && !s.store.chatById(b).archived);
  assert.ok(!s.store.chatById(made.id) || s.store.chatById(made.id).deleted, 'the new chat removed');
  const after = await s.tidy.view(1);
  assert.deepEqual(after.recent, []);
  assert.equal(after.groups.length, 1, 'the suggestion is back');
});

test('undo can keep the new chat', async () => {
  const s = setup();
  s.oc.connect();
  await settle();
  const { a, b } = await golvik(s);
  await s.tidy.compute(1);
  const g = (await s.tidy.view(1)).groups[0];
  const r = await s.tidy.combine(1, g.id, { chatIds: [a, b] });
  await s.tidy.undo(1, r.combine.id, { keepNew: true });
  assert.ok(!s.store.chatById(r.chat.id).deleted);
  assert.ok(!s.store.chatById(a).archived);
});

test('combining needs the bot online and two chats of the suggestion', async () => {
  const s = setup();
  const { a, b, q } = await golvik(s);
  await s.tidy.compute(1);
  const g = (await s.tidy.view(1)).groups[0];
  await assert.rejects(s.tidy.combine(1, g.id, { chatIds: [a, b] }), (e) => e.status === 503 && /not reachable/.test(e.message));
  s.oc.connect();
  await settle();
  await assert.rejects(s.tidy.combine(1, g.id, { chatIds: [a] }), /two or more/);
  await assert.rejects(s.tidy.combine(1, g.id, { chatIds: [a, q] }), /Only chats of this suggestion/);
  await assert.rejects(s.tidy.combine(2, g.id, { chatIds: [a, b] }), /not found/);
  assert.ok(!s.store.chatById(a).archived);
});

test('pinned chats are asked about: unpinned and archived only once he confirms', async () => {
  const s = setup();
  s.oc.connect();
  await settle();
  const { a, b } = await golvik(s);
  await s.bridge.updateChat(a, { pinned: true }, 1);
  await s.tidy.compute(1);
  const g = (await s.tidy.view(1)).groups[0];
  const row = g.chats.find((x) => x.id === a);
  assert.equal(row.state, 'ask');
  assert.match(row.note, /Pinned/);
  assert.deepEqual(row.confirm, [`pinned:${a}`]);
  await assert.rejects(s.tidy.combine(1, g.id, { chatIds: [a, b] }), (e) => e.status === 409 && e.body.confirm[0].token === `pinned:${a}`);
  assert.ok(!s.store.chatById(a).archived, 'nothing changed');
  const r = await s.tidy.combine(1, g.id, { chatIds: [a, b], confirm: [`pinned:${a}`] });
  assert.ok(s.store.chatById(a).archived && !s.store.chatById(a).pinned);
  await s.tidy.undo(1, r.combine.id);
  assert.ok(!s.store.chatById(a).archived && s.store.chatById(a).pinned, 'the pin comes back');
});

test('an automation on a chat moves to the new chat only when confirmed, and back on undo', async () => {
  const s = setup();
  s.oc.connect();
  await settle();
  const { a, b } = await golvik(s);
  const key = s.store.chatById(a).session_key;
  s.oc.cronJobs = [{ id: 'job1', name: 'Golvik price check', enabled: true, sessionTarget: `session:${key}` }];
  await s.tidy.compute(1);
  const g = (await s.tidy.view(1)).groups[0];
  const row = g.chats.find((x) => x.id === a);
  assert.equal(row.state, 'ask');
  assert.equal(row.note, 'Automation “Golvik price check” will move to the new chat');
  await assert.rejects(s.tidy.combine(1, g.id, { chatIds: [a, b] }), (e) => e.status === 409 && e.body.confirm[0].token === `automation:${a}`);
  assert.equal(s.oc.cronJobs[0].sessionTarget, `session:${key}`, 'untouched without his yes');
  const r = await s.tidy.combine(1, g.id, { chatIds: [a, b], confirm: [`automation:${a}`] });
  const fresh = s.store.chatById(r.chat.id);
  assert.ok(!fresh.session_key.startsWith('draft:'), 'the new chat has its session at once');
  assert.equal(s.oc.cronJobs[0].sessionTarget, `session:${fresh.session_key}`);
  const updateAt = s.oc.calls.findIndex((x) => x.method === 'cron.update');
  const archiveAt = s.oc.calls.findIndex((x) => x.method === 'sessions.patch' && x.params.key === key && x.params.archived);
  assert.ok(updateAt >= 0 && archiveAt > updateAt, 'moved before the old session is archived (archiving disables bound jobs)');
  await s.tidy.undo(1, r.combine.id);
  assert.equal(s.oc.cronJobs[0].sessionTarget, `session:${key}`);
});

test('a failed automation move combines nothing', async () => {
  const s = setup();
  s.oc.connect();
  await settle();
  const { a, b } = await golvik(s);
  s.oc.cronJobs = [{ id: 'job1', name: 'Check', enabled: true, sessionTarget: `session:${s.store.chatById(a).session_key}` }];
  await s.tidy.compute(1);
  const g = (await s.tidy.view(1)).groups[0];
  const before = s.store.chats(1).filter((c) => !c.deleted).length;
  s.oc.failCronUpdate = 'nope';
  await assert.rejects(s.tidy.combine(1, g.id, { chatIds: [a, b], confirm: [`automation:${a}`] }), (e) => e.status === 502);
  assert.ok(!s.store.chatById(a).archived && !s.store.chatById(b).archived);
  assert.equal(s.store.chats(1).filter((c) => !c.deleted).length, before, 'the new chat is gone again');
  assert.equal((await s.tidy.view(1)).groups.length, 1);
});

test('held back: an automation that cannot move, background work or a live call keeps a chat out', async () => {
  const s = setup();
  s.oc.connect();
  await settle();
  const { a, b, c } = await golvik(s);
  s.oc.cronJobs = [{ id: 'w', name: 'Watchdog', enabled: true, sessionTarget: 'current', sessionKey: s.store.chatById(a).session_key }];
  s.store.db.prepare("INSERT INTO background_work (id, session_key, chat_id, user_id, status, started_at, data) VALUES ('bg1', 'agent:main:subagent:1', ?, 1, 'running', 1, '{}')").run(b);
  await s.tidy.compute(1);
  // Two of three held back: one chat left, nothing to combine, so no suggestion now.
  assert.deepEqual((await s.tidy.view(1)).groups, []);
  s.store.db.prepare("UPDATE background_work SET status = 'done'").run();
  const g = (await s.tidy.view(1)).groups[0];
  const held = g.chats.find((x) => x.id === a);
  assert.equal(held.state, 'blocked');
  assert.equal(held.checked, false);
  assert.match(held.note, /Watchdog.*can’t be moved/);
  await assert.rejects(s.tidy.combine(1, g.id, { chatIds: [a, b, c] }), (e) => e.status === 409 && /Uncheck it/.test(e.message));
  assert.ok(!s.store.chatById(a).archived);
  await s.tidy.combine(1, g.id, { chatIds: [b, c] });
  assert.ok(!s.store.chatById(a).archived && s.store.chatById(b).archived);
});

// ---------------------------------------------------------------- the hint

test('a new chat whose first message matches a recent chat gets a "continue there?" hint; continuing moves it', async () => {
  const s = setup();
  s.oc.connect();
  await settle();
  const { a } = await golvik(s);
  const n = await s.bridge.createChat('', 1);
  s.tidy.noteFolder(n.id, s.folder.id);
  await s.bridge.sendText(n.id, { clientId: 'h1', text: 'Is there a train from Oslo to Golvik?' }, 1);
  await s.tidy.queue.idle;
  await settle();
  const hint = s.bridge.chatView(s.store.chatById(n.id)).continueHint;
  assert.ok(hint, 'hint on the chat');
  assert.ok([a].concat(s.store.chats(1).map((c) => c.id)).includes(hint.chatId));
  assert.match(hint.text, /^This looks like “.+” from .+\. Continue there\?$/);
  assert.equal(hint.continueLabel, 'Continue there');
  const r = await s.tidy.continueHint(1, n.id);
  assert.equal(r.chat.id, hint.chatId);
  assert.equal(s.store.lastMessage(hint.chatId).text, 'Is there a train from Oslo to Golvik?');
  assert.ok(s.store.chatById(n.id).archived, 'the new chat is archived, not deleted');
  assert.equal(s.bridge.chatView(s.store.chatById(n.id)).continueHint, null);
});

test('the hint stays away when the model says no, for short or later messages, and once dismissed', async () => {
  const s = setup({ hint: false });
  s.oc.connect();
  await settle();
  await golvik(s);
  const n = await s.bridge.createChat('', 1);
  await s.bridge.sendText(n.id, { clientId: 'h1', text: 'Is there a train from Oslo to Golvik?' }, 1);
  await s.tidy.queue.idle;
  assert.equal(s.bridge.chatView(s.store.chatById(n.id)).continueHint, null);
  const short = await s.bridge.createChat('', 1);
  await s.bridge.sendText(short.id, { clientId: 'h2', text: 'Golvik?' }, 1);
  await s.tidy.queue.idle;
  assert.equal(s.calls.filter((x) => x.purpose === 'hint').length, 1, 'a short message is not even checked');

  const t = setup();
  t.oc.connect();
  await settle();
  await golvik(t);
  const m = await t.bridge.createChat('', 1);
  await t.bridge.sendText(m.id, { clientId: 'h1', text: 'Is there a train from Oslo to Golvik?' }, 1);
  await t.tidy.queue.idle;
  assert.ok(t.bridge.chatView(t.store.chatById(m.id)).continueHint);
  await t.tidy.dismissHint(1, m.id);
  assert.equal(t.bridge.chatView(t.store.chatById(m.id)).continueHint, null);
  await t.bridge.sendText(m.id, { clientId: 'h3', text: 'And a bus to Golvik?' }, 1);
  await t.tidy.queue.idle;
  assert.equal(t.bridge.chatView(t.store.chatById(m.id)).continueHint, null, 'not again');
});

// ---------------------------------------------------------------- HTTP

test('HTTP: the view, combine with confirmations as 409, a chat started in a folder lands there', async () => {
  const SECRET = Buffer.from('12345678901234567890');
  const s = setup();
  const config = loadConfig({ SUSLIK_PACE_MS: '0', SUSLIK_SECRET_KEY: crypto.randomBytes(32).toString('hex') });
  const auth = new Auth({ db: s.store.db, config });
  auth.setPassword('owner password 123');
  auth.setTotpSecret(SECRET);
  const app = buildServer({ config, auth, bridge: s.bridge, store: s.store, folders: s.folders, tidy: s.tidy });
  s.oc.connect();
  await settle();
  const login = await app.inject({ method: 'POST', url: '/api/v1/auth/login', payload: { password: 'owner password 123', totp: totpAt(SECRET, Math.floor(Date.now() / 30_000)), deviceName: 'Pixel' } });
  const h = { authorization: `Bearer ${login.json().token}` };
  const { a, b } = await golvik(s);
  await s.bridge.updateChat(a, { pinned: true }, 1);
  await s.tidy.compute(1);
  const v = (await app.inject({ url: '/api/v1/tidy', headers: h })).json();
  assert.equal(v.groups.length, 1);
  const g = v.groups[0];
  const no = await app.inject({ method: 'POST', url: `/api/v1/tidy/groups/${g.id}/combine`, headers: h, payload: { chatIds: [a, b], folderId: s.folder.id } });
  assert.equal(no.statusCode, 409);
  assert.equal(no.json().confirm[0].token, `pinned:${a}`);
  const yes = await app.inject({ method: 'POST', url: `/api/v1/tidy/groups/${g.id}/combine`, headers: h, payload: { chatIds: [a, b], folderId: s.folder.id, confirm: [`pinned:${a}`] } });
  assert.equal(yes.statusCode, 200, yes.body);
  const undo = await app.inject({ method: 'POST', url: `/api/v1/tidy/combines/${yes.json().combine.id}/undo`, headers: h, payload: { keepNew: true } });
  assert.equal(undo.statusCode, 200, undo.body);
  const created = await app.inject({ method: 'POST', url: '/api/v1/chats', headers: h, payload: { folderId: s.folder.id } });
  assert.ok(s.folders.members(s.folder.id).includes(created.json().id));
  const bad = await app.inject({ method: 'POST', url: '/api/v1/chats', headers: h, payload: { folderId: 9999 } });
  assert.equal(bad.statusCode, 200, 'an unknown folder does not stop the chat');
  const dismissed = await app.inject({ method: 'POST', url: `/api/v1/tidy/groups/${g.id}/dismiss`, headers: h });
  assert.deepEqual(dismissed.json().groups, []);
  await app.close();
});

test('a chat is in one suggestion at a time: a larger group replaces the one it takes in', async () => {
  const s = setup();
  const a = await chat(s, 'Flights to Golvik', [['user', 'Find flights to Golvik 3 March'], ['assistant', 'Skyway at 9:40']]);
  const b = await chat(s, 'Golvik hotel', [['user', 'A hotel in Golvik near the harbour'], ['assistant', 'Three options']]);
  await s.tidy.compute(1);
  assert.deepEqual(new Set((await s.tidy.view(1)).groups[0].chatIds), new Set([a, b]));
  const c = await chat(s, 'Dinner in Golvik', [['user', 'Book dinner in Golvik on the 4th'], ['assistant', 'Booked']]);
  await s.tidy.compute(1);
  const groups = (await s.tidy.view(1)).groups;
  assert.equal(groups.length, 1);
  assert.deepEqual(new Set(groups[0].chatIds), new Set([a, b, c]));
});

test('wording: names the model lower-cased keep the capitals they have in the chats, other words stay as written', () => {
  const source = [
    'Folder: Work',
    '',
    '#1 "Northwind email triage" (2026-03-02, 3 questions)',
    '  first: Go through the inbox and flag what needs me',
    '  bot: Flagged 4 from Ada; the iPhone backup report is noise',
    '#2 "Northwind inbox, 3 Mar" (2026-03-03, 2 questions)',
    '  first: Triage the inbox again, then book Skyway for Golvik',
    '  bot: Done, and the Inbox digest is sent',
    '#3 "Harbour dinner" (2026-03-04, 1 questions)',
    '  first: Book dinner near the water',
  ].join('\n');
  const names = namesIn(source);
  assert.deepEqual([...names.values()].sort(), ['Ada', 'Golvik', 'Mar', 'Northwind', 'Skyway', 'iPhone']);
  const raw = JSON.stringify({ groups: [
    { ids: [1, 2], about: 'northwind email inbox triage', title: 'northwind inbox triage', reason: 'both triage the northwind inbox for ada' },
    { ids: [3, 4], about: 'dinner and skyway to golvik', title: 'Dinner in golvik', reason: 'iphone' },
  ] });
  assert.deepEqual(parseVerify(raw, [1, 2, 3, 4], source).map((g) => [headline(2, g.about), g.title, g.reason]), [
    ['These 2 chats are all about Northwind email inbox triage', 'Northwind inbox triage', 'both triage the Northwind inbox for Ada'],
    ['These 2 chats are all about dinner and Skyway to Golvik', 'Dinner in Golvik', 'iPhone'],
  ]);
  // a word the chats also write in lower case, or only at a sentence's start in one title, is no name
  assert.ok(!names.has('inbox') && !names.has('dinner') && !names.has('triage') && !names.has('go') && !names.has('harbour'));
  // without the chats, the model's wording is kept as it is
  assert.equal(parseVerify(raw, [1, 2])[0].about, 'northwind email inbox triage');
});

test('wording: the model\'s about and reason are kept short, cut at a word, without chat numbers', () => {
  const raw = JSON.stringify({ groups: [{ ids: [1, 2], about: 'slides, notes and transcriptions from the past week of planning calls', title: 'x', reason: 'Both chats (#57) on 5 Mar ask for the same slides and notes from the recordings of the last week of calls' }] });
  const [g] = parseVerify(raw, [1, 2]);
  assert.ok(g.about.length <= 60 && g.about.endsWith('…') && !/\s…$/.test(g.about), g.about);
  assert.ok(g.reason.length <= 100 && !/#57/.test(g.reason), g.reason);
});
