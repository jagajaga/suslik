// SPDX-License-Identifier: AGPL-3.0-only
// Memory ▸ Contours (src/contours.js; docs/CIRCLES.md §5, docs/API.md "Contours"): the owner's contours, the starter
// set, edits with the strictest-wins rules, floors, his answers to the review, quotable marks and statements, and
// defs.json that the host's labelling job reads. graph-tools is a stand-in. Invented names only.
import { test } from 'node:test';
import assert from 'node:assert/strict';
import crypto from 'node:crypto';
import fs from 'node:fs';
import os from 'node:os';
import path from 'node:path';
import { openDb, Store } from '../src/db.js';
import { Auth, totpAt, base32Decode } from '../src/auth.js';
import { Bridge } from '../src/bridge.js';
import { buildServer } from '../src/server.js';
import { loadConfig } from './test-config.js';
import { FakeOpenClaw } from './fake-openclaw.js';
import { Contours, WORDS, duration, money } from '../src/contours.js';

const SECRET = Buffer.from('12345678901234567890');
const sha = (s) => crypto.createHash('sha256').update(s).digest('hex');

const STATUS = {
  updated: 1795620000, total: 1200,
  sources: { chats: { label: 'Chats', episodes: 200, edges: 800, chars: 90000 }, groups: { label: 'Group chats', episodes: 50, edges: 150, chars: 40000 } },
  everything: { items: 1200, usd: 0.12, seconds: 900 },
  cost: { usd: 0.03, today: 0.01, day_cap: 2, model: 'claude-haiku-5-5' },
};

function circlesDir ({ status = STATUS, proposals = null, floors = null } = {}) {
  const d = fs.mkdtempSync(path.join(os.tmpdir(), 'circles-'));
  fs.mkdirSync(path.join(d, 'labels'));
  if (status) fs.writeFileSync(path.join(d, 'labels', 'status.json'), JSON.stringify(status));
  if (proposals) fs.writeFileSync(path.join(d, 'labels', 'proposals.json'), JSON.stringify(proposals));
  if (floors) fs.writeFileSync(path.join(d, 'labels', 'floors.json'), JSON.stringify(floors));
  fs.writeFileSync(path.join(d, 'bearer'), 'tok\n');
  return d;
}

/** graph-tools's /circles routes, in memory. */
function fakeTools (state = {}) {
  const calls = [];
  const fetchImpl = async (url, init) => {
    const u = new URL(url);
    calls.push({ path: u.pathname + u.search, auth: init.headers.authorization, body: init.body ? JSON.parse(init.body) : null });
    if (state.down) throw new Error('connection refused');
    const json = (status, body) => ({ status, ok: status < 400, json: async () => body });
    if (u.pathname === '/circles/summary') return json(200, state.summary || { contours: {}, unsorted: { items: 0, queue: 0 }, labelled: 0 });
    if (u.pathname.startsWith('/circles/review/')) return json(200, { items: state.items || [], more: false });
    if (u.pathname.startsWith('/circles/search/')) return json(200, { items: state.items || [], more: false });
    if (u.pathname === '/circles/check') return json(200, { names_someone: /Mira/.test(JSON.parse(init.body).text) });
    if (u.pathname === '/circles/resolve') {
      const items = {};
      for (const r of JSON.parse(init.body).items) items[r.ref] = state.resolve?.[r.ref] || { current: false };
      return json(200, { items });
    }
    return json(404, { error: 'not found' });
  };
  return { fetchImpl, calls };
}

function make (opts = {}, tools = fakeTools()) {
  const dir = opts.dir || circlesDir(opts);
  const c = new Contours({ dir, graphTools: 'http://graph-tools:8000', bearerFile: path.join(dir, 'bearer'), keyring: opts.keyring, fetchImpl: tools.fetchImpl });
  return { c, dir, tools, defs: () => JSON.parse(fs.readFileSync(path.join(dir, 'defs', 'defs.json'), 'utf8')) };
}

async function seeded (tools = fakeTools(), opts = {}) {
  const t = make(opts, tools);
  await t.c.create({ contours: [
    { name: 'Hobbies', description: 'Pastimes and sport.', quotable_ok: true },
    { name: 'Errands', description: 'Chores and shopping.' },
    { name: 'Clinic', description: 'Health.', never_out: true },
  ] }, 'app:test');
  const [h, e, k] = t.c.live();
  return { ...t, h, e, k };
}

