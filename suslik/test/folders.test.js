// SPDX-License-Identifier: AGPL-3.0-only
import { test } from 'node:test';
import assert from 'node:assert/strict';
import { openDb, Store } from '../src/db.js';
import { Folders, parseOrganise, parseTidy, sameName, AUTO_SCORE, TARGET_FOLDERS, ASKS_PER_WEEK, ORGANISE_SYSTEM } from '../src/folders.js';
import { buildInternalServer } from '../src/server.js';
import { postAnthropicStream } from '../src/ai.js';

/** A store with chats (title, first user line, bot reply) for one owner, plus one of another account. */
function setup (answers) {
  const store = new Store(openDb(':memory:'));
  const mk = (title, userText, botText, userId = 1) => {
    const c = store.createChat({ sessionKey: `agent:main:t:${title}`, title, userId });
    store.addMessage(c.id, { role: 'user', text: userText });
    store.addMessage(c.id, { role: 'assistant', text: botText });
    store.updateChat(c.id, { named_at: 1 });
    return c.id;
  };
  const ids = {
    pa: mk('Project A chat', 'Business model for Project A?', 'Three options...'),
    hs: mk('Rust at Northwind', 'Who uses Rust?', 'Northwind, Acme Bank...'),
    draft: mk('Draft review', 'Review my draft', 'Slide 3 is weak'),
    vinyl: mk('Мне нужна эта лампа', 'Где купить лампу?', 'Etsy'),
    car: mk('Car stereo update', 'Как обновить магнитолу в машине?', 'Через дилера'),
    mail: mk('Emails in northwind', 'Check my mail', 'Five new'),
    other: mk('Someone else', 'hi', 'hello', 2),
  };
  const calls = [];
  const ask = async (system, text, schema, opts) => {
    calls.push({ system, text, opts });
    const a = answers[opts.purpose] ?? (opts.purpose === 'review' ? { chats: [] } : undefined);
    return JSON.stringify(typeof a === 'function' ? a(text, ids) : a);
  };
  const events = [];
  const bridge = { on () {}, off () {}, emit: (t, v, u) => events.push({ t, v, u }) };
  const folders = new Folders({ store, bridge, ask, debounceMs: 0 });
  return { store, folders, ids, calls, events };
}

/** Makes every folder 8 days old: past the week in which a new folder is never offered for merging. */

const firstBuild = (ids) => ({
  folders: [
    { ref: 'new1', title: 'Folder A', emoji: '🧮', description: 'folder one', chats: [{ id: ids.pa, score: 0.95 }, { id: ids.hs, score: 0.7 }, { id: ids.draft, score: 0.65 }] },
    { ref: 'new2', title: 'Folder B', emoji: '💰', description: 'folder two', chats: [{ id: ids.draft, score: 0.9 }, { id: ids.pa, score: 0.5 }] },
    { ref: 'new3', title: 'Shopping', emoji: '🛍️', description: 'shopping', chats: [{ id: ids.vinyl, score: 0.9 }, { id: ids.car, score: 0.45 }] },
    { ref: 'new4', title: 'Mail', emoji: '📧', description: 'mail', chats: [{ id: ids.mail, score: 0.95 }, { id: 99999, score: 0.9 }] },
  ],
  merge: [],
});

/** The folder ref of the folder with this emoji in a prompt ("f3: 🛍️ Shopping"). */
const refOf = (t, emoji) => `f${t.match(new RegExp(`f(\\d+): ${emoji}`))[1]}`;

test('the first build makes the folders, each chat in its best one, only the owner\'s chats, maybes go to the review', async () => {
  const { folders, ids, calls, events } = setup({
    organise: (t, ids) => firstBuild(ids),
    review: (t, ids) => ({ chats: [{ id: ids.car, ref: refOf(t, '🛍️'), confidence: 0.8, why: 'Shopping for the car' }] }),
  });
  await folders.organise(1);
  assert.ok(!calls[0].text.includes('Someone else'), 'another account\'s chats are never sent');
  assert.ok(calls[0].opts.maxTokens >= 64000, 'room to think first: 32 000 was cut off live');
  const v = folders.view(1);
  assert.deepEqual(v.folders.map((f) => f.title), ['Folder A', 'Folder B', 'Shopping', 'Mail']);
  const by = Object.fromEntries(v.folders.map((f) => [f.title, f.chatIds]));
  assert.deepEqual(by['Folder A'].sort(), [ids.pa, ids.hs].sort());
  assert.deepEqual(by['Folder B'], [ids.draft], 'the best of two folders, not both');
  assert.deepEqual(by['Mail'], [ids.mail], 'an unknown chat id from the model is dropped');
  assert.ok(!by['Shopping'].includes(ids.car), `below ${AUTO_SCORE} is not filed`);
  const review = calls.find((c) => c.opts.purpose === 'review');
  assert.ok(review && review.text.includes('Car stereo update') && !review.text.includes('#' + ids.pa + ' '), 'only the maybes go to the review');
  const add = v.suggestions.filter((s) => s.kind === 'add');
  assert.deepEqual(add.map((s) => [s.chatIds, s.why]), [[[ids.car], 'Shopping for the car']], 'only what the review picked is suggested, with its reason');
  assert.ok(events.some((e) => e.t === 'folders' && e.u === 1));
  assert.equal(folders.view(2).folders.length, 0);
});

