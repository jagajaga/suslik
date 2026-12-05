// SPDX-License-Identifier: AGPL-3.0-only
import { test } from 'node:test';
import assert from 'node:assert/strict';
import { openDb, Store } from '../src/db.js';
import { Folders, parseOrganise, sameName, AUTO_SCORE, MAX_AREAS, SOFT_MAX_FOLDERS, ORGANISE_SYSTEM } from '../src/folders.js';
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
const age = (folders) => folders.db.prepare('UPDATE folders SET created_at = created_at - 8 * 86400').run();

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

test('the first build makes the folders, multi-label, only the owner\'s chats, maybes go to the review', async () => {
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
  assert.deepEqual(by['Folder A'].sort(), [ids.pa, ids.hs, ids.draft].sort());
  assert.ok(by['Folder B'].includes(ids.draft) && by['Folder A'].includes(ids.draft), 'a chat can be in two folders');
  assert.deepEqual(by['Mail'], [ids.mail], 'an unknown chat id from the model is dropped');
  assert.ok(!by['Shopping'].includes(ids.car), `below ${AUTO_SCORE} is not filed`);
  const review = calls.find((c) => c.opts.purpose === 'review');
  assert.ok(review && review.text.includes('Car stereo update') && review.text.includes('Project A chat'), 'the maybes go to the review');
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
      ], merge: [] };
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

test('a later new topic: 3 sure chats make a folder by itself, fewer become a suggestion; dismissed ones never come back', async () => {
  let round = 0;
  const { folders, ids } = setup({
    organise: (t, ids) => {
      round++;
      if (round === 1) return firstBuild(ids);
      return { folders: [
        { ref: 'new1', title: 'Cars', emoji: '🚗', description: '', chats: [{ id: ids.car, score: 0.9 }, { id: ids.vinyl, score: 0.7 }] },
        { ref: 'new2', title: 'Tech', emoji: '💻', description: '', chats: [{ id: ids.hs, score: 0.9 }, { id: ids.pa, score: 0.9 }, { id: ids.mail, score: 0.8 }] },
      ], merge: [{ from: 'f2', into: 'f1' }] };
    },
  });
  await folders.organise(1);
  age(folders);
  await folders.organise(1);
  let v = folders.view(1);
  assert.ok(v.folders.some((f) => f.title === 'Tech'), '3 sure chats: created');
  assert.ok(!v.folders.some((f) => f.title === 'Cars'));
  const create = v.suggestions.find((s) => s.kind === 'create' && s.title === 'Cars');
  const merge = v.suggestions.find((s) => s.kind === 'merge');
  assert.ok(create && merge);
  folders.decide(1, create.id, false);
  await folders.organise(1);
  v = folders.view(1);
  assert.ok(!v.suggestions.some((s) => s.kind === 'create' && s.title === 'Cars'), 'a dismissed suggestion is not repeated');
  folders.decide(1, merge.id, true);
  v = folders.view(1);
  assert.ok(!v.folders.some((f) => f.id === merge.fromId), 'merge removes the merged folder');
  assert.ok(v.folders.find((f) => f.id === merge.intoId).chatIds.includes(ids.draft));
});

