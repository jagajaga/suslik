// SPDX-License-Identifier: AGPL-3.0-only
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
import { Find, deepLink } from '../src/find.js';
import { keyboardSwap } from '../src/keyboard.js';
import { KEYMAP, KEYSYMS } from './fixtures/xkb-us-ru.js';
import { fold, indexText, stemAmong, latinOf, nameVariants, typeNamed, FIND_TYPES, damerau, typoBudget, parseQuery, dateRange } from '../src/find-text.js';
import { until } from './wait.js';

// ------------------------------------------------------------------ text

test('normalisation: lowercase, ё→е, accents, й kept; stems from the index\'s own words', () => {
  assert.equal(fold('ЁЖИК Café naïve Гришей'), 'ежик cafe naive гришей');
  assert.equal(stemAmong('встреча', ['встречи', 'встречу', 'встретил']), 'встреч', '«встретил» goes on for three letters: not a form');
  assert.equal(stemAmong('будущих', ['будущие', 'будущее', 'будут']), 'будущ', 'within a letter of the closest sibling');
  assert.equal(stemAmong('assuming', ['assume', 'assumed']), 'assum');
  assert.equal(stemAmong('партнеров', ['партнеры', 'партнерами']), 'партнер');
  assert.equal(stemAmong('meetings', ['meeting', 'meetup']), 'meeting');
  assert.equal(stemAmong('встреча', []), 'встреча', 'no sibling, no stem');
  assert.equal(stemAmong('встреча', ['встречаться']), 'встреча', 'a much longer word is not a form of it');
  assert.equal(stemAmong('марк', ['марка']), 'марк', 'short words stay');
  assert.equal(indexText('Встречи с партнерами'), 'встречи с партнерами');
  assert.equal(indexText('ёлка 2026'), 'елка 2026');
});

test('transliteration to Latin (Unicode, any-ascii): other scripts only', () => {
  assert.equal(latinOf('гриша'), 'grisha');
  assert.equal(latinOf('Дмитрий'), 'dmitriy');
  assert.equal(latinOf('Ελένη'), 'eleni');
  assert.equal(latinOf('grisha'), '', 'Latin already');
  assert.equal(latinOf('42'), '');
  assert.deepEqual(nameVariants('Гриша Petrov'), ['grisha']);
});

test('a type is its id or an unambiguous prefix of its label', () => {
  assert.equal(typeNamed('meeting', FIND_TYPES), 'meeting');
  assert.equal(typeNamed('Meet', FIND_TYPES), 'meeting');
  assert.equal(typeNamed('people', FIND_TYPES), 'person');
  assert.equal(typeNamed('m', FIND_TYPES), null, 'Meetings and Messages');
  assert.equal(typeNamed('f', FIND_TYPES), null, 'Files and Folders');
  assert.equal(typeNamed('m', ['meeting', 'file']), 'meeting', 'unambiguous among the types asked');
  for (const synonym of ['call', 'calls', 'doc', 'contact', 'who', 'созвон', 'встреча', 'settings']) assert.equal(typeNamed(synonym, FIND_TYPES), null, synonym);
});

test('typo distance and budget', () => {
  assert.equal(damerau('fundation', 'foundation'), 1);
  assert.equal(damerau('teh', 'the'), 1, 'a swap is one typo');
  assert.equal(damerau('abcdef', 'uvwxyz', 2), 3, 'gives up above the budget');
  assert.equal(typoBudget('meet'), 0);
  assert.equal(typoBudget('meeting'), 1);
  assert.equal(typoBudget('foundation'), 2);
});

test('query syntax: filters, phrases, exclusions, chips', () => {
  const p = parseQuery('from:greg in:"Harbor Foundation" type:meeting,fi has:file "project plan" -spam 2026-10 after:2026-01-15 plain');
  assert.deepEqual(p.people, ['greg']);
  assert.deepEqual(p.folders, ['Harbor Foundation']);
  assert.deepEqual(p.types, ['meeting', 'file']);
  assert.equal(p.hasFile, true);
  assert.deepEqual(p.phrases, ['project plan']);
  assert.deepEqual(p.exclude, ['spam']);
  assert.deepEqual(p.terms, ['project', 'plan', 'plain']);
  assert.equal(p.after, Date.UTC(2026, 9, 1) / 1000, 'the later of the two lower bounds');
  assert.equal(p.before, Date.UTC(2026, 10, 1) / 1000);
  assert.deepEqual(p.chips.map((c) => c.kind), ['person', 'folder', 'type', 'has', 'date', 'after']);
  assert.deepEqual(parseQuery('type:bogus x').terms, ['type', 'bogus', 'x'], 'unknown values stay words');
  assert.deepEqual(parseQuery('type:call x').terms, ['type', 'call', 'x'], 'no synonyms');
  assert.deepEqual(parseQuery('is:meetings').types, ['meeting']);
  assert.equal(parseQuery('has:files').hasFile, true);
  assert.equal(parseQuery('has:attachments').hasFile, false);
  assert.deepEqual(parseQuery('url:http').terms, ['url', 'http']);
  assert.deepEqual(dateRange('2026'), [Date.UTC(2026, 0, 1) / 1000, Date.UTC(2027, 0, 1) / 1000]);
  assert.equal(dateRange('2026-13'), null);
  assert.equal(parseQuery('abc ').trailingSpace, true);
});

