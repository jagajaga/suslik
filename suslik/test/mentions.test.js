// SPDX-License-Identifier: AGPL-3.0-only

// @-mentions (src/mentions.js, docs/MENTIONS.md): the send's tokens are checked against the text and stored, history
// returns them with deep links, the picker ranks with the chat's context, and the bot gets one context block per
// message that resolves each mention (owner-only data, size-capped, the same on every retry, never shown).
import { test } from 'node:test';
import assert from 'node:assert/strict';
import fs from 'node:fs';
import os from 'node:os';
import path from 'node:path';
import { EventEmitter } from 'node:events';
import { openDb, Store } from '../src/db.js';
import { FOLDERS_SCHEMA } from '../src/folders.js';
import { FILES_SCHEMA } from '../src/files.js';
import { Inbox } from '../src/inbox.js';
import { Vault } from '../src/notes.js';
import { Find } from '../src/find.js';
import { Bridge, displayText } from '../src/bridge.js';
import { loadConfig } from './test-config.js';
import { mdToTelegramHtml } from '../src/telegram-format.js';
import {
  Mentions, normalizeMentions, refType, mentionDeepLink, parseTypePrefix, mayMention, mentionsJson, replaceMentions,
  telegramMentions, bareMentionBlock, MENTIONS_OPEN, MENTIONS_CLOSE, MentionError,
} from '../src/mentions.js';
import { FakeOpenClaw } from './fake-openclaw.js';

const DAY = 86_400;
const NOW = Date.UTC(2026, 10, 16) / 1000;
const tick = () => new Promise((r) => setTimeout(r, 0));
const settle = async () => { for (let i = 0; i < 30; i++) await tick(); };

function vaultWith (files) {
  const root = fs.mkdtempSync(path.join(os.tmpdir(), 'suslik-mentions-vault-'));
  for (const [rel, text] of Object.entries(files)) {
    fs.mkdirSync(path.join(root, path.dirname(rel)), { recursive: true });
    fs.writeFileSync(path.join(root, rel), text);
  }
  return root;
}

const DETAIL = {
  rec2: {
    recording: { title: 'Call with Greg', meeting_start: '2026-11-10T10:00:00', duration_s: 1920 },
    summary: { description: 'Project A: Greg wants the draft and the notes.', key_points: ['Budget of $40k'], decisions: ['Send the draft by Friday'],
      action_items: [{ task: 'Send the draft', owner: 'Alex', due: '2026-11-14' }] },
    speakers: [{ speaker: 1, label: 'Greg Hale Webb' }, { speaker: 2, label: 'Alex' }],
    turns: [
      { speaker: 1, start: 5, text: 'Send me the draft.' },
      { speaker: 2, start: 700, text: 'We finish Project A in December.' },
      { speaker: 1, start: 754, text: 'Then I want the moonbeam clause in the draft.' },
      { speaker: 2, start: 1500, text: 'Bye.' },
    ],
  },
  rec7: { summary: { description: 'Weekly planning.' }, speakers: [{ speaker: 1, label: 'Alex' }], turns: [{ speaker: 1, start: 30, text: 'Release on Monday.' }] },
};