test('a new chat is filed into existing folders by score', async () => {
  const { folders, store, ids } = setup({
    organise: (t, ids) => firstBuild(ids),
    assign: (t) => ({ folders: [{ ref: t.match(/f(\d+): 🧮/) ? `f${t.match(/f(\d+): 🧮/)[1]}` : 'x', score: 0.8 }, { ref: `f${t.match(/f(\d+): 💰/)[1]}`, score: 0.5 }] }),
    review: (t) => ({ chats: t.includes('Dex questions') ? [{ id: Number(t.match(/#(\d+) \[app\] Dex questions/)[1]), ref: refOf(t, '💰'), confidence: 0.8, why: 'Dex is a money question' }] : [] }),
  });
  await folders.organise(1);
  const c = store.createChat({ sessionKey: 'agent:main:t:new', title: 'Dex questions', userId: 1 });
  store.addMessage(c.id, { role: 'user', text: 'Questions about Dex' });
  store.addMessage(c.id, { role: 'assistant', text: 'Here' });
  await folders.assign(c.id);
  const v = folders.view(1);
  assert.ok(v.folders.find((f) => f.emoji === '🧮').chatIds.includes(c.id));
  assert.ok(!v.folders.find((f) => f.emoji === '💰').chatIds.includes(c.id));
  assert.ok(v.suggestions.some((s) => s.kind === 'add' && s.chatIds.includes(c.id)));
  void ids;
});

test('the model answer is validated: junk refs, empty titles and bad scores go', () => {
  const r = parseOrganise(JSON.stringify({ folders: [
    { ref: 'f9', title: 'X', emoji: '😀', description: '', chats: [{ id: 1, score: 0.9 }] },
    { ref: 'new1', title: '  "Work" 💼 ', emoji: 'not emoji', description: '', chats: [{ id: 1, score: 0.9 }, { id: 2, score: 0.1 }, { id: 3, score: 'x' }] },
    { ref: 'new1', title: 'Dup', emoji: '😀', description: '', chats: [] },
    { ref: 'new2', title: '', emoji: '😀', description: '', chats: [{ id: 1, score: 1 }] },
  ], merge: [{ from: 'f1', into: 'f1' }] }), { chatIds: [1, 2, 3], refs: new Set(['f1']) });
  assert.equal(r.folders.length, 1);
  assert.equal(r.folders[0].title, 'Work');
  assert.equal(r.folders[0].emoji, '📁');
  assert.deepEqual([...r.folders[0].chats.keys()], [1]);
  assert.deepEqual(r.merge, []);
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
  const ru = (ids) => ({ folders: [{ ref: 'new1', title: 'Почта', emoji: '📧', description: '', chats: [{ id: ids.mail, score: 0.9 }] }], merge: [] });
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

test('an organisation folder is never held back by how many folders there are', async () => {
  // The owner's case: 14 folders already (9 areas), the old total cap of 14 made the organisation folder impossible.
  const { folders, ids } = setup({
    organise: (t, ids) => ({ folders: [orgA(ids)], merge: [] }),
    review: (t, ids) => ({ chats: [{ id: ids.mail, ref: refOf(t, '🏢'), confidence: 0.8, why: 'Mail about Org A' }] }),
  });
  seedFolders(folders, ids, { areas: MAX_AREAS, orgs: 14 - MAX_AREAS });
  await folders.organise(1);
  const v = folders.view(1);
  const f = v.folders.find((x) => x.title === 'Org A');
  assert.ok(f, 'made by itself, past 14 folders');
  assert.equal(f.kind, 'organisation');
  assert.deepEqual(f.chatIds.sort(), [ids.pa, ids.hs, ids.draft].sort(), 'the sure chats go in; a chat can also stay in its area');
  assert.ok(v.suggestions.some((s) => s.kind === 'add' && s.folderId === f.id && s.chatIds.includes(ids.mail)), 'the maybe is a suggestion');
});

test('general areas stay few: one past MAX_AREAS waits as a suggestion, never dropped; accepting it makes it', async () => {
  const { folders, ids } = setup({ organise: (t, ids) => ({ folders: [
    { ref: 'new1', kind: 'area', title: 'Cars', emoji: '🚗', description: 'cars', chats: [{ id: ids.car, score: 0.9 }, { id: ids.vinyl, score: 0.8 }, { id: ids.mail, score: 0.7 }] },
  ], merge: [] }) });
  seedFolders(folders, ids, { areas: MAX_AREAS });
  await folders.organise(1);
  const v = folders.view(1);
  assert.ok(!v.folders.some((f) => f.title === 'Cars'), 'not made past the area bound');
  const s = v.suggestions.find((x) => x.kind === 'create' && x.title === 'Cars');
  assert.ok(s, 'held back means suggested');
  assert.equal(s.reason, 'areas');
  assert.match(s.text, /^New folder "🚗 Cars" with 3 chats/);
  folders.decide(1, s.id, true);
  const made = folders.view(1).folders.find((f) => f.title === 'Cars');
  assert.equal(made.kind, 'area');
  assert.deepEqual(made.chatIds.sort(), [ids.car, ids.vinyl, ids.mail].sort());
});

test('folders not yet classified count as areas, and the model\'s kinds for existing folders are kept', async () => {
  let round = 0;
  const cars = (ids, title) => ({ ref: 'new1', kind: 'area', title, emoji: '🚗', description: '', chats: [{ id: ids.car, score: 0.9 }, { id: ids.vinyl, score: 0.8 }, { id: ids.mail, score: 0.7 }] });
  const { folders, ids, calls } = setup({ organise: (t, ids) => (++round === 1
    ? { folders: [cars(ids, 'Cars')], merge: [] }
    : { folders: [{ ref: 'f1', kind: 'organisation', title: 'area 0', emoji: '📁', description: '', chats: [] }, cars(ids, 'Boats')], merge: [] }) });
  seedFolders(folders, ids, { areas: MAX_AREAS, kind: false });
  await folders.organise(1);
  assert.match(calls[0].text, /^f1: 📁 area 0; chats/m, 'no kind shown before one is known');
  let v = folders.view(1);
  assert.ok(!v.folders.some((f) => f.title === 'Cars'), `${MAX_AREAS} unclassified folders are ${MAX_AREAS} areas: no room`);
  assert.ok(v.suggestions.some((s) => s.kind === 'create' && s.title === 'Cars'));
  await folders.organise(1);
  v = folders.view(1);
  assert.equal(v.folders.find((f) => f.id === 1).kind, 'organisation', 'the model reclassified f1');
  assert.ok(v.folders.some((f) => f.title === 'Boats'), 'f1 is no area now, so there is room for one more');
  await folders.organise(1);
  assert.match(calls.filter((c) => c.opts.purpose === 'organise')[2].text, /^f1: 📁 area 0 \[organisation\]; chats/m, 'the kind goes back to the model');
});

test('past SOFT_MAX_FOLDERS an organisation folder is still made, and the least-used auto folder is offered for merging', async () => {
  const { folders, ids } = setup({ organise: (t, ids) => ({ folders: [orgA(ids)], merge: [] }) });
  const made = seedFolders(folders, ids, { areas: 6, orgs: SOFT_MAX_FOLDERS - 6 });
  // Every seeded folder has one chat; give all but two of them a second one, so those two are the least used.
  const [least, owners] = [made[3], made[4]];
  for (const id of made) if (id !== least && id !== owners) folders.link(ids.car, id, 0.9, 'auto');
  folders.update(1, owners, { title: 'His own' }); // the owner named it: never offered
  const leastChat = folders.members(least)[0];
  const partner = made.find((id) => id !== least && folders.members(id).includes(leastChat));
  age(folders);
  await folders.organise(1);
  const v = folders.view(1);
  assert.equal(v.folders.length, SOFT_MAX_FOLDERS + 1);
  assert.ok(v.folders.some((f) => f.title === 'Org A'), 'made anyway');
  const merges = v.suggestions.filter((s) => s.kind === 'merge');
  assert.equal(merges.length, 1, 'one over the bound: one merge offered');
  assert.equal(merges[0].fromId, least, 'the least-used auto folder');
  assert.equal(merges[0].intoId, partner, 'into a folder that shares its chats');
  assert.equal(merges[0].reason, 'too-many');
  // Dismissed: offered no more, and the next least-used one is offered instead.
  folders.decide(1, merges[0].id, false);
  await folders.organise(1);
  const next = folders.view(1).suggestions.filter((s) => s.kind === 'merge');
  assert.equal(next.length, 1);
  assert.notEqual(next[0].fromId, least);
  assert.notEqual(next[0].fromId, owners, 'never the owner\'s folder');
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
    answer = { folders: [{ ref: 'new1', kind: 'organisation', title, emoji: '🤝', description: '', chats }], merge: [] };
    await folders.organise(1);
    answer.folders[0].chats = chats.slice(0, 2).map((c) => ({ ...c, score: 0.5 })); // too few to make: would be a suggestion
    await folders.organise(1);
  }
  const v = folders.view(1);
  assert.deepEqual(v.folders, [], 'nothing recreated');
  assert.ok(!v.suggestions.some((s) => s.kind === 'create'), 'nor suggested');
  // Other chats under another name are a new folder.
  answer = { folders: [{ ...orgA(ids), chats: [{ id: ids.vinyl, score: 0.9 }, { id: ids.car, score: 0.9 }, { id: ids.mail, score: 0.9 }] }], merge: [] };
  await folders.organise(1);
  assert.deepEqual(folders.view(1).folders.map((f) => f.title), ['Org A']);
});

test('the model never offers to merge away the owner\'s folder, one made this week, or an organisation into an area', async () => {
  const { folders, ids } = setup({ organise: () => ({ folders: [{ ref: 'f2', kind: 'area', title: 'x', emoji: '📁', description: '', chats: [] }],
    merge: [{ from: 'f1', into: 'f2' }, { from: 'f3', into: 'f2' }, { from: 'f4', into: 'f2' }, { from: 'f5', into: 'f2' }, { from: 'f6', into: 'f2' }, { from: 'f6', into: 'f7' }] }) });
  folders.create(1, { title: 'Science & ideas', chatIds: [ids.pa] }); // f1: his
  seedFolders(folders, ids, { areas: 4, orgs: 2 }); // f2..f5 areas, f6 f7 organisations
  folders.update(1, 3, { title: 'Named by him' }); // f3: named by him
  // Each folder that may go holds the same chats as the one it would go into (a merge needs that).
  for (const [from, into] of [[1, 2], [3, 2], [4, 2], [5, 2], [6, 2], [6, 7]]) for (const c of folders.members(from)) folders.link(c, into, 0.9, 'auto');
  await folders.organise(1);
  assert.deepEqual(folders.view(1).suggestions.filter((s) => s.kind === 'merge'), [], 'all made this week (live: an organisation folder offered into an area a day after)');
  age(folders);
  await folders.organise(1);
  assert.deepEqual(folders.view(1).suggestions.filter((s) => s.kind === 'merge').map((s) => [s.fromId, s.intoId]), [[4, 2], [5, 2], [6, 7]],
    'not his, not the organisation f6 into the area f2; an organisation into an organisation is fine');
});

test('the organiser is told organisations have no limit and need their own folder, and must give each folder a kind', () => {
  assert.doesNotMatch(ORGANISE_SYSTEM, /up to \d+ folders|\d+ folders in total/i, 'no total cap in the prompt: the model obeyed it');
  assert.match(ORGANISE_SYSTEM, /no limit/);
  assert.match(ORGANISE_SYSTEM, /even when a general or topic folder already covers/);
  assert.match(ORGANISE_SYSTEM, /kind "area"/);
  assert.match(ORGANISE_SYSTEM, /kind "organisation"/);
  // Re-listing every filed chat made the answer ~30k tokens: past undici's 5-minute header timeout, so Sonnet failed.
  assert.match(ORGANISE_SYSTEM, /for an existing folder list ONLY chats that are not in it yet/);
  assert.match(ORGANISE_SYSTEM, /an organisation's folder and a subject folder sharing many chats are not \(a chat in both is expected\), never suggest merging those/);
  const r = parseOrganise(JSON.stringify({ folders: [
    { ref: 'new1', kind: 'organisation', title: 'A', emoji: '😀', description: '', chats: [] },
    { ref: 'new2', kind: 'bogus', title: 'B', emoji: '😀', description: '', chats: [] },
  ], merge: [] }), { chatIds: [], refs: new Set() });
  assert.deepEqual(r.folders.map((f) => f.kind), ['organisation', '']);
});

test('suslik-admin folders organise: a re-sort started by hand on the internal port, then the folders listed', async () => {
  let release;
  const { folders, ids } = setup({});
  // The model's answer is held until the test lets it go.
  folders.ask = async (s, t, schema, opts) => opts.purpose !== 'organise' ? '{"chats":[]}' : JSON.stringify(await new Promise((r) => { release = () => r({ folders: [orgA(ids)], merge: [] }); }));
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
    { ref: 'new3', kind: 'area', title: 'PERSONAL LIFE', emoji: '🎲', description: '', chats: chats(ids) },
  ], merge: [] }) });
  const biz = folders.insertAuto(1, { title: 'Lumen business', emoji: '💼', kind: 'area' });
  const mine = folders.insertAuto(1, { title: 'Personal life', emoji: '🎲', kind: 'area' });
  await folders.organise(1);
  const v = folders.view(1);
  assert.deepEqual(v.folders.map((f) => f.id), [biz, mine, mine + 1], 'no "Lumen" beside "Lumen business"; an area is matched by its exact name only');
  assert.deepEqual(folders.members(mine).sort(), [ids.vinyl, ids.car, ids.mail].sort(), 'the same name in other letter case is the live folder');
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

test('past SOFT_MAX_FOLDERS a folder made this week is not the one offered for merging, even when least used', async () => {
  const { folders, ids } = setup({ organise: () => ({ folders: [{ ref: 'f1', kind: 'area', title: 'area 0', emoji: '📁', description: '', chats: [] }], merge: [] }) });
  const made = seedFolders(folders, ids, { areas: 4, orgs: SOFT_MAX_FOLDERS - 4 });
  for (const id of made) for (const c of [ids.car, ids.vinyl]) folders.link(c, id, 0.9, 'auto'); // 2+ chats each
  age(folders);
  const fresh = folders.insertAuto(1, { title: 'Fresh', emoji: '🆕', kind: 'organisation' });
  folders.link(ids.car, fresh, 0.9, 'auto');
  await folders.organise(1);
  const merges = folders.view(1).suggestions.filter((s) => s.kind === 'merge');
  assert.equal(merges.length, 1);
  assert.notEqual(merges[0].fromId, fresh, 'the least used (1 chat), but made this week');
});