test('deep links', () => {
  assert.equal(deepLink({ type: 'message', chat_id: 105, extra: { messageId: 7 } }), 'suslik://chat/105?message=7');
  assert.equal(deepLink({ type: 'line', extra: { meetingId: '2026-x', t: 754.9 } }), 'suslik://meeting/2026-x?t=754');
  assert.equal(deepLink({ type: 'note', extra: { path: 'People/Greg HW.md' } }), 'suslik://note/People/Greg%20HW.md');
  assert.equal(deepLink({ type: 'person', extra: { personId: 'p_1' } }), 'suslik://person/p_1');
  assert.equal(deepLink({ type: 'person', extra: { path: 'People/Гриша.md' } }), 'suslik://note/People/%D0%93%D1%80%D0%B8%D1%88%D0%B0.md');
  assert.equal(deepLink({ type: 'folder', extra: { folderId: 3 } }), 'suslik://folder/3');
  assert.equal(deepLink({ type: 'inbox', extra: { inboxId: 'nX' } }), 'suslik://inbox/nX');
  assert.equal(deepLink({ type: 'file', extra: { fileId: 'f1' } }), 'suslik://file/f1');
  assert.equal(deepLink({ type: 'action', extra: { link: 'suslik://settings/read-aloud' } }), 'suslik://settings/read-aloud');
});

// ------------------------------------------------------------------ index and ranking

const DAY = 86_400;
const NOW = Date.UTC(2026, 10, 16) / 1000;

function vaultWith (files) {
  const root = fs.mkdtempSync(path.join(os.tmpdir(), 'suslik-find-vault-'));
  for (const [rel, text] of Object.entries(files)) {
    fs.mkdirSync(path.join(root, path.dirname(rel)), { recursive: true });
    fs.writeFileSync(path.join(root, rel), text);
  }
  return root;
}

const fixtureSwap = () => keyboardSwap(['us', 'ru'], { compile: () => KEYMAP, keysymsText: () => KEYSYMS });