test('the first run: start with the estimate, ask, proposing, the proposal', async () => {
  const t = make();
  let p = await t.c.page();
  assert.equal(p.state, 'start');
  assert.equal(p.action.id, 'propose');
  assert.match(p.estimate.text, /1,200 items/);
  assert.equal(p.words.save, WORDS.save);
  // every key the apps read (suslik-android ContoursScreensGuardTest, suslik-mac ContourWords.keys)
  for (const k of ['review', 'search', 'neverOut', 'quotableOk', 'addStatement', 'edit', 'contours', 'confirm', 'add', 'byFloor', 'byModel', 'byOwner', 'statement', 'needsServer']) assert.ok(p.words[k], k);
  p = await t.c.ask('app:test');
  assert.equal(p.state, 'proposing');
  assert.equal(t.defs().wants.propose, 1);
  fs.writeFileSync(path.join(t.dir, 'labels', 'proposals.json'), JSON.stringify({ seq: 1, made: 1795620000, error: null,
    contours: [{ name: 'Hobbies', description: 'Pastimes.', never_out: { on: false, reason: 'Everyday.' }, quotable_ok: { on: true, reason: 'Harmless.' } }] }));
  assert.equal((await t.c.page()).state, 'proposal');
  const pr = t.c.proposals();
  assert.equal(pr.state, 'ready');
  assert.deepEqual(pr.contours[0].quotable_ok, { on: true, reason: 'Harmless.' });
});

test('saving contours publishes defs with random ids, ranks and the chain head', async () => {
  const t = await seeded();
  const d = t.defs();
  assert.equal(d.contours.length, 3);
  for (const c of d.contours) assert.match(c.id, /^ct_[a-z2-7]{8}$/);
  assert.deepEqual(d.contours.map((c) => c.rank), [0, 1, 2]);
  assert.deepEqual(d.contours.map((c) => c.origin), ['proposal', 'proposal', 'proposal']);
  assert.equal(d.seq, 1);
  assert.match(d.head, /^[0-9a-f]{64}$/);
  await assert.rejects(t.c.create({ contours: [{ name: 'hobbies' }] }, 'x'), /one name/);
  await t.c.create({ contours: [{ name: 'Travel' }] }, 'x');
  assert.equal(t.defs().contours.at(-1).origin, 'add', 'a later contour queues every item');
});

test('automatic parts (labels/parts.json) are added once each, flags off, origin auto; his changes stand', async () => {
  const t = make();
  const parts = (list) => fs.writeFileSync(path.join(t.dir, 'labels', 'parts.json'), JSON.stringify({ v: 1, parts: list }));
  parts([
    { id: 'ct_tennisaaaaaa', name: 'Tennis', description: 'Matches, practice and the club.', kind: 'interests', facts: 40 },
    { id: 'ct_budgetsaaaaa', name: 'Company budgets', description: 'Plans and approvals of spending.', kind: 'work', facts: 30 },
    { id: 'not-an-id', name: 'Odd', kind: 'work' },
    { id: 'ct_hiddenaaaaaa', name: 'Bad\u200bname', kind: 'work' },
    { id: 'ct_twiceaaaaaaa', name: 'tennis', kind: 'interests' },
    // no part reaches his circles without a kind: one with none, or one the registry does not have, is not added
    { id: 'ct_nokindaaaaaa', name: 'Weather', description: 'Rain and sun.' },
    { id: 'ct_oddkindaaaaa', name: 'Gardening', kind: 'hobby' },
  ]);
  let p = await t.c.page();
  assert.deepEqual(p.contours.map((c) => c.name), ['Tennis', 'Company budgets']);
  // the job put every fact in a part itself: no floors wait (none are set here) and nothing waits to be sorted, so
  // the page is ready, which is what his app needs to show the parts for his one Confirm on Circles
  assert.equal(p.state, 'ready');
  assert.equal(p.action, null);
  // each with the kind the job gave it, for his app to sign with the name in his one Confirm
  assert.deepEqual(p.contours.map((c) => c.kind), ['interests', 'work']);
  assert.deepEqual(t.defs().contours.map((c) => [c.id, c.origin, c.never_out, c.quotable_ok, c.separate_storage, c.version]), [
    ['ct_tennisaaaaaa', 'auto', false, false, false, 1], ['ct_budgetsaaaaa', 'auto', false, false, false, 1]]);
  const log = t.c.db.prepare('SELECT body FROM change').all().map((r) => r.body).join('\n');
  assert.ok(!log.includes('Matches'), 'descriptions are hashed in the log');
  // his rename and his delete stand: the job's file names them again, and nothing comes back or is added twice
  parts([
    { id: 'ct_tennisaaaaaa', name: 'Tennis', description: 'Matches, practice and the club.', kind: 'work' },
    { id: 'ct_budgetsaaaaa', name: 'Company budgets', description: 'Plans and approvals of spending.', kind: 'work' },
  ]);
  await t.c.patch('ct_tennisaaaaaa', { version: 1, name: 'My tennis' }, 'app:x');
  await t.c.remove('ct_budgetsaaaaa', 1, 'app:x');
  p = await t.c.page();
  assert.deepEqual(p.contours.map((c) => [c.name, c.kind]), [['My tennis', 'interests']], 'the kind it came with stays');
  assert.equal(t.defs().contours.length, 2);
  // a part he made himself has no kind here
  await t.c.create({ contours: [{ name: 'Travel' }] }, 'x');
  p = await t.c.page();
  assert.equal(p.contours.find((c) => c.name === 'Travel').kind, undefined);
  // never more than MAX_CONTOURS live parts
  parts(Array.from({ length: 40 }, (_, i) => ({ id: `ct_many${'abcdefghijklmnopqrstuvwxyz234567'[i % 32]}${'ab'[Math.floor(i / 32)]}aaaaaa`, name: `Topic ${i}`, kind: 'interests' })));
  p = await t.c.page();
  assert.equal(p.contours.length, 30);
});