test('manual beats auto: a removed chat is not put back, a manual title stays, a deleted folder is not recreated', async () => {
  let round = 0;
  const { folders, ids } = setup({
    organise: (t, ids) => {
      round++;
      if (round === 1) return firstBuild(ids);
      return { folders: [
        { ref: 'f1', title: 'Folder D', emoji: '🧮', description: '', chats: [{ id: ids.hs, score: 0.9 }, { id: ids.car, score: 0.9 }] },
        { ref: 'new1', title: 'Shopping', emoji: '🛒', description: '', chats: [{ id: ids.vinyl, score: 0.9 }, { id: ids.car, score: 0.9 }, { id: ids.mail, score: 0.9 }] },
      ] };
    },
  });
  await folders.organise(1);
  const first = folders.rows(1)[0];
  folders.removeChat(1, first.id, ids.hs);
  folders.update(1, first.id, { title: 'My folder' });
  const shop = folders.rows(1).find((f) => f.title === 'Shopping');
  folders.remove(1, shop.id);
  await folders.organise(1);
  const v = folders.view(1);
  const f1 = v.folders.find((f) => f.id === first.id);
  assert.equal(f1.title, 'My folder');
  assert.ok(!f1.chatIds.includes(ids.hs), 'the chat the owner removed stays out');
  assert.ok(f1.chatIds.includes(ids.car), 'auto still adds other chats');
  assert.ok(!v.folders.some((f) => f.title === 'Shopping'), 'a deleted folder is not recreated');
});

test('a later new topic: 3 sure chats in no folder make a folder by itself; fewer, or chats that have one, do not', async () => {
  const topic = { answer: null };
  const { folders, ids } = setup({ organise: () => topic.answer });
  const first = folders.insertAuto(1, { title: 'Folder A', emoji: '🧮', kind: 'area' });
  folders.link(ids.pa, first, 0.7, 'auto');
  const tech = (...c) => ({ folders: [{ ref: 'new1', title: 'Tech', emoji: '💻', description: '', chats: c.map((id) => ({ id, score: 0.9 })) }] });
  topic.answer = tech(ids.pa, ids.hs, ids.mail);
  await folders.organise(1);
  assert.deepEqual(folders.rows(1).map((f) => f.title), ['Folder A'], 'two free chats: not a folder, and no question about it');
  assert.equal(folders.view(1).suggestions.length, 0);
  topic.answer = tech(ids.pa, ids.hs, ids.mail, ids.car);
  await folders.organise(1);
  const made = folders.rows(1).find((f) => f.title === 'Tech');
  assert.deepEqual(folders.members(made.id).sort(), [ids.hs, ids.mail, ids.car].sort(), 'a chat that has a folder stays there');
});

test('a new chat is filed into its best folder; one that has a folder is left there', async () => {
  const { folders, store, ids, calls } = setup({
    organise: (t, ids) => firstBuild(ids),
    assign: (t) => ({ folders: [{ ref: refOf(t, '💰'), score: 0.7 }, { ref: refOf(t, '🧮'), score: 0.8 }] }),
  });
  await folders.organise(1);
  const c = store.createChat({ sessionKey: 'agent:main:t:new', title: 'Dex questions', userId: 1 });
  store.addMessage(c.id, { role: 'user', text: 'Questions about Dex' });
  store.addMessage(c.id, { role: 'assistant', text: 'Here' });
  const filed = [];
  folders.onFiled = (...a) => filed.push(a);
  await folders.assign(c.id);
  assert.deepEqual(folders.foldersOf(c.id).map((f) => f.emoji), ['🧮'], 'one folder, the best');
  assert.equal(filed.length, 1, 'told, so it has an Undo');
  const n = calls.length;
  await folders.assign(ids.pa);
  assert.equal(calls.length, n, 'a chat that has its folder is not asked about');
});