async function setup () {
  const db = openDb(':memory:');
  db.exec(FOLDERS_SCHEMA);
  db.exec(FILES_SCHEMA);
  const store = new Store(db);
  const inbox = new Inbox({ db });
  const chat = (title, msgs, { userId = 1, at = NOW - DAY, autoTitle = '' } = {}) => {
    const c = store.createChat({ sessionKey: `agent:main:t:${title}:${userId}`, title, userId, at });
    if (autoTitle) store.updateChat(c.id, { auto_title: autoTitle, emoji: '📁' });
    for (const [role, text, extra = {}] of msgs) store.addMessage(c.id, { role, text, date: extra.date ?? at, attachments: extra.attachments ?? [] });
    return c.id;
  };
  const ids = {
    fund: chat('Давай весь текст', [['user', 'Как идёт планирование?'], ['assistant', 'Встречи с партнерами назначены на неделю']], { autoTitle: 'Scheduling review round' }),
    hf: chat('Harbor Foundation почта', [['user', 'Прочитай письма Harbor Foundation'], ['assistant', 'Готово: 6 черновиков'], ['user', 'привет, как дела?']]),
    old: chat('Old notes', [['assistant', 'scheduling draft from long ago', { date: NOW - 400 * DAY }]], { at: NOW - 400 * DAY }),
    recent: chat('Recent thing', [['assistant', 'scheduling draft updated yesterday']]),
    files: chat('Report files', [['assistant', 'Here is the report', { attachments: [{ fileId: 'f_report', name: 'Lumen_Report.pdf' }] }]]),
    secret: chat('Тестовый чат', [['user', 'scheduling secret of a tester']], { userId: 2 }),
  };
  db.prepare("INSERT INTO files (id, user_id, origin, name, mime, size, received, rel_path, created_at) VALUES ('f_report', 1, 'openclaw', 'Lumen_Report.pdf', 'application/pdf', 10, 1, 'x.pdf', ?)").run(NOW - DAY);
  db.prepare("INSERT INTO files (id, user_id, origin, name, mime, size, received, rel_path, created_at) VALUES ('f_test', 2, 'upload', 'tester_scheduling.txt', 'text/plain', 10, 1, 'y.txt', ?)").run(NOW - DAY);
  db.prepare("INSERT INTO folders (id, user_id, title, emoji, description) VALUES (10, 1, 'Harbor Foundation', '🎓', 'The foundation and its people')").run();
  db.prepare("INSERT INTO chat_folders (chat_id, folder_id) VALUES (?, 10)").run(ids.hf);
  inbox.create(1, { title: 'Разбор дня', body: 'Встреча с Тимуром перенесена' });

  const vault = new Vault({ root: vaultWith({
    'People/Гриша Петров.md': '---\naliases:\n  - Grigory Petrov\n---\n# Гриша Петров\n\nДруг, сосед.\n',
    'Projects/Alpha plan.md': '# Alpha plan\n\nNew website; scheduling later.\n',
    'Real Meetings/2026-11-14/x.md': '---\nmeeting_id: rec1\n---\n# Alpha meeting\n\nduplicate of the meeting\n',
    'Real Meetings/2026-11-01/y.md': '---\nmeeting_id: rec5\ninvited: ["Marta Sails"]\n---\n# Суббота у воды\n\n## Итоги встречи\n\nРазговор про парусную регату и новый катамаран.\n\n## Transcript\n\nAlex: про погоду\n',
  }) });
  await vault.reindex();
  const msGet = async (p) => {
    if (p.startsWith('/v1/people')) return { people: [{ id: 'p_greg', name: 'Greg Hale Webb', aliases: ['Greg HW'], voices: ['voice-1'], recordings: 2 }] };
    if (p.startsWith('/v1/recordings?')) {
      return { recordings: [
        { id: 'rec1', status: 'done', title: 'Знакомство и обзор проекта Alpha', meeting_start: '2026-11-14T03:26:48', participants: [{ speaker: 1, person: 'owner', named: true, label: 'Alex' }] },
        { id: 'rec2', status: 'done', title: 'Call with Greg', meeting_start: '2026-11-10T10:00:00', participants: [{ speaker: 1, person: 'voice-1', named: true, label: 'Greg Hale Webb' }] },
        { id: 'rec3', status: 'done', title: 'Обед в Сокольниках', meeting_start: '2023-10-01T12:00:00', participants: [] },
        { id: 'rec4', status: 'done', title: 'Утренний созвон', meeting_start: '2026-11-15T09:00:00', participants: [] },
        { id: 'rec5', status: 'done', title: 'Суббота у воды', meeting_start: '2026-11-01T15:00:00', participants: [] },
        { id: 'rec6', status: 'done', title: 'Короткая запись', meeting_start: '2026-11-02T15:00:00', participants: [{ speaker: 1, person: 'voice-9', named: true, label: 'Olga Nord' }] },
      ] };
    }
    if (p.includes('/rec1/')) {
      return { summary: { description: 'Алекс обсуждает Alpha и ищет дизайнеров.' }, speakers: [{ speaker: 1, label: 'Alex' }],
        turns: [{ speaker: 1, start: 12.5, text: 'Мы делаем новый сайт.' }, { speaker: 1, start: 754.2, text: 'Нам нужны дизайнеры-верстальщики для проекта.' }] };
    }
    if (p.includes('/rec3/')) {
      return { summary: { description: 'Обсудили квантовый компилятор Zephyr и гранты.', key_points: ['Гранты подаём до декабря'], action_items: [{ task: 'Прислать отчёты', owner: 'Alex' }] },
        speakers: [], turns: [{ speaker: 1, start: 3, text: 'Передай соль, пожалуйста.' }] };
    }
    if (p.includes('/rec4/')) {
      return { summary: { description: 'Планирование недели: релиз и найм.' }, speakers: [{ speaker: 1, label: 'Alex' }],
        turns: [{ speaker: 1, start: 2, text: 'Доброе утро.' }, { speaker: 1, start: 61, text: 'Zephyr снова упал, Zephyr надо чинить, Zephyr везде.' }] };
    }
    if (p.includes('/rec5/')) return { summary: {}, speakers: [], turns: [{ speaker: 1, start: 1, text: 'Про погоду.' }] };
    if (p.includes('/rec6/')) return { summary: null, speakers: [], turns: [] };
    if (p.includes('/rec2/')) return { summary: { description: 'Scheduling: Greg wants the draft and the notes.' }, speakers: [], turns: [{ speaker: 1, start: 5, text: 'Send me the draft.' }] };
    return null;
  };
  const bridge = new EventEmitter();
  const find = new Find({ store, vault, msGet, bridge, now: () => NOW * 1000, debounceMs: 5, keyboardLayouts: ['us', 'ru'], swap: fixtureSwap() });
  find.syncLocal();
  await find.syncPeople();
  await find.syncMeetings();
  await find.syncNotes();
  return { find, store, db, ids, bridge };
}

const flat = (r) => r.groups.flatMap((g) => g.items);