test('the changes form a hash chain and the log holds no free text', async () => {
  const t = await seeded();
  await t.c.addStatement({ text: 'I swim on weekends.', contours: [t.h.id] }, 'x');
  const rows = t.c.db.prepare('SELECT * FROM change ORDER BY seq').all();
  let prev = '0'.repeat(64);
  for (const r of rows) {
    assert.equal(r.prev, prev);
    prev = r.hash;
  }
  const all = rows.map((r) => r.body).join('\n');
  assert.ok(!all.includes('swim') && !all.includes('Pastimes'), 'statements and descriptions are hashed in the log');
});

test('rename keeps the version; a new description raises it; a stale version is refused with the fresh contour', async () => {
  const t = await seeded();
  await t.c.patch(t.h.id, { version: 1, name: 'Pastimes' }, 'x');
  assert.equal(t.c.contour(t.h.id).version, 1);
  await t.c.patch(t.h.id, { version: 1, description: 'Sport and crafts.' }, 'x');
  assert.equal(t.c.contour(t.h.id).version, 2);
  await assert.rejects(t.c.patch(t.h.id, { version: 1, name: 'Old' }, 'x'), (e) => e.status === 409 && e.extra.contour.version === 2);
});

test('merge takes the strictest flags and voids the quotable marks of both', async () => {
  const t = await seeded();
  t.c.db.prepare('INSERT INTO mark (key, sha256, contours, at) VALUES (?, ?, ?, 1)').run('f1', 'x', JSON.stringify([t.h.id]));
  await t.c.merge({ from: t.k.id, into: t.h.id, versions: { [t.k.id]: 1, [t.h.id]: 1 } }, 'x');
  const d = t.defs();
  const h = d.contours.find((c) => c.id === t.h.id);
  const k = d.contours.find((c) => c.id === t.k.id);
  assert.equal(h.never_out, true);
  assert.equal(h.quotable_ok, false);
  assert.equal(k.deleted, true);
  assert.equal(k.merged_into, t.h.id);
  assert.deepEqual(d.marks, []);
});