test('the model answer is validated: junk refs, empty titles and bad scores go', () => {
  const r = parseOrganise(JSON.stringify({ folders: [
    { ref: 'f9', title: 'X', emoji: '😀', description: '', chats: [{ id: 1, score: 0.9 }] },
    { ref: 'new1', title: '  "Work" 💼 ', emoji: 'not emoji', description: '', chats: [{ id: 1, score: 0.9 }, { id: 2, score: 0.1 }, { id: 3, score: 'x' }] },
    { ref: 'new1', title: 'Dup', emoji: '😀', description: '', chats: [] },
    { ref: 'new2', title: '', emoji: '😀', description: '', chats: [{ id: 1, score: 1 }] },
  ] }), { chatIds: [1, 2, 3], refs: new Set(['f1']) });
  assert.equal(r.folders.length, 1);
  assert.equal(r.folders[0].title, 'Work');
  assert.equal(r.folders[0].emoji, '📁');
  assert.deepEqual([...r.folders[0].chats.keys()], [1]);
  assert.throws(() => parseOrganise('{"folders":[]}', { chatIds: [], refs: new Set() }));
});

test('another account cannot touch the owner\'s folders', async () => {
  const { folders, ids } = setup({ organise: (t, ids) => firstBuild(ids) });
  await folders.organise(1);
  const f = folders.rows(1)[0];
  assert.throws(() => folders.update(2, f.id, { title: 'x' }), /Folder not found/);
  assert.throws(() => folders.addChat(1, f.id, ids.other), /Chat not found/);
});

test('folder titles are English: Russian ones are asked again once, then refused', async () => {
  let n = 0;
  const ru = (ids) => ({ folders: [{ ref: 'new1', title: 'Почта', emoji: '📧', description: '', chats: [{ id: ids.mail, score: 0.9 }] }] });
  const { folders, calls } = setup({ organise: (t, ids) => (++n === 1 ? ru(ids) : firstBuild(ids)) });
  await folders.organise(1);
  assert.equal(calls.filter((c) => c.opts.purpose === 'organise').length, 2);
  assert.match(calls[1].text, /must be in English/);
  assert.ok(folders.view(1).folders.every((f) => /^[A-Za-z ]+$/.test(f.title)));
  const twice = setup({ organise: (t, ids) => ru(ids) });
  await assert.rejects(twice.folders.organise(1), /not in English/);
  assert.equal(twice.folders.view(1).folders.length, 0);
});

test('existing AI titles go English, the owner\'s own and the ids and chats stay', async () => {
  const { folders, store, ids } = setup({
    organise: (t, ids) => firstBuild(ids),
    retitle: (t) => ({ titles: t.split('\n').map((l) => ({ ref: l.split(':')[0], title: l.includes('Рабочие') ? 'Work' : l.includes('Покупки') ? 'Shopping' : 'Personal' })) }),
  });
  await folders.organise(1);
  const [a, b, c] = folders.rows(1);
  store.db.prepare('UPDATE folders SET title = ? WHERE id = ?').run('Рабочие дела', a.id);
  store.db.prepare('UPDATE folders SET title = ? WHERE id = ?').run('Покупки', b.id);
  folders.update(1, c.id, { title: 'Мои дела' }); // the owner's own name: kept
  folders.suggest(1, 'create', { title: 'Личное', emoji: '🎲', chatIds: [ids.vinyl] });
  const before = folders.members(a.id);
  assert.equal(await folders.retitle(1), 3);
  const v = folders.view(1);
  assert.equal(v.folders.find((f) => f.id === a.id).title, 'Work');
  assert.equal(v.folders.find((f) => f.id === b.id).title, 'Shopping');
  assert.equal(v.folders.find((f) => f.id === c.id).title, 'Мои дела');
  assert.deepEqual(folders.members(a.id), before);
  assert.ok(v.suggestions.some((s) => s.kind === 'create' && s.title === 'Personal' && /^New folder/.test(s.text)));
  assert.equal(await folders.retitle(1), 0, 'nothing left to translate');
});