test('find: every source, grouped, with deep links and highlights', async () => {
  const { find, ids } = await setup();
  const s = find.stats();
  assert.equal(s.meeting, 6);
  assert.ok(s.line >= 2);
  assert.equal(s.note, 1, 'the Real Meetings note is its meeting, not a note');
  assert.equal(s.person, 2, 'the meetings service\'s person and the People note');
  const r = await find.find(1, { q: 'alpha' });
  const types = r.groups.map((g) => g.type);
  assert.ok(types.includes('meeting') && types.includes('note'), types.join());
  const m = r.groups.find((g) => g.type === 'meeting').items[0];
  assert.equal(m.deepLink, 'suslik://meeting/rec1');
  assert.ok(m.why.includes('title'));
  assert.deepEqual(m.titleHighlights.map(([a, b]) => m.title.slice(a, b)), ['Alpha']);
  const hires = (await find.find(1, { q: 'дизайнеры верстальщики type:meeting' })).groups[0].items;
  assert.ok(hires.every((i) => i.kind === 'meeting'), 'transcript moments roll up into their meetings');
  const rolled = hires.find((i) => i.ref === 'meeting:rec1');
  assert.equal(rolled.deepLink, 'suslik://meeting/rec1', 'the link opens the meeting itself');
  assert.equal(rolled.moment.t, 754);
  assert.match(rolled.moment.snippet, /дизайнеры-верстальщики/);
  assert.ok(rolled.moment.highlights.length >= 2);
  assert.match(rolled.snippet, /^Алекс обсуждает Alpha/, 'the snippet is the summary');
  const msg = flat(await find.find(1, { q: 'черновиков' })).find((i) => i.kind === 'message');
  assert.equal(msg.deepLink, `suslik://chat/${ids.hf}?message=2`);
  assert.equal(msg.title, 'Harbor Foundation почта', 'a message carries its chat title');
  assert.ok(r.topHit);
});

test('find: meetings are found by their summary; transcript moments roll up into them and rank below', async () => {
  const { find } = await setup();
  // A summary match: the meeting, with the summary as its snippet.
  const summary = flat(await find.find(1, { q: 'компилятор', types: 'meeting' }));
  const rec3 = summary.find((i) => i.ref === 'meeting:rec3');
  assert.equal(rec3.kind, 'meeting');
  assert.match(rec3.snippet, /квантовый компилятор Zephyr/);
  assert.deepEqual(rec3.highlights.map(([a, b]) => rec3.snippet.slice(a, b)), ['компилятор']);
  assert.equal(rec3.moment, undefined, 'nothing in its transcript matched');
  assert.match(flat(await find.find(1, { q: 'отчёты' }))[0].snippet, /Прислать отчёты \(Alex\)/, 'action items are summary too');

  // A transcript-only match: still one meeting result (not a line), summary snippet, the moment alongside.
  const only = flat(await find.find(1, { q: 'чинить' }));
  assert.deepEqual(only.map((i) => `${i.kind}:${i.ref}`), ['meeting:meeting:rec4']);
  const m = only[0];
  assert.equal(m.deepLink, 'suslik://meeting/rec4');
  assert.equal(m.meetingId, 'rec4');
  assert.match(m.snippet, /^Планирование недели/);
  assert.deepEqual(m.highlights, []);
  assert.equal(m.moment.t, 61);
  assert.match(m.moment.snippet, /Zephyr надо чинить/);
  assert.deepEqual(m.moment.highlights.map(([a, b]) => m.moment.snippet.slice(a, b)), ['чинить']);

  // Ranking: rec3 (old, summary match) above rec4 (yesterday, the word three times in a much-opened moment).
  const lineRef = find.db.prepare("SELECT ref FROM docs WHERE type = 'line' AND parent_ref = 'meeting:rec4' AND body LIKE '%Zephyr%'").get().ref;
  for (let i = 0; i < 8; i++) find.opened(1, lineRef);
  for (const q of ['zephyr', 'Zephyr type:meeting']) {
    const items = flat(await find.find(1, { q }));
    assert.ok(!items.some((i) => i.kind === 'line'), q);
    const meetings = items.filter((i) => i.type === 'meeting').map((i) => i.ref);
    assert.deepEqual(meetings, ['meeting:rec3', 'meeting:rec4'], q);
  }

  // No meetings service summary: the note's Summary section, then just who was there; how many have none is counted.
  const note = flat(await find.find(1, { q: 'регата' }));
  assert.equal(note[0].ref, 'meeting:rec5');
  assert.match(note[0].snippet, /парусную регату/); // its first section, whatever the heading says
  assert.match(flat(await find.find(1, { q: 'marta' })).find((i) => i.ref === 'meeting:rec5').snippet, /With Marta Sails/);
  const bare = flat(await find.find(1, { q: 'короткая запись' })).find((i) => i.ref === 'meeting:rec6');
  assert.equal(bare.snippet, 'With Olga Nord');
  assert.equal(find.meetingsWithoutSummary(), 1);
});