async function setup ({ withFind = true } = {}) {
  const db = openDb(':memory:');
  db.exec(FOLDERS_SCHEMA);
  db.exec(FILES_SCHEMA);
  const store = new Store(db);
  const inbox = new Inbox({ db });
  const chat = (title, msgs, { userId = 1, at = NOW - DAY, meetingIds = null } = {}) => {
    const c = store.createChat({ sessionKey: `agent:main:t:${title}:${userId}`, title, userId, at });
    if (meetingIds) store.updateChat(c.id, { meeting_ids: JSON.stringify(meetingIds) });
    for (const [role, text, extra = {}] of msgs) store.addMessage(c.id, { role, text, date: extra.date ?? at, attachments: extra.attachments ?? [] });
    return c.id;
  };
  const ids = {
    fund: chat('Chat A', [['user', 'How is Project A going?'], ['assistant', 'Greg wants the draft']]),
    plan: chat('Q3 planning', [['assistant', 'Here is the plan', { attachments: [{ fileId: 'f_plan', name: 'Q3 plan.txt' }] }]]),
    meet: chat('Call with Greg', [['assistant', 'Discussing the call']], { meetingIds: ['rec2'] }),
    guest: chat('Tester chat', [['user', 'tester stuff']], { userId: 2 }),
  };
  const filesDir = fs.mkdtempSync(path.join(os.tmpdir(), 'suslik-mentions-files-'));
  fs.writeFileSync(path.join(filesDir, 'plan.txt'), 'Q3 plan: hire two engineers, ship the Mac app, finish Project A.');
  db.prepare("INSERT INTO files (id, user_id, origin, name, mime, size, received, rel_path, created_at) VALUES ('f_plan', 1, 'upload', 'Q3 plan.txt', 'text/plain', 72, 1, 'plan.txt', ?)").run(NOW - DAY);
  db.prepare("INSERT INTO files (id, user_id, origin, name, mime, size, received, rel_path, created_at) VALUES ('f_guest', 2, 'upload', 'guest.txt', 'text/plain', 5, 1, 'g.txt', ?)").run(NOW - DAY);
  db.prepare("INSERT INTO folders (id, user_id, title, emoji, description) VALUES (10, 1, 'Folder 1', '📁', 'Project A things')").run();
  db.prepare('INSERT INTO chat_folders (chat_id, folder_id) VALUES (?, 10)').run(ids.fund);
  const inboxItem = inbox.create(1, { title: 'Greg replied', body: 'He wants the notes today' }).item;
  const vault = new Vault({ root: vaultWith({
    'People/Greg Hale Webb.md': '---\nperson_id: p_greg\naliases:\n  - Greg HW\n---\n# Greg Hale Webb\n\nFriend in Denver. Met at the climbing gym.\n',
    'Projects/Project A.md': '# Project A\n\nDeadline **December**, owner [[Greg Hale Webb|Greg]].\n',
  }) });
  await vault.reindex();
  const msGet = async (p) => {
    if (p === '/v1/people/p_greg') return { id: 'p_greg', name: 'Greg Hale Webb', aliases: ['Greg HW'], recordings: [{ id: 'rec2', title: 'Call with Greg', meeting_start: '2026-11-10T10:00:00' }] };
    if (p.startsWith('/v1/people')) return { people: [{ id: 'p_greg', name: 'Greg Hale Webb', aliases: ['Greg HW'], voices: ['voice-1'] }, { id: 'p_anna', name: 'Anna Lee', voices: [] }] };
    if (p.startsWith('/v1/recordings?')) {
      return { recordings: [
        { id: 'rec2', status: 'done', title: 'Call with Greg', meeting_start: '2026-11-10T10:00:00', duration_s: 1920, participants: [{ speaker: 1, person: 'voice-1', named: true, label: 'Greg Hale Webb' }] },
        { id: 'rec7', status: 'done', title: 'Weekly planning', meeting_start: '2026-11-15T09:00:00', participants: [] },
      ] };
    }
    const m = /\/v1\/recordings\/([^/]+)\/detail/.exec(p);
    if (m) return DETAIL[m[1]] || null;
    return null;
  };
  const files = { absPath: (r) => path.join(filesDir, r.rel_path), agentPath: (r) => `/agent/uploads/${r.rel_path}` };
  let find = null;
  if (withFind) {
    find = new Find({ store, files, vault, msGet, bridge: new EventEmitter(), now: () => NOW * 1000, debounceMs: 5 });
    find.syncLocal();
    await find.syncPeople();
    await find.syncMeetings();
    await find.syncNotes();
  }
  const dossiers = {
    cached: (userId, pid) => (userId === 1 && pid === 'p_greg'
      ? { summary: 'Friend in Denver, working on Project A.', facts: [{ text: 'Wants the draft and the notes', sources: ['s1'] }], lastContact: { date: '2026-11-10', kind: 'meeting', about: 'the draft' } }
      : null),
  };
  const mentions = new Mentions({ store, find, files, vault, msGet, dossiers, now: () => NOW * 1000 });
  return { db, store, find, files, mentions, ids, inboxItem, vault, msGet };
}

// ------------------------------------------------------------------ the tokens of a send