test('split deletes the parent without a merge target, keeps never_out, never inherits quotable_ok', async () => {
  const t = await seeded();
  await t.c.split({ id: t.k.id, version: 1, into: [{ name: 'Dentist' }, { name: 'Gym' }] }, 'x');
  const d = t.defs();
  const parent = d.contours.find((c) => c.id === t.k.id);
  assert.equal(parent.deleted, true);
  assert.equal(parent.merged_into, null);
  const kids = d.contours.filter((c) => c.origin === 'split');
  assert.equal(kids.length, 2);
  assert.ok(kids.every((c) => c.never_out && !c.quotable_ok));
  await assert.rejects(t.c.split({ id: t.e.id, version: 1, into: [{ name: 'One' }] }, 'x'), /exactly two/);
  // a quotable contour's parts may not be quoted until he says so again
  await t.c.split({ id: t.h.id, version: 1, into: [{ name: 'Sport' }, { name: 'Crafts' }] }, 'x');
  assert.ok(t.defs().contours.filter((c) => ['Sport', 'Crafts'].includes(c.name)).every((c) => !c.quotable_ok && !c.never_out));
});

test('separate_storage (phase 5): set by the owner, published, kept by a merge with either and by a split', async () => {
  const t = await seeded(fakeTools(), { keyring: true });
  assert.equal(t.defs().contours.every((c) => c.separate_storage === false), true);
  await t.c.patch(t.k.id, { version: 1, separate_storage: true }, 'x');
  assert.equal(t.defs().contours.find((c) => c.id === t.k.id).separate_storage, true);
  const view = t.c.contourView(t.c.contour(t.k.id));
  assert.deepEqual(view.flags.map((f) => f.id), ['never_out', 'quotable_ok', 'separate_storage']);
  assert.ok(view.flags.every((f) => f.label && f.help));
  assert.match(view.flags[2].help, /Your notes are not covered/, 'the switch promises no more than it does');
  assert.ok(view.badges.includes(WORDS.separate_storage));
  await assert.rejects(t.c.patch(t.k.id, { version: 1, separate_storage: 'yes' }, 'x'), /true or false/);
  // a merge into a contour that was not kept apart keeps the merged one apart
  await t.c.merge({ from: t.k.id, into: t.e.id, versions: { [t.k.id]: 1, [t.e.id]: 1 } }, 'x');
  assert.equal(t.defs().contours.find((c) => c.id === t.e.id).separate_storage, true);
  await t.c.split({ id: t.e.id, version: 1, into: [{ name: 'Dentist' }, { name: 'Gym' }] }, 'x');
  assert.ok(t.defs().contours.filter((c) => c.origin === 'split').every((c) => c.separate_storage));
  await t.c.create({ contours: [{ name: 'Bank', separate_storage: true }] }, 'x');
  assert.equal(t.defs().contours.at(-1).separate_storage, true);
});

test('without the keyring no contour can be locked away, and the switch is not shown', async () => {
  const t = await seeded();
  const p = await t.c.page();
  for (const c of p.contours) assert.deepEqual(c.flags.map((f) => f.id), ['never_out', 'quotable_ok']);
  await assert.rejects(t.c.patch(t.k.id, { version: 1, separate_storage: true }, 'x'), /does not run the keyring/);
  await assert.rejects(t.c.create({ contours: [{ name: 'Bank', separate_storage: true }] }, 'x'), /does not run the keyring/);
  assert.ok(t.defs().contours.every((c) => !c.separate_storage) && t.c.live().length === 3);
  await t.c.patch(t.k.id, { version: 1, separate_storage: false, never_out: false }, 'x');   // an app may send it off
});

test('a contour locked away before the keyring was off shows its switch, and can only be turned off', async () => {
  const on = await seeded(fakeTools(), { keyring: true });
  await on.c.patch(on.k.id, { version: 1, separate_storage: true }, 'x');
  const t = make({ dir: on.dir });
  const flag = (id) => t.c.contourView(t.c.contour(id)).flags.find((f) => f.id === 'separate_storage');
  assert.equal(flag(on.k.id).on, true);
  assert.match(flag(on.k.id).help, /does not run the keyring/, 'nothing says it is encrypted');
  assert.ok(!t.c.contourView(t.c.contour(on.k.id)).badges.includes(WORDS.separate_storage), 'no badge says it is locked away');
  const said = async (c) => (await c.preview({ op: 'merge', id: on.k.id, into: on.e.id })).narrows.join(' ');
  assert.match(await said(on.c), /locked away under a key/);
  assert.match(await said(t.c), /nothing new is encrypted/);
  assert.doesNotMatch(await said(t.c), /locked away|may not read/);
  assert.equal(flag(on.e.id), undefined);
  await t.c.patch(on.k.id, { version: 1, separate_storage: true, rank: 5 }, 'x');            // as it is: not a new promise
  await t.c.patch(on.k.id, { version: 1, separate_storage: false }, 'x');
  assert.equal(flag(on.k.id), undefined);
  await assert.rejects(t.c.patch(on.k.id, { version: 1, separate_storage: true }, 'x'), /does not run the keyring/);
});