test('find: stems, prefix, typos, layout, transliteration (and why)', async () => {
  const { find } = await setup();
  const first = async (q, type) => flat(await find.find(1, { q })).find((i) => !type || i.type === type);
  const stemHit = await first('встреча', 'message');
  assert.match(stemHit.snippet, /Встречи/);
  assert.ok(stemHit.why.includes('stem'));
  const pre = await first('schedu', 'chat');
  assert.equal(pre.title, 'Scheduling review round');
  assert.ok(pre.why.includes('prefix'));
  const typo = await first('harbr fundation', 'folder');
  assert.equal(typo?.title, 'Harbor Foundation');
  assert.ok(typo.why.includes('typo'), typo.why.join());
  const layout = await first('ghbdtn', 'message');
  assert.match(layout.snippet, /привет/);
  assert.ok(layout.why.includes('layout'));
  const lat = await first('privet', 'message');
  assert.match(lat.snippet, /привет/, 'a Latin word finds the words whose Latin spelling it is');
  assert.ok(lat.why.includes('translit'));
  const tr = await first('grisha', 'person');
  assert.equal(tr?.title, 'Гриша Петров');
  const back = await first('гриша', 'person');
  assert.equal(back?.title, 'Гриша Петров');
  const greg = await first('грег', 'person');
  assert.equal(greg?.title, 'Greg Hale Webb', 'Cyrillic query, Latin name');
  assert.equal(greg.deepLink, 'suslik://person/p_greg');
});

test('find: ranking basics — title first, people/folders first for short queries, recency, frecency', async () => {
  const { find, ids } = await setup();
  const r = await find.find(1, { q: 'harbor foundation' });
  assert.equal(r.topHit.type, 'folder', JSON.stringify(r.topHit));
  assert.equal(r.groups[0].type, 'folder');
  const msgs = (await find.find(1, { q: 'scheduling draft', types: 'message' })).groups[0].items;
  assert.equal(msgs[0].chatId, ids.recent, 'the newer message first');
  assert.ok(msgs.findIndex((i) => i.chatId === ids.old) > 0);
  // Opening the old one a few times lifts it.
  const oldRef = msgs.find((i) => i.chatId === ids.old).ref;
  for (let i = 0; i < 6; i++) assert.deepEqual(find.opened(1, oldRef), { recorded: true });
  const again = (await find.find(1, { q: 'scheduling draft', types: 'message' })).groups[0].items;
  assert.equal(again[0].chatId, ids.old);
  assert.deepEqual(find.opened(1, 'message:nope'), { recorded: false });
});

test('find: filters — from:, in:, type:, date, has:file, phrase, exclusion, filters only', async () => {
  const { find, ids } = await setup();
  const g = await find.find(1, { q: 'from:greg scheduling' });
  assert.deepEqual(flat(g).map((i) => i.ref), ['meeting:rec2'], 'Greg\'s meeting, not every scheduling chat');
  assert.equal(g.query.filters.people[0].matches[0].personId, 'p_greg');
  const inF = flat(await find.find(1, { q: 'in:harbor привет' }));
  assert.ok(inF.length && inF.every((i) => i.chatId === ids.hf));
  assert.deepEqual((await find.find(1, { q: 'type:meeting' })).groups.map((x) => x.type), ['meeting'], 'filters alone list recent items');
  assert.equal(flat(await find.find(1, { q: 'alpha 2026-10' })).length, 0, 'nothing from October');
  assert.ok(flat(await find.find(1, { q: 'alpha 2026-11' })).length > 0);
  const hf = flat(await find.find(1, { q: 'has:file report' }));
  assert.ok(hf.length && hf.every((i) => i.kind === 'message' || i.kind === 'file'), hf.map((i) => i.kind).join());
  assert.ok(hf.some((i) => i.kind === 'file' && i.deepLink === 'suslik://file/f_report'));
  const ph = flat(await find.find(1, { q: '"draft updated"' }));
  assert.deepEqual(ph.map((i) => i.chatId), [ids.recent]);
  const ex = flat(await find.find(1, { q: 'scheduling draft -yesterday', types: 'message' }));
  assert.ok(!ex.some((i) => i.chatId === ids.recent));
});