test('refs: the universal search grammar, paths without escapes, deep links per type (a meeting at a moment)', () => {
  assert.equal(refType('person:p_greg'), 'person');
  assert.equal(refType('person:note/People/Greg.md'), 'person');
  assert.equal(refType('meeting:rec2'), 'meeting');
  assert.equal(refType('chat:12'), 'chat');
  assert.equal(refType('note:Projects/Project A.md'), 'note');
  assert.equal(refType('note:../etc/passwd'), null);
  assert.equal(refType('note:/abs.md'), null);
  assert.equal(refType('person:note/People/../x.md'), null);
  assert.equal(refType('chat:abc'), null);
  assert.equal(refType('message:1:2'), null, 'messages are not mentionable');
  assert.equal(refType('action:new-chat'), null);
  assert.equal(mentionDeepLink({ ref: 'person:p_greg' }), 'suslik://person/p_greg');
  assert.equal(mentionDeepLink({ ref: 'person:note/People/Greg Hale Webb.md' }), 'suslik://note/People/Greg%20Hale%20Webb.md');
  assert.equal(mentionDeepLink({ ref: 'meeting:rec2', t: 754.6 }), 'suslik://meeting/rec2?t=754');
  assert.equal(mentionDeepLink({ ref: 'meeting:rec2' }), 'suslik://meeting/rec2');
  assert.equal(mentionDeepLink({ ref: 'chat:12' }), 'suslik://chat/12');
  assert.equal(mentionDeepLink({ ref: 'file:f_plan' }), 'suslik://file/f_plan');
  assert.equal(mentionDeepLink({ ref: 'note:Projects/Project A.md' }), 'suslik://note/Projects/Project%20A.md');
  assert.equal(mentionDeepLink({ ref: 'folder:10' }), 'suslik://folder/10');
  assert.equal(mentionDeepLink({ ref: 'inbox:abc' }), 'suslik://inbox/abc');
});

test('a send\'s mentions: exact UTF-16 ranges kept, moved ones re-anchored, unplaceable and overlapping dropped, t only on meetings', () => {
  const text = '👋 Ask @Greg Hale Webb about @Call with Greg and @Q3 plan.txt';
  const at = (s) => text.indexOf(s);
  const out = normalizeMentions(text, [
    { ref: 'file:f_plan', label: 'Q3 plan.txt', offset: at('@Q3'), length: '@Q3 plan.txt'.length },
    { ref: 'person:p_greg', label: 'Greg Hale Webb', offset: at('@Greg'), length: 15, t: 99 },
    { ref: 'meeting:rec2', label: 'Call with Greg', offset: 3, length: 15, t: '754' }, // stale offset: re-anchored
    { ref: 'chat:5', label: 'Nowhere', offset: 0, length: 8 }, // not in the text: dropped
    { ref: 'chat:6', label: 'Greg', offset: at('@Greg'), length: 5 }, // overlaps Greg Hale Webb: dropped
  ]);
  assert.deepEqual(out.map((m) => [m.ref, text.slice(m.offset, m.offset + m.length)]), [
    ['person:p_greg', '@Greg Hale Webb'], ['meeting:rec2', '@Call with Greg'], ['file:f_plan', '@Q3 plan.txt'],
  ]);
  assert.equal(at('@Greg'), 7, 'the emoji is two UTF-16 units: offsets are JS (UTF-16) indices');
  assert.equal(out[0].t, undefined, 't is only for meetings');
  assert.equal(out[1].t, 754);
  assert.deepEqual(normalizeMentions('hi', null), []);
  assert.throws(() => normalizeMentions('hi', 'x'), MentionError);
  assert.throws(() => normalizeMentions('hi', [{ ref: 'bogus', label: 'x', offset: 0, length: 1 }]), /bad mention ref/);
  assert.throws(() => normalizeMentions('hi', Array.from({ length: 51 }, () => ({ ref: 'chat:1', label: 'hi', offset: 0, length: 2 }))), /At most 50/);
  // A label without the "@" (an app that does not draw it) is accepted as is.
  assert.equal(normalizeMentions('see Greg', [{ ref: 'person:p_greg', label: 'Greg', offset: 4, length: 4 }]).length, 1);
});

test('who may mention what: the owner everything of his; a test account only its own chats and files', async () => {
  const { store, ids, inboxItem } = await setup({ withFind: false });
  assert.ok(mayMention(store, 1, 'person:p_greg'));
  assert.ok(mayMention(store, 1, `chat:${ids.fund}`));
  assert.ok(mayMention(store, 1, 'file:f_plan'));
  assert.ok(mayMention(store, 1, 'folder:10'));
  assert.ok(mayMention(store, 1, `inbox:${inboxItem.id}`));
  assert.ok(!mayMention(store, 1, `chat:${ids.guest}`), "another account's chat");
  assert.ok(!mayMention(store, 1, 'file:f_guest'));
  assert.ok(!mayMention(store, 2, 'person:p_greg'), 'people are the owner\'s');
  assert.ok(!mayMention(store, 2, 'meeting:rec2'));
  assert.ok(!mayMention(store, 2, `chat:${ids.fund}`));
  assert.ok(mayMention(store, 2, `chat:${ids.guest}`));
  assert.ok(mayMention(store, 2, 'file:f_guest'));
  assert.ok(!mayMention(store, 1, 'folder:99'));
});