test('find similar: one model call over the other chats, hits become one-chat pending suggestions, removals and dismissals stay out', async () => {
  const { folders, ids, calls, events } = setup({
    similar: (t, ids) => ({ chats: [{ id: ids.hs, score: 0.8 }, { id: ids.draft, score: 0.5 }, { id: ids.car, score: 0.2 }, { id: ids.other, score: 0.9 }, { id: 4242, score: 0.9 }, { id: ids.vinyl, score: 0.9 }] }),
  });
  const f = folders.create(1, { title: 'Folder X', emoji: '🧮', chatIds: [ids.pa] });
  folders.removeChat(1, f.id, ids.vinyl); // the owner took it out: never offered again
  folders.addChat(1, f.id, ids.mail);
  folders.removeChat(1, f.id, ids.mail);
  events.length = 0;
  const r = await folders.similar(1, f.id);
  assert.equal(calls.length, 1, 'one model call');
  assert.equal(calls[0].opts.purpose, 'similar');
  assert.match(calls[0].text, /Folder: 🧮 Folder X/);
  assert.match(calls[0].text, /Chats in it \(1\):\n#\d+ .*Project A chat/);
  assert.ok(!calls[0].text.includes('Someone else'), 'another account\'s chats are never sent');
  assert.ok(!calls[0].text.includes('Мне нужна эта лампа') && !calls[0].text.includes('Emails in northwind'), 'removed chats are not candidates');
  assert.deepEqual(r.suggestions.map((s) => s.chatIds), [[ids.hs], [ids.draft]], 'known candidates at 0.4+ only, one suggestion per chat');
  assert.ok(r.suggestions.every((s) => s.kind === 'add' && s.folderId === f.id && s.source === 'similar'));
  assert.ok(events.some((e) => e.t === 'folders' && e.u === 1), 'the folders event goes out');
  // Dismissing one: a second search never brings it back.
  folders.decide(1, r.suggestions[1].id, false);
  folders.decide(1, r.suggestions[0].id, true);
  assert.ok(folders.view(1).folders.find((x) => x.id === f.id).chatIds.includes(ids.hs));
  const again = await folders.similar(1, f.id);
  assert.ok(!calls[1].text.includes('Draft review'), 'a dismissed chat is not a candidate again');
  assert.ok(!calls[1].text.split('Other chats')[1].includes('Rust at Northwind'), 'a chat now in the folder is not a candidate');
  assert.deepEqual(again.suggestions, []);
});

test('find similar: owner only, and the daily AI budget holds', async () => {
  const { folders, ids, calls } = setup({ similar: () => ({ chats: [] }) });
  const f = folders.create(1, { title: 'Folder X', chatIds: [ids.pa] });
  await assert.rejects(folders.similar(2, f.id), /Folder not found/);
  folders.budget.available = () => false;
  await assert.rejects(folders.similar(1, f.id), (e) => e.status === 429);
  assert.equal(calls.length, 0);
});

test('one chat of a many-chat suggestion is decided on its own; a dismissed chat is never suggested for that folder again', async () => {
  const { folders, ids } = setup({});
  const f = folders.create(1, { title: 'Folder X', chatIds: [ids.pa] });
  folders.suggest(1, 'add', { folderId: f.id, chatIds: [ids.hs, ids.draft, ids.car] });
  let s = folders.view(1).suggestions[0];
  folders.decide(1, s.id, true, { chatId: ids.hs });
  folders.decide(1, s.id, false, { chatId: ids.car });
  let v = folders.view(1);
  assert.ok(v.folders[0].chatIds.includes(ids.hs) && !v.folders[0].chatIds.includes(ids.car));
  assert.deepEqual(v.suggestions.map((x) => x.chatIds), [[ids.draft]], 'the rest stays pending');
  folders.suggest(1, 'add', { folderId: f.id, chatIds: [ids.car] });
  assert.equal(folders.view(1).suggestions.length, 1, 'the dismissed chat is not suggested again');
  // A chat added to the folder some other way drops out of the suggestion.
  folders.addChat(1, f.id, ids.draft);
  assert.equal(folders.view(1).suggestions.length, 0);
  s = folders.db.prepare('SELECT * FROM folder_suggestions WHERE id = ?').get(s.id);
  assert.throws(() => folders.decide(1, s.id, true, { chatId: 99999 }), /not found|not in this/);
});

/** Existing folders made straight in the DB: `areas` general areas and `orgs` organisation folders, each with one chat. */
function seedFolders (folders, ids, { areas = 0, orgs = 0, kind = true } = {}) {
  const chats = [ids.pa, ids.hs, ids.draft, ids.vinyl, ids.car, ids.mail];
  const made = [];
  for (let i = 0; i < areas + orgs; i++) {
    const k = i < areas ? 'area' : 'organisation';
    const id = folders.insertAuto(1, { title: `${k} ${i}`, emoji: '📁', kind: kind ? k : '' });
    folders.link(chats[i % chats.length], id, 0.9, 'auto');
    made.push(id);
  }
  return made;
}

const orgA = (ids) => ({ ref: 'new1', kind: 'organisation', title: 'Org A', emoji: '🏢', description: 'an organisation', chats: [{ id: ids.pa, score: 0.95 }, { id: ids.hs, score: 0.8 }, { id: ids.draft, score: 0.7 }, { id: ids.mail, score: 0.5 }] });

test(`no folder is made past ${TARGET_FOLDERS}, the owner's counted, nor asked about; the fullest are made first`, async () => {
  const org = (ref, title, ...c) => ({ ref, kind: 'organisation', title, emoji: '🏢', description: '', chats: c.map((id) => ({ id, score: 0.9 })) });
  const full = setup({ organise: (t, ids) => ({ folders: [orgA(ids)] }) });
  full.folders.create(1, { title: 'His own' });
  for (let i = 1; i < TARGET_FOLDERS; i++) full.folders.insertAuto(1, { title: `Area ${i}`, emoji: '📁', kind: 'area' });
  await full.folders.organise(1);
  assert.equal(full.folders.rows(1).length, TARGET_FOLDERS);
  assert.ok(!full.folders.view(1).suggestions.some((s) => s.kind === 'create'));
  const build = setup({ organise: () => ({ folders: [...more.map((id, i) => org(`new${i + 1}`, `Single ${i}`, id)), org('new99', 'Full', build.ids.pa, build.ids.hs, build.ids.draft)] }) });
  const more = Array.from({ length: TARGET_FOLDERS }, (_, i) => {
    const c = build.store.createChat({ sessionKey: `agent:main:t:more${i}`, title: `More ${i}`, userId: 1 });
    build.store.addMessage(c.id, { role: 'user', text: 'Question' });
    return c.id;
  });
  await build.folders.organise(1);
  assert.equal(build.folders.rows(1).length, TARGET_FOLDERS, 'a first build too');
  assert.ok(build.folders.rows(1).some((f) => f.title === 'Full'));
});

test('the model\'s kinds for existing folders are kept and shown to it', async () => {
  const { folders, ids, calls } = setup({ organise: () => ({ folders: [{ ref: 'f1', kind: 'organisation', title: 'area 0', emoji: '📁', description: '', chats: [] }] }) });
  seedFolders(folders, ids, { areas: 2, kind: false });
  await folders.organise(1);
  assert.match(calls[0].text, /^f1: 📁 area 0; chats/m, 'no kind shown before one is known');
  assert.equal(folders.view(1).folders.find((f) => f.id === 1).kind, 'organisation');
  await folders.organise(1);
  assert.match(calls.filter((c) => c.opts.purpose === 'organise')[1].text, /^f1: 📁 area 0 \[organisation\]; chats/m, 'the kind goes back to the model');
});

test('a folder the owner deleted never comes back: not by its title, not as its chats under another name, not even as a suggestion', async () => {
  let answer;
  const { folders, ids } = setup({ organise: () => answer });
  const [gone] = seedFolders(folders, ids, { orgs: 1 });
  for (const c of [ids.pa, ids.hs, ids.draft]) folders.link(c, gone, 0.9, 'auto');
  folders.update(1, gone, { title: 'Greg deal' });
  folders.remove(1, gone);
  const chats = [{ id: ids.pa, score: 0.9 }, { id: ids.hs, score: 0.9 }, { id: ids.draft, score: 0.9 }];
  for (const title of ['Greg deal', 'GREG DEAL', 'Greg partnership']) {
    answer = { folders: [{ ref: 'new1', kind: 'organisation', title, emoji: '🤝', description: '', chats }] };
    await folders.organise(1);
    answer.folders[0].chats = chats.slice(0, 2).map((c) => ({ ...c, score: 0.5 })); // too few to make: would be a suggestion
    await folders.organise(1);
  }
  const v = folders.view(1);
  assert.deepEqual(v.folders, [], 'nothing recreated');
  assert.ok(!v.suggestions.some((s) => s.kind === 'create'), 'nor suggested');
  // Other chats under another name are a new folder.
  answer = { folders: [{ ...orgA(ids), chats: [{ id: ids.vinyl, score: 0.9 }, { id: ids.car, score: 0.9 }, { id: ids.mail, score: 0.9 }] }] };
  await folders.organise(1);
  assert.deepEqual(folders.view(1).folders.map((f) => f.title), ['Org A']);
});

test('the organiser is told how few folders he wants and to give each chat one', () => {
  assert.match(ORGANISE_SYSTEM, new RegExp(`at most ${TARGET_FOLDERS} in all`));
  assert.match(ORGANISE_SYSTEM, /Put each chat in ONE folder/);
  // Re-listing every filed chat made the answer ~30k tokens: past undici's 5-minute header timeout, so Sonnet failed.
  assert.match(ORGANISE_SYSTEM, /for an existing folder list ONLY chats that are in no folder yet/);
  const r = parseOrganise(JSON.stringify({ folders: [
    { ref: 'new1', kind: 'organisation', title: 'A', emoji: '😀', description: '', chats: [] },
    { ref: 'new2', kind: 'bogus', title: 'B', emoji: '😀', description: '', chats: [] },
  ] }), { chatIds: [], refs: new Set() });
  assert.deepEqual(r.folders.map((f) => f.kind), ['organisation', '']);
});

test(`at most ${ASKS_PER_WEEK} questions a week; what he searches for himself is not counted`, () => {
  const { folders, ids } = setup({});
  const f = folders.create(1, { title: 'Folder X' }).id;
  const all = [ids.pa, ids.hs, ids.draft, ids.vinyl, ids.car];
  assert.ok(folders.suggest(1, 'add', { folderId: f, chatIds: [ids.mail], source: 'similar', score: 0.8 }));
  const asked = all.filter((id) => folders.suggest(1, 'add', { folderId: f, chatIds: [id], source: 'review', score: 0.85 }));
  assert.equal(asked.length, ASKS_PER_WEEK);
  folders.decide(1, folders.pendingAdds(1).at(-1).s.id, false);
  assert.ok(!folders.suggest(1, 'add', { folderId: f, chatIds: [ids.car], source: 'review', score: 0.85 }), 'answering one does not bring the next');
  folders.db.prepare('UPDATE folder_suggestions SET created_at = created_at - 8 * 86400').run();
  assert.ok(folders.suggest(1, 'add', { folderId: f, chatIds: [ids.car], source: 'review', score: 0.85 }), 'a week later it may ask again');
  folders.addChat(1, f, ids.car);
  assert.ok(!folders.pendingAdds(1).some((x) => x.p.chatIds.includes(ids.car)), 'he filed it himself: the question goes');
});

test('the tidy answer: every folder once, his never, not more than asked for', () => {
  const refs = new Set(['f1', 'f2', 'f3', 'f4']);
  const f = (keep, merge = [], title = '') => ({ keep, merge, title, emoji: '🗂️', description: '' });
  const r = parseTidy(JSON.stringify({ folders: [f('f1', ['f2', 'f9', 'f1'], 'Работа'), f('f3', ['f2', 'f1']), f('f9')] }), refs, 3);
  assert.deepEqual(r.map((g) => [g.keep, g.merge, g.title]), [['f1', ['f2'], ''], ['f3', [], ''], ['f4', [], '']], 'one left out is kept, a folder goes one way only, a title that is not English is not used');
  assert.throws(() => parseTidy(JSON.stringify({ folders: [f('f1')] }), refs, 3), /4 folders would stay, 3 asked for/);
});

test('a tidy never merges, renames or deletes his folders, whatever the model says, and asks again when too many stay', async () => {
  let round = 0;
  const { folders, ids, calls } = setup({ tidy: () => (++round === 1 ? { folders: [] } : { folders: [{ keep: 'f2', merge: ['f1', 'f3', 'f4', 'f5', 'f6', 'f7', 'f8', 'f9', 'f10'], title: 'All', emoji: '🗂️', description: '' }] }), pick: { chats: [] } });
  folders.create(1, { title: 'His', chatIds: [ids.pa] }); // f1
  for (let i = 2; i <= 10; i++) folders.insertAuto(1, { title: `Topic ${i}`, emoji: '📁', kind: 'area' });
  folders.update(1, 3, { title: 'Named by him' }); // f3
  folders.link(ids.hs, 3, 0.7, 'auto'); folders.link(ids.hs, 4, 0.9, 'auto');
  const plan = await folders.planTidy(1);
  const asked = calls.filter((c) => c.opts.purpose === 'tidy');
  assert.equal(asked.length, 2, 'all eight of Suslik\'s would stay: asked once more');
  assert.match(asked[0].text, /f1: 🎈|f1: 📁 His[^\n]*\[his\]/);
  folders.applyTidy(1, plan);
  assert.deepEqual(folders.rows(1).map((f) => f.title), ['His', 'All', 'Named by him']);
  assert.deepEqual(folders.foldersOf(ids.hs).map((f) => f.title), ['All'], 'no pick: the clearer of its two');
  assert.equal(await folders.planTidy(1), null, 'nothing left to tidy');
});

test('undoing a tidy leaves what he changed since', async () => {
  const { folders, ids } = setup({ pick: { chats: [] } });
  const [a, b] = seedFolders(folders, ids, { areas: 2 });
  folders.link(ids.car, a, 0.9, 'auto'); folders.link(ids.car, b, 0.7, 'auto');
  folders.link(ids.vinyl, a, 0.7, 'auto'); folders.link(ids.vinyl, b, 0.9, 'auto');
  const ch = folders.applyTidy(1, await folders.planTidy(1));
  assert.deepEqual([folders.foldersOf(ids.car), folders.foldersOf(ids.vinyl)].map((l) => l.map((f) => f.id)), [[a], [b]]);
  folders.addChat(1, b, ids.car); // he puts it there himself
  folders.removeChat(1, b, ids.car); // and takes it out
  folders.undoTidy(1, ch);
  assert.deepEqual([folders.foldersOf(ids.car), folders.foldersOf(ids.vinyl)].map((l) => l.map((f) => f.id)), [[a], [a, b]], 'the one he touched stays as he left it');
});

test('suslik-admin folders organise: a re-sort started by hand on the internal port, then the folders listed', async () => {
  let release;
  const { folders, ids } = setup({});
  // The model's answer is held until the test lets it go.
  folders.ask = async (s, t, schema, opts) => opts.purpose !== 'organise' ? '{"chats":[]}' : JSON.stringify(await new Promise((r) => { release = () => r({ folders: [orgA(ids)] }); }));
  const auth = { user: (id) => (id === 1 ? { id: 1 } : null) };
  const app = buildInternalServer({ auth, bridge: null, folders });
  const r = await app.inject({ method: 'POST', url: '/internal/folders/1/organise' });
  assert.equal(r.statusCode, 200);
  assert.equal(r.json().building, true);
  assert.equal((await app.inject({ method: 'GET', url: '/internal/folders/1' })).json().building, true);
  while (!release) await new Promise((res) => setImmediate(res));
  release();
  await folders.queue.idle;
  const v = (await app.inject({ method: 'GET', url: '/internal/folders/1' })).json();
  assert.equal(v.building, false);
  assert.deepEqual(v.folders.map((f) => [f.title, f.kind]), [['Org A', 'organisation']]);
  assert.equal((await app.inject({ method: 'POST', url: '/internal/folders/9/organise' })).statusCode, 404);
  assert.equal((await buildInternalServer({ auth, bridge: null }).inject({ method: 'GET', url: '/internal/folders/1' })).statusCode, 501);
});

test('a new organisation folder that is a live folder under a longer or shorter name is that folder, not a second one', async () => {
  // Live, 2026-11-19: with "Lumen business" there, the model also made "Lumen".
  const chats = (ids) => [{ id: ids.vinyl, score: 0.9 }, { id: ids.car, score: 0.9 }, { id: ids.mail, score: 0.8 }];
  const { folders, ids } = setup({ organise: (t, ids) => ({ folders: [
    { ref: 'f1', kind: 'area', title: 'Lumen business', emoji: '💼', description: '', chats: [] },
    { ref: 'new1', kind: 'organisation', title: 'Lumen', emoji: '🎬', description: '', chats: chats(ids) },
    { ref: 'new2', kind: 'area', title: 'Personal', emoji: '🎲', description: '', chats: chats(ids) },
    { ref: 'new3', kind: 'area', title: 'PERSONAL LIFE', emoji: '🎲', description: '', chats: [{ id: ids.pa, score: 0.9 }] },
  ] }) });
  const biz = folders.insertAuto(1, { title: 'Lumen business', emoji: '💼', kind: 'area' });
  const mine = folders.insertAuto(1, { title: 'Personal life', emoji: '🎲', kind: 'area' });
  await folders.organise(1);
  const v = folders.view(1);
  assert.deepEqual(v.folders.map((f) => f.id), [biz, mine], 'no "Lumen" beside "Lumen business"; "Personal" is not made: its chats have their folder');
  assert.deepEqual(folders.members(mine), [ids.pa], 'the same name in other letter case is the live folder');
  const b = v.folders.find((f) => f.id === biz);
  assert.deepEqual(b.chatIds.sort(), [ids.vinyl, ids.car, ids.mail].sort(), 'its chats go into the live folder');
  assert.equal(b.kind, 'organisation');
  assert.ok(sameName('Lumen', 'Lumen business') && sameName('Harbor Foundation', 'harbor foundation board'));
  assert.ok(!sameName('Org A', 'Folder A') && !sameName('AI', 'AI tools') && !sameName('Lumen business', 'Northwind business') && !sameName('', 'x'));
});

/** A fetch answering with these server-sent events, cut into awkward pieces (mid-line, CRLF), and the bodies it got. */
function sseFetch (events, { status = 200, crlf = false } = {}) {
  const sent = [];
  const fetchImpl = async (url, init) => {
    sent.push(JSON.parse(init.body));
    if (status !== 200) return new Response(JSON.stringify({ error: { type: 'overloaded_error', message: 'busy' } }), { status });
    let text = events.map((e) => `event: ${e.type}\ndata: ${JSON.stringify(e)}\n\n`).join('');
    if (crlf) text = text.replace(/\n/g, '\r\n');
    const bytes = new TextEncoder().encode(text);
    return new Response(new ReadableStream({
      start (c) { for (let i = 0; i < bytes.length; i += 7) c.enqueue(bytes.slice(i, i + 7)); c.close(); },
    }), { status: 200, headers: { 'content-type': 'text/event-stream' } });
  };
  return { fetchImpl, sent };
}

const answerEvents = (json, { stop = 'end_turn', end = true } = {}) => [
  { type: 'message_start', message: { usage: { input_tokens: 25000, output_tokens: 1 } } },
  { type: 'content_block_start', index: 0, content_block: { type: 'thinking', thinking: '' } },
  { type: 'content_block_delta', index: 0, delta: { type: 'thinking_delta', thinking: 'not part of the answer' } },
  { type: 'content_block_stop', index: 0 },
  { type: 'ping' },
  { type: 'content_block_start', index: 1, content_block: { type: 'text', text: '' } },
  ...[...JSON.stringify(json).matchAll(/.{1,9}/gs)].map(([t]) => ({ type: 'content_block_delta', index: 1, delta: { type: 'text_delta', text: t } })),
  { type: 'content_block_stop', index: 1 },
  { type: 'message_delta', delta: { stop_reason: stop }, usage: { output_tokens: 22528 } },
  ...(end ? [{ type: 'message_stop' }] : []),
];

test('the re-sort is streamed (no 5-minute wait for headers): the answer text is put together, thinking left out', async () => {
  for (const crlf of [false, true]) {
    const { fetchImpl, sent } = sseFetch(answerEvents({ a: 'Калина ✓', n: [1, 2] }), { crlf });
    const r = await postAnthropicStream(fetchImpl, 'https://api.anthropic.com/v1/messages', {}, { model: 'm', max_tokens: 10 });
    assert.equal(sent[0].stream, true, 'asked for a stream');
    assert.deepEqual(JSON.parse(r.content.map((b) => b.text).join('')), { a: 'Калина ✓', n: [1, 2] });
    assert.equal(r.usage.input_tokens, 25000);
    assert.equal(r.usage.output_tokens, 22528);
    assert.equal(r.stop_reason, 'end_turn');
  }
  await assert.rejects(postAnthropicStream(sseFetch(answerEvents({}, { end: false })).fetchImpl, 'u', {}, {}), /cut off/);
  await assert.rejects(postAnthropicStream(sseFetch([{ type: 'message_start', message: {} }, { type: 'error', error: { type: 'overloaded_error', message: 'Overloaded' } }]).fetchImpl, 'u', {}, {}), (e) => /Overloaded/.test(e.message) && e.retryable);
  await assert.rejects(postAnthropicStream(sseFetch([], { status: 529 }).fetchImpl, 'u', {}, {}), (e) => e.status === 529 && e.retryable);
  // The folders' own model call goes this way, and an answer cut at max_tokens is refused rather than half-applied.
  const store = new Store(openDb(':memory:'));
  const ok = sseFetch(answerEvents({ titles: [] }));
  const f = new Folders({ store, fetch: ok.fetchImpl, config: { ai: { anthropicKey: 'k', namingModel: 'haiku', foldersModel: 'sonnet' } } });
  assert.equal(await f.askModel('sys', 'text', {}, { maxTokens: 32000, big: true, purpose: 'organise', userId: 1 }), '{"titles":[]}');
  assert.equal(ok.sent[0].model, 'sonnet');
  assert.equal(ok.sent[0].stream, true);
  const cut = sseFetch(answerEvents({ titles: [] }, { stop: 'max_tokens' }));
  const g = new Folders({ store, fetch: cut.fetchImpl, config: { ai: { anthropicKey: 'k', namingModel: 'haiku' } } });
  await assert.rejects(g.askModel('sys', 'text', {}, { purpose: 'organise', userId: 1 }), /max_tokens/);
});