test('find: a test account sees only its own chats, messages and files', async () => {
  const { find, ids } = await setup();
  const mine = flat(await find.find(2, { q: 'scheduling' }));
  assert.ok(mine.length >= 2);
  assert.ok(mine.every((i) => ['chat', 'message', 'file', 'action'].includes(i.type)), mine.map((i) => i.type).join());
  assert.ok(mine.some((i) => i.chatId === ids.secret));
  assert.ok(mine.some((i) => i.ref === 'file:f_test'));
  assert.ok(!mine.some((i) => i.chatId != null && i.chatId !== ids.secret));
  assert.equal(flat(await find.find(2, { q: 'alpha' })).length, 0, 'no meetings, notes or people');
  const owner = flat(await find.find(1, { q: 'scheduling' }));
  assert.ok(!owner.some((i) => i.chatId === ids.secret || i.ref === 'file:f_test'), 'and the owner does not see the tester\'s');
  assert.deepEqual(find.opened(2, 'meeting:rec1'), { recorded: false });
});

test('find: bridge events update the index; paging within one type', async () => {
  const { find, store, ids, bridge } = await setup();
  const m = store.addMessage(ids.hf, { role: 'assistant', text: 'Zanzibar trip booked' });
  bridge.emit('message', { chatId: ids.hf, id: m.id, streaming: false }, 1);
  // Waited for, not slept on: the refresh is a debounce away (5 ms here; the periodic pass, 5 minutes).
  await until(async () => flat(await find.find(1, { q: 'zanzibar' })).length, { what: 'the new message in the index' });
  assert.equal(flat(await find.find(1, { q: 'zanzibar' }))[0]?.messageId, m.id);
  store.updateMessage(ids.hf, m.id, { hidden: 1 });
  bridge.emit('message', { chatId: ids.hf, id: m.id }, 1);
  await until(async () => !flat(await find.find(1, { q: 'zanzibar' })).length, { what: 'hidden messages to leave the index' });

  const p1 = await find.find(1, { q: 'scheduling', types: 'message', limit: 1 });
  assert.equal(p1.groups[0].items.length, 1);
  assert.ok(p1.groups[0].more && p1.groups[0].cursor);
  const p2 = await find.find(1, { q: 'scheduling', types: 'message', limit: 1, cursor: p1.groups[0].cursor });
  assert.notEqual(p2.groups[0].items[0].ref, p1.groups[0].items[0].ref);
});

test('GET /api/v1/find and POST /api/v1/find/opened over HTTP: owner auth, test accounts scoped', async () => {
  const crypto = await import('node:crypto');
  const { Auth, totpAt, base32Decode } = await import('../src/auth.js');
  const { buildServer } = await import('../src/server.js');
  const { loadConfig } = await import('./test-config.js');
  const config = loadConfig({ SUSLIK_PACE_MS: '0', SUSLIK_SECRET_KEY: crypto.randomBytes(32).toString('hex'), SUSLIK_APP_DIR: fs.mkdtempSync(path.join(os.tmpdir(), 'suslik-app-')) });
  const db = openDb(':memory:');
  const store = new Store(db);
  const auth = new Auth({ db, config });
  const SECRET = Buffer.from('12345678901234567890');
  auth.setPassword('owner password 123');
  auth.setTotpSecret(SECRET);
  const { Bridge } = await import('../src/bridge.js');
  const bridge = Object.assign(new EventEmitter(), { search: Bridge.prototype.search.bind({ store }) });
  const own = store.createChat({ sessionKey: 'agent:main:o', title: 'Zanzibar owner plans' });
  store.addMessage(own.id, { role: 'user', text: 'zanzibar flights' });
  const t = auth.createTestUser('ci');
  const theirs = store.createChat({ sessionKey: 'agent:main:t', title: 'Zanzibar tester', userId: t.id });
  store.addMessage(theirs.id, { role: 'user', text: 'zanzibar test' });
  const find = new Find({ store, bridge });
  find.syncLocal();
  const app = buildServer({ config, auth, bridge, store, find });
  const login = async (password, secret) => {
    const r = await app.inject({ method: 'POST', url: '/api/v1/auth/login', payload: { password, totp: totpAt(secret, Math.floor(Date.now() / 30_000)), deviceName: 'x' } });
    assert.equal(r.statusCode, 200, r.body);
    return { authorization: `Bearer ${r.json().token}` };
  };
  assert.equal((await app.inject({ url: '/api/v1/find?q=zanzibar' })).statusCode, 401);
  const owner = await login('owner password 123', SECRET);
  const r = (await app.inject({ url: '/api/v1/find?q=zanzibar', headers: owner })).json();
  assert.deepEqual([...new Set(flat(r).map((i) => i.chatId))], [own.id]);
  assert.equal(r.query.text, 'zanzibar');
  const tester = await login(t.password, base32Decode(t.totpSecret));
  const tr = (await app.inject({ url: '/api/v1/find?q=zanzibar&types=chat,message,person', headers: tester })).json();
  assert.deepEqual([...new Set(flat(tr).map((i) => i.chatId))], [theirs.id]);
  const op = await app.inject({ method: 'POST', url: '/api/v1/find/opened', headers: owner, payload: { ref: `chat:${own.id}` } });
  assert.deepEqual(op.json(), { recorded: true });
  assert.deepEqual((await app.inject({ method: 'POST', url: '/api/v1/find/opened', headers: tester, payload: { ref: `chat:${own.id}` } })).json(), { recorded: false });
  assert.equal((await app.inject({ method: 'POST', url: '/api/v1/find/opened', headers: owner, payload: {} })).statusCode, 400);
  assert.equal((await app.inject({ url: '/api/v1/search?q=zanzibar', headers: owner })).json().messages.length, 1, 'the old search still works');
  await app.close();
});