test('type prefixes: the type id or an unambiguous prefix of its label in a UI language, no synonyms', () => {
  assert.deepEqual(parseTypePrefix('meeting:weekly'), { type: 'meeting', text: 'weekly' });
  assert.deepEqual(parseTypePrefix('m: greg'), { type: 'meeting', text: 'greg' }, 'Meetings: the only mentionable type starting with m');
  assert.deepEqual(parseTypePrefix('встр:грег'), { type: 'meeting', text: 'грег' });
  assert.deepEqual(parseTypePrefix('Люди:'), { type: 'person', text: '' });
  assert.deepEqual(parseTypePrefix('файл:plan'), { type: 'file', text: 'plan' });
  assert.deepEqual(parseTypePrefix('p:greg'), { type: 'person', text: 'greg' });
  assert.deepEqual(parseTypePrefix('f:plan'), { type: null, text: 'f:plan' }, 'Files and Folders');
  assert.deepEqual(parseTypePrefix('в:x'), { type: null, text: 'в:x' }, 'Встречи and Входящие');
  for (const w of ['who', 'call', 'кто', 'созвон', 'встреча', 'doc']) assert.equal(parseTypePrefix(`${w}:x`).type, null, w);
  assert.deepEqual(parseTypePrefix('greg'), { type: null, text: 'greg' });
  assert.deepEqual(parseTypePrefix('http://x'), { type: null, text: 'http://x' }, 'an unknown word before ":" is text');
});

test('rendering: ranges become links (mismatched ones stay text); the Telegram copy is bold and not a @username', () => {
  const text = 'Ask @Max_NYC [x] and @Call';
  const ms = mentionsJson(JSON.stringify([
    { ref: 'person:p_greg', label: 'Max_NYC [x]', offset: 4, length: 12 },
    { ref: 'meeting:rec2', label: 'Weekly', offset: 21, length: 5 }, // the text says @Call: not drawn
  ]));
  assert.equal(ms[0].deepLink, 'suslik://person/p_greg');
  assert.equal(ms[0].type, 'person');
  const md = replaceMentions(text, ms, (m, span) => `[${span}](${m.deepLink})`);
  assert.equal(md, 'Ask [@Max_NYC [x]](suslik://person/p_greg) and @Call');
  const tg = telegramMentions(text, ms);
  assert.equal(tg, 'Ask **@⁠Max\\_NYC \\[x\\]** and @Call');
  assert.equal(mdToTelegramHtml(tg), 'Ask <b>@⁠Max_NYC [x]</b> and @Call');
});

// ------------------------------------------------------------------ the picker

test('picker: fuzzy (typo, other script) over mentionable types only; type prefix and chip; meeting found by its transcript points at the moment', async () => {
  const { mentions, ids } = await setup();
  const r = await mentions.suggest(1, { q: 'greg' });
  assert.equal(r.items[0].ref, 'person:p_greg', 'the person first for a name');
  assert.equal(r.items[0].label, 'Greg Hale Webb');
  assert.equal(r.items[0].deepLink, 'suslik://person/p_greg');
  assert.ok(r.items.every((i) => i.type !== 'message' && i.type !== 'action'), 'no messages or actions');
  assert.ok(r.items.some((i) => i.ref === 'meeting:rec2'));
  assert.deepEqual(r.types, ['person', 'meeting', 'chat', 'file', 'note', 'folder', 'inbox']);
  assert.equal((await mentions.suggest(1, { q: 'грег' })).items[0]?.ref, 'person:p_greg', 'Cyrillic spelling');
  assert.equal((await mentions.suggest(1, { q: 'gerg hale' })).items[0]?.ref, 'person:p_greg', 'a typo');
  const meetings = await mentions.suggest(1, { q: 'meeting:greg' });
  assert.deepEqual(meetings.query, { text: 'greg', type: 'meeting' });
  assert.ok(meetings.items.length && meetings.items.every((i) => i.type === 'meeting'));
  const chip = await mentions.suggest(1, { q: 'q3', type: 'file' });
  assert.deepEqual(chip.items.map((i) => i.ref), ['file:f_plan']);
  const moment = await mentions.suggest(1, { q: 'moonbeam' });
  const m = moment.items.find((i) => i.ref === 'meeting:rec2');
  assert.ok(m, 'found through the transcript');
  assert.equal(m.t, 754, 'inserted at the moment');
  assert.equal(m.moment.t, 754);
  const byTitle = (await mentions.suggest(1, { q: 'call with greg' })).items.find((i) => i.ref === 'meeting:rec2');
  assert.equal(byTitle.t, undefined, 'a title match is the whole meeting');
  // A test account: its own chats and files, nothing of the owner's.
  const guest = await mentions.suggest(2, { q: 'tester' });
  assert.deepEqual(guest.types, ['chat', 'file']);
  assert.deepEqual(guest.items.map((i) => i.ref), [`chat:${ids.guest}`]);
  assert.deepEqual((await mentions.suggest(2, { q: 'greg' })).items, []);
  assert.deepEqual((await mentions.suggest(2, { q: 'person:greg' })).items, []);
});