test('the instance says whether it runs the keyring (SUSLIK_KEYRING=on)', () => {
  assert.equal(loadConfig({ SUSLIK_KEYRING: 'on' }).circles.keyring, true);
  const of = (env) => Contours.from(loadConfig({ SUSLIK_CIRCLES_DIR: circlesDir(), ...env })).keyring;
  assert.deepEqual([of({ SUSLIK_KEYRING: 'on' }), of({})], [true, false]);
  for (const f of ['main.js', 'server.js']) {
    const src = fs.readFileSync(new URL(`../src/${f}`, import.meta.url), 'utf8');
    assert.match(src, /Contours\.from\(config, /);
    assert.doesNotMatch(src, /new Contours\(/, `${f} makes the contours from the settings, all of them`);
  }
  for (const v of [undefined, '', 'off', '1']) assert.equal(loadConfig(v === undefined ? {} : { SUSLIK_KEYRING: v }).circles.keyring, false);
});

test('a store made before phase 5 gains the separate_storage column', async () => {
  const dir = circlesDir();
  fs.mkdirSync(path.join(dir, 'core'));
  const { DatabaseSync } = await import('node:sqlite');
  const old = new DatabaseSync(path.join(dir, 'core', 'circles.db'));
  old.exec(`CREATE TABLE contour (id TEXT PRIMARY KEY, name TEXT NOT NULL, description TEXT NOT NULL DEFAULT '', rank INTEGER NOT NULL,
    never_out INTEGER NOT NULL DEFAULT 0, quotable_ok INTEGER NOT NULL DEFAULT 0, version INTEGER NOT NULL DEFAULT 1,
    created_seq INTEGER NOT NULL, origin TEXT NOT NULL, created_at INTEGER NOT NULL, updated_at INTEGER NOT NULL,
    deleted_at INTEGER, merged_into TEXT)`);
  old.prepare("INSERT INTO contour VALUES ('ct_aaaaaaaa', 'Old', '', 0, 0, 0, 1, 1, 'add', 1, 1, NULL, NULL)").run();
  old.close();
  const t = make({ dir, keyring: true });
  t.c.publish();
  assert.equal(t.defs().contours[0].separate_storage, false);
  await t.c.patch('ct_aaaaaaaa', { version: 1, separate_storage: true }, 'x');
  assert.equal(t.defs().contours[0].separate_storage, true);
});

test('delete marks the contour deleted (its carriers become unsorted in the job) and drops it from the list', async () => {
  const t = await seeded();
  await t.c.remove(t.e.id, 1, 'x');
  assert.equal(t.defs().contours.find((c) => c.id === t.e.id).deleted, true);
  assert.deepEqual(t.c.live().map((c) => c.name), ['Hobbies', 'Clinic']);
});

test('preview words the cost of an edit and what narrows', async () => {
  const tools = fakeTools({ summary: { contours: {}, unsorted: { items: 0, queue: 0 }, labelled: 100 } });
  const t = await seeded(tools);
  tools.fetchImpl.state = null;
  const summary = { contours: { [t.h.id]: { items: 600, queue: 3, floor: 0, model: 600, owner: 0 } }, unsorted: { items: 0, queue: 0 }, labelled: 100 };
  t.c.summaryCache = { at: Date.now(), body: summary };
  const p = await t.c.preview({ op: 'describe', id: t.h.id });
  assert.equal(p.items, 600);
  assert.equal(p.text, '600 items will be checked again; about 8 minutes, about $0.06.');
  const m = await t.c.preview({ op: 'merge', id: t.h.id, into: t.k.id });
  assert.equal(m.items, 0);
  assert.ok(m.narrows.some((n) => /never leaves/.test(n)));
  const a = await t.c.preview({ op: 'add' });
  assert.equal(a.items, 1200);
});

test('floors: every counted source must be confirmed; a deleted floor contour unconfirms its source', async () => {
  const t = await seeded();
  let p = await t.c.page();
  assert.equal(p.state, 'floors');
  assert.throws(() => t.c.setFloors({ floors: [{ source: 'nope', contours: [] }] }, 'x'), /Unknown source/);
  t.c.setFloors({ floors: [{ source: 'chats', contours: [] }, { source: 'groups', contours: [t.e.id] }] }, 'x');
  assert.deepEqual(t.defs().floors, { chats: [], groups: [t.e.id] });
  p = await t.c.page();
  assert.equal(p.state, 'labelling');
  await t.c.remove(t.e.id, 1, 'x');
  assert.equal((await t.c.page()).state, 'floors');
  const f = t.c.floors();
  assert.equal(f.sources.find((s) => s.id === 'groups').confirmed, false);
});

test('answers: right, move, also and quote record his labels; stale and refused come back', async () => {
  const tools = fakeTools();
  const t = await seeded(tools);
  const s1 = sha('Alex swims on Sundays');
  tools.fetchImpl.toString();
  const state = {
    'edge:f1': { current: true, contours: [t.h.id], model: [t.h.id, t.e.id], floor: [], quote: { ok: true, why: null } },
    'edge:f2': { current: true, contours: [t.e.id], model: [t.e.id], floor: [], quote: { ok: false, why: 'mentions_others' } },
    'episode:e1': { current: true, contours: [], model: [], floor: [], quote: { ok: false, why: 'not_fact' } },
  };
  const t2 = make({ dir: t.dir }, fakeTools({ resolve: state }));
  const out = await t2.c.answer({ items: [
    { ref: 'edge:f1', sha256: s1, do: 'right' },
    { ref: 'edge:f2', sha256: 'b', do: 'also', contour: t.h.id },
    { ref: 'edge:f9', sha256: 'c', do: 'move', contour: t.h.id },
    { ref: 'episode:e1', sha256: 'd', do: 'right' },
    { ref: 'edge:f2', sha256: 'b', do: 'quote' },
    { ref: 'edge:f1', sha256: s1, do: 'quote' },
  ] }, 'x');
  assert.equal(out.done, 3);
  assert.deepEqual(out.stale, ['edge:f9']);
  assert.deepEqual(out.refused.map((r) => r.why), ['Choose a part for it.', 'It is about someone else.']);
  const d = t2.defs();
  assert.deepEqual(d.overrides.find((o) => o.key === 'f1').contours, [t.h.id, t.e.id].sort());
  assert.deepEqual(d.overrides.find((o) => o.key === 'f2').contours, [t.e.id, t.h.id].sort());
  assert.deepEqual(d.marks, [{ key: 'f1', sha256: s1 }]);
  await assert.rejects(t2.c.answer({ items: [{ ref: 'edge:f1', sha256: s1, do: 'move', contour: 'ct_zzzzzzzz' }] }, 'x'), /one of yours/);
});

test('statements: about him only, at least one contour, kept out of the log', async () => {
  const t = await seeded();
  const s = await t.c.addStatement({ text: '  I swim   on weekends. ', contours: [t.h.id] }, 'x');
  assert.equal(s.statements[0].text, 'I swim on weekends.');
  assert.equal(s.statements[0].line, 'Hobbies');
  await assert.rejects(t.c.addStatement({ text: 'Mira and I swim.', contours: [t.h.id] }, 'x'), (e) => e.status === 400 && e.extra.code === 'names_someone');
  await assert.rejects(t.c.addStatement({ text: 'I run.', contours: [] }, 'x'), /at least one/);
  await assert.rejects(t.c.addStatement({ text: 'x'.repeat(281), contours: [t.h.id] }, 'x'), /longer than 280/);
  await assert.rejects(t.c.addStatement({ text: 'I run‮.', contours: [t.h.id] }, 'x'), /hidden character/);
  const id = s.statements[0].id;
  await t.c.patchStatement(id, { contours: [t.e.id] }, 'x');
  assert.equal(t.c.statements().statements[0].line, 'Errands');
  t.c.removeStatement(id, 'x');
  assert.equal(t.c.statements().statements.length, 0);
  assert.ok(!fs.readFileSync(path.join(t.dir, 'defs', 'defs.json'), 'utf8').includes('swim'), 'statements never reach defs');
});

test('graph-tools is asked with the bearer; when it is down the page still answers', async () => {
  const tools = fakeTools({ down: true });
  const t = await seeded(tools);
  t.c.setFloors({ floors: [{ source: 'chats', contours: [] }, { source: 'groups', contours: [] }] }, 'x');
  const p = await t.c.page();
  assert.equal(p.contours.length, 3);
  assert.equal(p.banner.tone, 'warning');
  assert.ok(tools.calls.every((c) => c.auth === 'Bearer tok'));
  await assert.rejects(t.c.review(t.h.id), (e) => e.status === 503);
});

test('the words', () => {
  assert.equal(duration(30), 'about a minute');
  assert.equal(duration(600), 'about 10 minutes');
  assert.equal(duration(7200), 'about 2 hours');
  assert.equal(money(0.004), 'less than a cent');
  assert.equal(money(1.234), '$1.23');
});

async function server (contours) {
  const config = loadConfig({ SUSLIK_PACE_MS: '0', SUSLIK_SECRET_KEY: crypto.randomBytes(32).toString('hex') });
  const db = openDb(':memory:');
  const store = new Store(db);
  const auth = new Auth({ db, config });
  auth.setPassword('owner password 123');
  auth.setTotpSecret(SECRET);
  const bridge = new Bridge({ store, oc: new FakeOpenClaw(), config });
  const app = buildServer({ config, auth, bridge, store, contours });
  const login = async (payload) => {
    const r = await app.inject({ method: 'POST', url: '/api/v1/auth/login', payload });
    assert.equal(r.statusCode, 200, r.body);
    return { authorization: `Bearer ${r.json().token}` };
  };
  const owner = await login({ password: 'owner password 123', totp: totpAt(SECRET, Math.floor(Date.now() / 30_000)), deviceName: 'Mac' });
  const tt = auth.createTestUser('tester');
  const tester = await login({ username: 'tester', password: tt.password, totp: totpAt(base32Decode(tt.totpSecret), Math.floor(Date.now() / 30_000)), deviceName: 'X' });
  return { app, owner, tester };
}

test('routes: 404 without circles, owner only, and the whole flow over HTTP', async () => {
  const off = await server(new Contours({ dir: '' }));
  assert.equal((await off.app.inject({ url: '/api/v1/contours', headers: off.owner })).statusCode, 404);
  const t = make();
  const { app, owner, tester } = await server(t.c);
  assert.equal((await app.inject({ url: '/api/v1/contours' })).statusCode, 401);
  assert.equal((await app.inject({ url: '/api/v1/contours', headers: tester })).statusCode, 403);
  let r = await app.inject({ method: 'POST', url: '/api/v1/contours', headers: owner, payload: { contours: [{ name: 'Hobbies' }, { name: 'Errands' }] } });
  assert.equal(r.statusCode, 200, r.body);
  const [h] = r.json().contours;
  r = await app.inject({ method: 'PATCH', url: `/api/v1/contours/${h.id}`, headers: owner, payload: { version: 1, quotable_ok: true } });
  assert.equal(r.json().contours[0].badges[0], WORDS.quotable_ok);
  r = await app.inject({ method: 'PATCH', url: `/api/v1/contours/${h.id}`, headers: owner, payload: { version: 9, name: 'X' } });
  assert.equal(r.statusCode, 409);
  assert.equal(r.json().contour.id, h.id);
  r = await app.inject({ method: 'PUT', url: '/api/v1/contours/floors', headers: owner, payload: { floors: [{ source: 'chats', contours: [h.id] }] } });
  assert.equal(r.json().sources.find((s) => s.id === 'chats').confirmed, true);
  r = await app.inject({ url: `/api/v1/contours/${h.id}/review`, headers: owner });
  assert.equal(r.statusCode, 200);
  assert.equal(r.json().title, 'Hobbies');
  r = await app.inject({ url: '/api/v1/contours/unsorted/review', headers: owner });
  assert.equal(r.json().contour.id, 'unsorted');
  r = await app.inject({ url: `/api/v1/contours/${h.id}/search?q=a`, headers: owner });
  assert.equal(r.statusCode, 400);
  r = await app.inject({ method: 'DELETE', url: `/api/v1/contours/${h.id}?version=1`, headers: owner });
  assert.equal(r.statusCode, 200);
  assert.equal(r.json().contours.length, 1);
  r = await app.inject({ method: 'POST', url: '/api/v1/statements', headers: owner, payload: { text: 'I like tea.', contours: [r.json().contours[0].id] } });
  assert.equal(r.json().statements.length, 1);
});