test('find: a new attachment and a new inbox item reach the index without waiting for the periodic pass', async () => {
  const { find, store, db, ids } = await setup();
  db.prepare("INSERT INTO files (id, user_id, origin, name, mime, size, received, rel_path, created_at) VALUES ('f_new', 1, 'upload', 'Quarterly_Report.xlsx', 'application/vnd.ms-excel', 10, 1, 'q.xlsx', ?)").run(NOW);
  store.addMessage(ids.hf, { role: 'user', text: 'see attached', attachments: [{ fileId: 'f_new', name: 'Quarterly_Report.xlsx' }] });
  find.soon(ids.hf);
  // The chat's refresh (a debounce away) sees the new attachment and asks for the files pass: two debounces, not
  // the periodic pass 5 minutes away. Waited for, not slept on: one sleep for both was missed on a loaded CI box.
  await until(async () => flat(await find.find(1, { q: 'quarterly', types: 'file' })).some((i) => i.ref === 'file:f_new' && i.chatId === ids.hf),
    { what: 'the new attachment in the index' });
  new Inbox({ db }).create(1, { title: 'Zebra crossing reminder' });
  find.soon('inbox');
  await until(async () => flat(await find.find(1, { q: 'zebra' }))[0]?.type === 'inbox', { what: 'the new inbox item in the index' });
});

// feature: files.sort_search
test('find: PDFs are found by their text once read, with the chat title and message; re-read when they change', async () => {
  const { find, db, ids } = await setup();
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), 'find-pdf-'));
  fs.writeFileSync(path.join(dir, 'x.pdf'), '%PDF-1.4 x');
  find.files = { absPath: (row) => path.join(dir, row.rel_path) };
  const read = [];
  find.pdfText = async (file) => { read.push(path.basename(file)); return 'Boarding pass\n\n\n\nGate 14,   seat 12A, boarding 07:40'; };
  assert.equal(flat(await find.find(1, { q: 'boarding', types: 'file' })).length, 0, 'names only before the text is read');

  assert.equal(await find.extractPdfs(), 1);
  const hit = flat(await find.find(1, { q: 'seat 12a', types: 'file' }))[0];
  assert.equal(hit?.ref, 'file:f_report');
  assert.equal(hit.chatTitle, 'Report files');
  assert.equal(hit.chatId, ids.files);
  assert.ok(hit.messageId > 0);
  assert.deepEqual(hit.highlights.map(([a, b]) => hit.snippet.slice(a, b).toLowerCase()), ['seat', '12a']);
  assert.equal(find.db.prepare("SELECT text FROM file_text WHERE file_id = 'f_report'").get().text, 'Boarding pass\n\nGate 14, seat 12A, boarding 07:40', 'runs of spaces and blank lines folded');
  assert.equal(await find.extractPdfs(), 0, 'read once');
  assert.deepEqual(read, ['x.pdf']);

  db.prepare("UPDATE files SET size = 11 WHERE id = 'f_report'").run();
  find.pdfText = async () => 'Invoice for the catamaran';
  assert.equal(await find.extractPdfs(), 1, 'a changed file is read again');
  assert.equal(flat(await find.find(1, { q: 'catamaran', types: 'file' }))[0]?.ref, 'file:f_report');
  assert.equal(flat(await find.find(1, { q: 'seat 12a', types: 'file' })).length, 0, 'the old text is gone');
  fs.rmSync(dir, { recursive: true, force: true });
});