test('picker ranking: mentioned in this chat and this chat\'s meeting people first; "@" alone suggests from the chat, then frecent, then newest', async () => {
  const { mentions, ids, store } = await setup();
  // Just "@" in the chat bound to the Greg call: the call and Greg first.
  const inMeet = await mentions.suggest(1, { q: '', chatId: ids.meet });
  assert.deepEqual(inMeet.items.slice(0, 2).map((i) => i.ref), ['meeting:rec2', 'person:p_greg']);
  assert.equal(inMeet.items[0].context, 'chat');
  assert.ok(inMeet.items.length <= 8);
  // Something mentioned in a chat comes first there.
  const c = store.addMessage(ids.fund, { role: 'user', text: '@Q3 plan.txt' });
  store.updateMessage(ids.fund, c.id, { mentions: JSON.stringify([{ ref: 'file:f_plan', label: 'Q3 plan.txt', offset: 0, length: 12 }]) });
  assert.equal((await mentions.suggest(1, { q: '', chatId: ids.fund })).items[0].ref, 'file:f_plan');
  // …and above a better plain match when typing ("q3": the chat "Q3 planning" wins elsewhere).
  assert.equal((await mentions.suggest(1, { q: 'q3' })).items[0].ref, `chat:${ids.plan}`);
  assert.equal((await mentions.suggest(1, { q: 'q3', chatId: ids.fund })).items[0].ref, 'file:f_plan');
  assert.equal((await mentions.suggest(1, { q: 'q3', chatId: ids.fund })).items[0].context, 'chat');
  // Frecency: mentioning Anna twice lifts her for "a" queries over a non-mentioned match… and for "@" elsewhere.
  mentions.recordUse(1, ids.plan, [{ ref: 'person:p_anna', label: 'Anna Lee' }]);
  mentions.recordUse(1, ids.plan, [{ ref: 'person:p_anna', label: 'Anna Lee' }]);
  const empty = await mentions.suggest(1, { q: '' });
  assert.equal(empty.items[0].ref, 'person:p_anna');
  assert.equal(empty.items[0].context, 'recent');
  assert.ok(empty.items.some((i) => i.type === 'meeting'), 'the newest meetings fill the rest');
  // Another chat's context does not leak into the guest's suggestions.
  assert.deepEqual((await mentions.suggest(2, { q: '', chatId: ids.meet })).items.filter((i) => i.type !== 'chat' && i.type !== 'file'), []);
});

// ------------------------------------------------------------------ what the bot gets

test('context block: person dossier + note, meeting summary with the moment, file path + text, note, chat, folder, inbox', async () => {
  const { mentions, ids, inboxItem } = await setup();
  const block = await mentions.contextBlock(1, [
    { ref: 'person:p_greg', label: 'Greg Hale Webb' },
    { ref: 'meeting:rec2', label: 'Call with Greg', t: 754 },
    { ref: 'file:f_plan', label: 'Q3 plan.txt' },
    { ref: 'note:Projects/Project A.md', label: 'Project A' },
    { ref: `chat:${ids.fund}`, label: 'Chat A' },
    { ref: 'folder:10', label: 'Folder 1' },
    { ref: `inbox:${inboxItem.id}`, label: 'Greg replied' },
    { ref: 'person:p_greg', label: 'Greg' }, // the same thing twice: once
  ]);
  assert.ok(block.startsWith(MENTIONS_OPEN + '\n1. @Greg Hale Webb — person p_greg · suslik://person/p_greg'), block);
  assert.ok(block.endsWith(MENTIONS_CLOSE));
  assert.match(block, /Also: Greg HW/);
  assert.match(block, /Dossier: Friend in Denver/);
  assert.match(block, /- Wants the draft and the notes/);
  assert.match(block, /Last contact: 2026-11-10 \(meeting\), the draft/);
  assert.match(block, /Meetings: 2026-11-10 "Call with Greg" \(rec2\)/);
  assert.match(block, /Note People\/Greg Hale Webb\.md: Greg Hale Webb Friend in Denver/);
  assert.match(block, /2\. @Call with Greg — meeting rec2 "Call with Greg" · Nov 10, 10:00 · 32 min · with Greg Hale Webb · suslik:\/\/meeting\/rec2\?t=754/);
  assert.match(block, /Around 12:34 \(the moment he pointed at\):\n {3}\[11:40\] Alex: We finish Project A in December\.\n {3}\[12:34\] Greg Hale Webb: Then I want the moonbeam clause/);
  assert.ok(!/Send me the draft\.|Bye\./.test(block), 'only the turns around the moment');
  assert.match(block, /Summary: Project A: Greg wants the draft/);
  assert.match(block, /Key points: Budget of \$40k/);
  assert.match(block, /Decisions: Send the draft by Friday/);
  assert.match(block, /Action items: Send the draft \(Alex, 2026-11-14\)/);
  assert.match(block, /3\. @Q3 plan\.txt — file f_plan · Q3 plan\.txt · text\/plain · 72 B · in the chat "Q3 planning" \(message 1\) · suslik:\/\/file\/f_plan/);
  assert.match(block, /Readable at: \/agent\/uploads\/plan\.txt/);
  assert.match(block, /Text \(start\): Q3 plan: hire two engineers/);
  assert.match(block, /4\. @Project A — note "Project A" · vault path Projects\/Project A\.md · suslik:\/\/note\/Projects\/Project%20A\.md\n {3}Text: Project A Deadline December, owner Greg\./);
  assert.match(block, new RegExp(`5\\. @Chat A — chat ${ids.fund} "Chat A" · suslik://chat/${ids.fund}\\n {3}Latest turns:\\n {3}Owner \\(.*\\): How is Project A going\\?\\n {3}Bot \\(.*\\): Greg wants the draft`));
  assert.match(block, new RegExp(`6\\. @Folder 1 — folder 10 "Folder 1" · suslik://folder/10\\n {3}About: Project A things\\n {3}Chats: "Chat A" \\(chat ${ids.fund}\\)`));
  assert.match(block, new RegExp(`7\\. @Greg replied — inbox item ${inboxItem.id} \\(info\\) · .* UTC · suslik://inbox/${inboxItem.id}\\n {3}Title: Greg replied\\n {3}Text: He wants the notes today`));
  assert.ok(!/\n8\. /.test(block), 'one entry per thing');
});

test('context block: size cap shared fairly, unreachable sources keep their line, a test account gets nothing of the owner\'s', async () => {
  const { mentions, store, find, files, vault } = await setup();
  const small = new Mentions({ store, find, files, vault, msGet: async () => { throw new Error('meetings down'); }, contextChars: 2_000, now: () => NOW * 1000 });
  const many = Array.from({ length: 6 }, () => ({ ref: 'note:Projects/Project A.md', label: 'Project A' }));
  const block = await small.contextBlock(1, [{ ref: 'meeting:rec2', label: 'Call with Greg' }, { ref: 'meeting:nope', label: 'Gone' }, ...many]);
  assert.ok(block.length <= 2_000 + MENTIONS_OPEN.length + MENTIONS_CLOSE.length + 80, `capped (${block.length})`);
  assert.match(block, /1\. @Call with Greg — meeting rec2 "Call with Greg"/, 'the index still knows the meeting');
  assert.match(block, /2\. @Gone — meeting nope · suslik:\/\/meeting\/nope/, 'unknown: ids and link only');
  assert.equal(await mentions.contextBlock(2, [{ ref: 'person:p_greg', label: 'Greg' }, { ref: 'note:Projects/Project A.md', label: 'Project' }]), '');
  assert.equal(bareMentionBlock([{ ref: 'file:f_plan', label: 'Q3 plan.txt' }]), `${MENTIONS_OPEN}\n1. @Q3 plan.txt — file f_plan · suslik://file/f_plan\n${MENTIONS_CLOSE}`);
});

// ------------------------------------------------------------------ end to end through the bridge

function bridgeSetup (env = {}) {
  const db = openDb(':memory:');
  db.exec(FILES_SCHEMA);
  db.exec(FOLDERS_SCHEMA);
  const store = new Store(db);
  const oc = new FakeOpenClaw();
  const bridge = new Bridge({ store, oc, config: loadConfig({ SUSLIK_PACE_MS: '0', ...env }) });
  return { db, store, oc, bridge };
}
const sends = (oc) => oc.calls.filter((c) => c.method === 'chat.send');