test('find: no pdftotext, a missing PDF or a failing one leave PDFs found by name', async () => {
  const { find, db } = await setup();
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), 'find-pdf-'));
  find.files = { absPath: (row) => path.join(dir, row.rel_path) };
  const logs = [];
  find.log = (s) => logs.push(s);
  let calls = 0;
  find.pdfText = async () => { calls++; throw Object.assign(new Error('spawn pdftotext ENOENT'), { code: 'ENOENT' }); };
  assert.equal(await find.extractPdfs(), 0, 'a PDF not on disk yet is skipped');
  assert.equal(calls, 0);
  assert.equal(db.prepare('SELECT 1 FROM sqlite_master WHERE name = ?').get('file_text'), undefined, 'the cache lives in the index file');
  fs.writeFileSync(path.join(dir, 'x.pdf'), '%PDF');
  assert.equal(await find.extractPdfs(), 0);
  assert.equal(calls, 1);
  assert.ok(logs.some((l) => /pdftotext is not installed/.test(l)));
  assert.equal(await find.extractPdfs(), 0, 'and is not tried again');
  assert.equal(calls, 1);
  find.pdfOff = false;
  find.pdfText = async () => { throw new Error('Syntax Error: broken xref'); };
  assert.equal(await find.extractPdfs(), 1, 'a broken PDF is recorded, not retried');
  assert.equal(await find.extractPdfs(), 0);
  assert.equal(flat(await find.find(1, { q: 'lumen', types: 'file' }))[0]?.ref, 'file:f_report', 'still found by name');
  fs.rmSync(dir, { recursive: true, force: true });
});

test('find: a file is found by the title of the chat it was sent in', async () => {
  const { find, store, db } = await setup();
  const c = store.createChat({ sessionKey: 'agent:main:t:madrid:1', title: 'Madrid trip', userId: 1, at: NOW });
  store.addMessage(c.id, { role: 'user', text: '', date: NOW, attachments: [{ fileId: 'f_img', name: 'IMG_0042.jpg' }] });
  db.prepare("INSERT INTO files (id, user_id, origin, name, mime, size, received, rel_path, created_at) VALUES ('f_img', 1, 'upload', 'IMG_0042.jpg', 'image/jpeg', 10, 1, 'i.jpg', ?)").run(NOW);
  find.syncLocal();
  const r = flat(await find.find(1, { q: 'madrid', types: 'file' }));
  assert.deepEqual(r.map((i) => i.ref), ['file:f_img']);
  assert.equal(r[0].chatTitle, 'Madrid trip');
  assert.equal(r[0].chatId, c.id);
  store.updateChat(c.id, { title: 'Toledo trip' });
  find.syncLocal();
  assert.equal(flat(await find.find(1, { q: 'madrid', types: 'file' })).length, 0, 'a renamed chat re-keys its files');
  assert.equal(flat(await find.find(1, { q: 'toledo', types: 'file' }))[0]?.ref, 'file:f_img');
});

test('pdftotext: reads a real PDF when poppler is installed', { skip: !['/usr/bin/pdftotext', '/usr/local/bin/pdftotext'].some((p) => fs.existsSync(p)) && 'pdftotext not installed' }, async () => {
  const { pdftotext } = await import('../src/find.js');
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), 'pdftotext-'));
  const file = path.join(dir, 'a.pdf');
  fs.writeFileSync(file, minimalPdf('Seat 12A Madrid'));
  assert.match(await pdftotext(file), /Seat 12A Madrid/);
  await assert.rejects(pdftotext(path.join(dir, 'none.pdf')));
  fs.rmSync(dir, { recursive: true, force: true });
});

/** A one-page PDF with one line of Helvetica text (offsets computed, so poppler reads it without repair). */
function minimalPdf (text) {
  const stream = `BT /F1 18 Tf 72 720 Td (${text}) Tj ET`;
  const objs = [
    '<< /Type /Catalog /Pages 2 0 R >>',
    '<< /Type /Pages /Kids [3 0 R] /Count 1 >>',
    '<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] /Contents 4 0 R /Resources << /Font << /F1 5 0 R >> >> >>',
    `<< /Length ${stream.length} >>\nstream\n${stream}\nendstream`,
    '<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>',
  ];
  let out = '%PDF-1.4\n';
  const offs = [];
  objs.forEach((o, i) => { offs.push(out.length); out += `${i + 1} 0 obj\n${o}\nendobj\n`; });
  const xref = out.length;
  out += `xref\n0 ${objs.length + 1}\n0000000000 65535 f \n${offs.map((o) => `${String(o).padStart(10, '0')} 00000 n \n`).join('')}`;
  out += `trailer\n<< /Size ${objs.length + 1} /Root 1 0 R >>\nstartxref\n${xref}\n%%EOF\n`;
  return out;
}

test('find: an index written with stems gets its words written again, once', async () => {
  const { find } = await setup();
  const d = find.db.prepare("SELECT id, title FROM docs WHERE type = 'folder' LIMIT 1").get();
  find.q.wordsDel.run(d.id);
  find.q.wordsAdd.run(d.id, `${d.title} zzstem`, '');
  find.db.prepare("DELETE FROM find_meta WHERE key = 'words'").run();
  const hit = () => find.db.prepare("SELECT rowid FROM docs_words WHERE docs_words MATCH 'zzstem'").all().length;
  assert.equal(hit(), 1);
  assert.ok(await find.rewriteWords() > 0);
  assert.equal(hit(), 0, 'the stale token is gone');
  assert.equal(await find.rewriteWords(), 0, 'done once');
});