test('send → stored with the message, in history with deep links; the bot gets the text then the block, once looked up, the same on retry; never shown', async () => {
  const { store, oc, bridge } = bridgeSetup();
  oc.connect();
  await settle();
  const chat = await bridge.createChat('Prep');
  const other = await bridge.createChat('Elsewhere', 2);
  let lookups = 0;
  bridge.mentions = {
    recordUse: (userId, chatId, ms) => { bridge.used = { userId, chatId, refs: ms.map((m) => m.ref) }; },
    contextBlock: async (userId, ms) => { lookups++; return `${MENTIONS_OPEN}\n1. @${ms[0].label} — person p_greg · suslik://person/p_greg\n   Dossier: friend\n${MENTIONS_CLOSE}`; },
  };
  const text = 'Prep me for @Greg Hale Webb and @Elsewhere';
  const sent = await bridge.sendText(chat.id, { clientId: 'm1', text, mentions: [
    { ref: 'person:p_greg', label: 'Greg Hale Webb', offset: 12, length: 15 },
    { ref: `chat:${other.id}`, label: 'Elsewhere', offset: 32, length: 10 }, // another account's chat: dropped, stays text
  ] });
  assert.deepEqual(sent.mentions, [{ type: 'person', ref: 'person:p_greg', label: 'Greg Hale Webb', offset: 12, length: 15, deepLink: 'suslik://person/p_greg' }]);
  assert.deepEqual(bridge.used, { userId: 1, chatId: chat.id, refs: ['person:p_greg'] });
  assert.equal(sent.text, text);
  const prompt = sends(oc).at(-1).params.message;
  assert.equal(prompt, `${text}\n\n${MENTIONS_OPEN}\n1. @Greg Hale Webb — person p_greg · suslik://person/p_greg\n   Dossier: friend\n${MENTIONS_CLOSE}`);
  assert.equal(displayText(prompt), text, 'read back from the transcript, the block is not shown');
  assert.equal(displayText(`> [replying to your message of 12:06 UTC]: hi\n\n${prompt}`), text);
  const history = (await bridge.history(chat.id, 0, 50)).messages;
  assert.deepEqual(history.at(-1).mentions, sent.mentions);
  assert.equal(history.at(-1).text, text);
  // Resend of a failed one: the stored block, not a second lookup.
  oc.failSend = 'refused';
  oc.failSendCode = 'INVALID_REQUEST';
  const again = await bridge.sendText(chat.id, { clientId: 'm2', text: '@Greg Hale Webb?', mentions: [{ ref: 'person:p_greg', label: 'Greg Hale Webb', offset: 0, length: 15 }] });
  assert.equal(again.delivery, 'failed');
  oc.failSend = null;
  await bridge.sendText(chat.id, { clientId: 'm2', text: '@Greg Hale Webb?' });
  assert.equal(lookups, 2, 'm1 once, m2 once (its Resend reused it)');
  assert.equal(sends(oc).filter((c) => c.params.idempotencyKey === 'm2').length, 2);
  assert.ok(sends(oc).filter((c) => c.params.idempotencyKey === 'm2').every((c) => c.params.message.endsWith(MENTIONS_CLOSE)));
  // No lookup service, or it fails: the ids and links still go.
  bridge.mentions = { recordUse () {}, contextBlock: async () => { throw new Error('down'); } };
  await bridge.sendText(chat.id, { clientId: 'm3', text: 'see @Prep', mentions: [{ ref: `chat:${chat.id}`, label: 'Prep', offset: 4, length: 5 }] });
  assert.ok(sends(oc).at(-1).params.message.endsWith(`1. @Prep — chat ${chat.id} · suslik://chat/${chat.id}\n${MENTIONS_CLOSE}`));
  // A message without mentions has none in its JSON and no block.
  const plain = await bridge.sendText(chat.id, { clientId: 'm4', text: 'mail me at a@b.c' });
  assert.equal(plain.mentions, undefined);
  assert.equal(sends(oc).at(-1).params.message, 'mail me at a@b.c');
  assert.equal(store.message(chat.id, plain.id).mentions, '');
  await assert.rejects(bridge.sendText(chat.id, { clientId: 'm5', text: 'x', mentions: 'nope' }), (e) => e.status === 400);
});

test('over HTTP: the picker (signed in, scoped per account) and a send with mentions, back in history', async () => {
  const crypto = await import('node:crypto');
  const { Auth, totpAt, base32Decode } = await import('../src/auth.js');
  const { buildServer } = await import('../src/server.js');
  const config = loadConfig({ SUSLIK_PACE_MS: '0', SUSLIK_SECRET_KEY: crypto.randomBytes(32).toString('hex'), SUSLIK_APP_DIR: fs.mkdtempSync(path.join(os.tmpdir(), 'suslik-app-')) });
  const db = openDb(':memory:');
  const store = new Store(db);
  const auth = new Auth({ db, config });
  const SECRET = Buffer.from('12345678901234567890');
  auth.setPassword('owner password 123');
  auth.setTotpSecret(SECRET);
  const oc = new FakeOpenClaw();
  const bridge = new Bridge({ store, oc, config });
  oc.connect();
  await settle();
  const own = await bridge.createChat('Zanzibar trip');
  await bridge.sendText(own.id, { clientId: 'z0', text: 'zanzibar flights' });
  const t = auth.createTestUser('ci');
  const theirs = await bridge.createChat('Zanzibar tester', t.id);
  await bridge.sendText(theirs.id, { clientId: 't0', text: 'zanzibar test' }, t.id);
  const find = new Find({ store, bridge: new EventEmitter() });
  find.syncLocal();
  const mentions = new Mentions({ store, find });
  bridge.mentions = mentions;
  const app = buildServer({ config, auth, bridge, store, find, mentions });
  const login = async (password, secret) => {
    const r = await app.inject({ method: 'POST', url: '/api/v1/auth/login', payload: { password, totp: totpAt(secret, Math.floor(Date.now() / 30_000)), deviceName: 'x' } });
    assert.equal(r.statusCode, 200, r.body);
    return { authorization: `Bearer ${r.json().token}` };
  };
  assert.equal((await app.inject({ url: '/api/v1/mentions?q=zan' })).statusCode, 401);
  const owner = await login('owner password 123', SECRET);
  const r = (await app.inject({ url: `/api/v1/mentions?q=zan&chatId=${own.id}`, headers: owner })).json();
  assert.deepEqual(r.items.map((i) => i.ref), [`chat:${own.id}`]);
  assert.equal(r.items[0].label, 'Zanzibar trip');
  assert.deepEqual(r.query, { text: 'zan', type: null });
  const tester = await login(t.password, base32Decode(t.totpSecret));
  const tr = (await app.inject({ url: '/api/v1/mentions?q=chat:zan', headers: tester })).json();
  assert.deepEqual(tr.items.map((i) => i.ref), [`chat:${theirs.id}`]);
  assert.deepEqual(tr.types, ['chat', 'file']);

  const text = 'Recap @Zanzibar trip please';
  const sent = await app.inject({ method: 'POST', url: `/api/v1/chats/${own.id}/messages`, headers: owner,
    payload: { clientId: 'h1', text, mentions: [{ ref: `chat:${own.id}`, label: 'Zanzibar trip', offset: 6, length: 14 }] } });
  assert.equal(sent.statusCode, 200, sent.body);
  assert.deepEqual(sent.json().mentions, [{ type: 'chat', ref: `chat:${own.id}`, label: 'Zanzibar trip', offset: 6, length: 14, deepLink: `suslik://chat/${own.id}` }]);
  const prompt = oc.calls.filter((c) => c.method === 'chat.send').at(-1).params.message;
  assert.ok(prompt.startsWith(`${text}\n\n${MENTIONS_OPEN}\n1. @Zanzibar trip — chat ${own.id} "Zanzibar trip" · suslik://chat/${own.id}\n   Latest turns:\n   Owner (`), prompt);
  const hist = (await app.inject({ url: `/api/v1/chats/${own.id}/messages`, headers: owner })).json().messages;
  assert.deepEqual(hist.find((m) => m.clientId === 'h1').mentions, sent.json().mentions);
  const bad = await app.inject({ method: 'POST', url: `/api/v1/chats/${own.id}/messages`, headers: owner, payload: { clientId: 'h2', text: 'x', mentions: [{ ref: '../x' }] } });
  assert.equal(bad.statusCode, 400);
  assert.match(bad.json().error, /bad mention ref/);
  // The tester cannot mention the owner's chat: it stays text.
  const tsent = await app.inject({ method: 'POST', url: `/api/v1/chats/${theirs.id}/messages`, headers: tester,
    payload: { clientId: 't1', text: '@Zanzibar trip', mentions: [{ ref: `chat:${own.id}`, label: 'Zanzibar trip', offset: 0, length: 14 }] } });
  assert.equal(tsent.json().mentions, undefined);
  assert.ok(!/Suslik mentions/.test(oc.calls.filter((c) => c.method === 'chat.send').at(-1).params.message));
  await app.close();
});
