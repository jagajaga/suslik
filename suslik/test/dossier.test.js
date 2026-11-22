// SPDX-License-Identifier: AGPL-3.0-only
import { test } from 'node:test';
import assert from 'node:assert/strict';
import fs from 'node:fs';
import os from 'node:os';
import path from 'node:path';
import { openDb, Store } from '../src/db.js';
import { Vault } from '../src/notes.js';
import { DatabaseSync } from 'node:sqlite';
import { Dossiers, validateDossier, gatherSources } from '../src/dossier.js';
import { TelegramIndex } from '../src/telegram-index.js';

const tick = () => new Promise((r) => setTimeout(r, 0));
const settle = async () => { for (let i = 0; i < 30; i++) await tick(); };

/** A vault with Greg's note, a Gmail thread and a Telegram chat; the meetings service with two recordings; a model that answers [answer]. */
async function setup (answer) {
  const root = fs.mkdtempSync(path.join(os.tmpdir(), 'dossier-vault-'));
  const w = (rel, text) => { fs.mkdirSync(path.dirname(path.join(root, rel)), { recursive: true }); fs.writeFileSync(path.join(root, rel), text); };
  w('People/Greg HW.md', '---\nperson_id: p_greg\naliases:\n  - Greg\nemails:\n  - greg@mail.example\nphones:\n  - "+16505550100"\n---\n# Greg HW\nLives in Denver. Met at a conference.\n');
  w('Gmail/alice/Greg HW/2026.md', '---\ntags: [gmail]\nemail: greg@mail.example\n---\n# Greg HW\n\n**2026-10-30 · Greg HW**\nSend me the draft when ready.\n');
  w('Telegram/Greg HW/Greg HW.md', '---\ntags: [telegram]\nchat_id: 777\n---\n# Greg HW\n\n**2026-11-02 · Greg HW**\nLet us meet Tuesday.\n');
  w('WhatsApp/16505550100/16505550100.md', '---\ntags: [whatsapp]\nchat_id: 16505550100\n---\n# 16505550100\n\n**2026-10-28 12:00 · 16505550100**\nSee you in Denver\n');
  w('Calendar/2026/2026-11-04.md', '# 2026-11-04\n- 10:00 Review with Greg HW\n');
  const vault = new Vault({ root });
  await vault.reindex();
  // The Telegram backup: Greg (id 777) in a private chat and in a group.
  const tg = fs.mkdtempSync(path.join(os.tmpdir(), 'dossier-tg-'));
  fs.writeFileSync(path.join(tg, 'users.json'), JSON.stringify({ 777: 'Greg HW', 8: 'Someone Else' }));
  const tw = (slug, msgs) => { fs.mkdirSync(path.join(tg, 'messages', slug), { recursive: true }); fs.writeFileSync(path.join(tg, 'messages', slug, '2026-11-01.json'), JSON.stringify({ messages: msgs })); };
  tw('777__Max_NYC', [{ id: 1, date: 1793500000, text: 'Draft please', raw: { FromID: { UserID: 777 } } }, { id: 2, date: 1793500100, text: 'Tomorrow', raw: { Out: true } }]);
  tw('-100__GroupA', [{ id: 3, date: 1793600000, text: 'Greg here: we close Friday', raw: { FromID: { UserID: 777 } } }, { id: 4, date: 1793600001, text: 'noise', raw: { FromID: { UserID: 8 } } }]);
  const telegram = new TelegramIndex({ root: tg, usersFile: path.join(tg, 'users.json') });
  // The Telegram Business store and the assistant's memory.
  const businessDb = path.join(tg, 'business.sqlite');
  { const b = new DatabaseSync(businessDb); b.exec('CREATE TABLE messages (chat_id INTEGER, chat_name TEXT, sender_id INTEGER, sender_name TEXT, date INTEGER, text TEXT)');
    b.prepare('INSERT INTO messages VALUES (?, ?, ?, ?, ?, ?)').run(777, 'Greg HW', 777, 'Greg HW', 1794000000, 'Call me when you land'); b.close(); }
  const memoryDb = path.join(tg, 'memory.sqlite');
  { const m = new DatabaseSync(memoryDb); m.exec("CREATE TABLE memory_index_chunks (text TEXT); CREATE VIRTUAL TABLE memory_index_chunks_fts USING fts5(text, content='memory_index_chunks', content_rowid='rowid');");
    m.prepare('INSERT INTO memory_index_chunks (rowid, text) VALUES (1, ?)').run('Greg HW prefers calls over email.');
    m.exec("INSERT INTO memory_index_chunks_fts(memory_index_chunks_fts) VALUES ('rebuild')"); m.close(); }
  const store = new Store(openDb(':memory:'));
  const mine = store.createChat({ sessionKey: 'agent:main:t:1', title: 'Draft for Greg', userId: 1 });
  store.addMessage(mine.id, { role: 'user', text: 'Prepare the draft Greg asked for' });
  const theirs = store.createChat({ sessionKey: 'agent:main:t:2', title: 'Other account', userId: 2 });
  store.addMessage(theirs.id, { role: 'user', text: 'Greg secret of another account' });
  const ms = {
    '/v1/people/p_greg': { id: 'p_greg', name: 'Greg HW', aliases: ['Greg'], identifiers: [{ kind: 'phone', value: '16505550100' }],
      recordings: [{ id: 'r1', title: 'Draft feedback', meeting_start: '2026-11-04T10:00:00' }, { id: 'r0', title: 'Dinner', meeting_start: '2026-10-20T20:00:00' }] },
    '/v1/recordings/r1/detail': { summary: { description: 'Greg reviewed the draft.', action_items: JSON.stringify([{ task: 'Send the draft', owner: 'Alex' }]) } },
    '/v1/recordings/r0/detail': { summary: { description: 'Dinner with friends.' } },
  };
  const msGet = async (p) => ms[p] ?? null;
  const calls = [];
  const fetchImpl = async (url, init) => {
    const body = JSON.parse(init.body);
    calls.push(body);
    const a = typeof answer === 'function' ? answer(body.messages[0].content, calls.length) : answer;
    return new Response(JSON.stringify({ content: [{ type: 'text', text: JSON.stringify(a) }], usage: {} }), { status: 200 });
  };
  const dossiers = new Dossiers({ store, vault, config: { ai: { anthropicKey: 'k' } }, msGet, fetchImpl, telegram, businessDb, memoryDb });
  return { dossiers, store, vault, calls, ms, root, telegram, businessDb, memoryDb };
}

const good = {
  summary: 'Greg is a friend in Denver who gives Alex draft feedback.',
  facts: [{ text: 'Lives in Denver', sources: ['S1'] }, { text: 'Made up fact', sources: ['S99'] }, { text: 'Uncited fact', sources: [] }],
  topics: [{ text: 'Project A', sources: ['S1'] }],
  threads: [{ text: 'Send the draft', who: 'you', sources: ['S1', 'S4'] }],
  last_contact: { date: '2026-11-04', kind: 'meeting', about: 'Draft feedback', sources: ['S1'] },
};

test('every source: meetings, notes, calendar, Gmail, WhatsApp, Telegram backup and Business, memory, the owner\'s chats', async () => {
  const { dossiers, store, vault, telegram, businessDb, memoryDb } = await setup(good);
  const g = await gatherSources({ pid: 'p_greg', msGet: dossiers.msGet, vault, store, userId: 1, telegram, businessDb, memoryDb });
  const kinds = g.sources.map((s) => s.kind);
  for (const k of ['note', 'meeting', 'calendar', 'email', 'whatsapp', 'telegram', 'memory', 'chat']) assert.ok(kinds.includes(k), `a ${k} source`);
  assert.match(g.sources.find((s) => s.kind === 'meeting').text, /Send the draft \(Alex\)/);
  assert.ok(g.sources.some((s) => s.kind === 'telegram' && /them: Draft please/.test(s.text)), 'the private chat both ways');
  assert.ok(g.sources.some((s) => s.kind === 'telegram' && /\[GroupA\] Greg here/.test(s.text)), 'their group messages');
  assert.ok(!g.sources.some((s) => /noise|another account/.test(s.text)), 'nobody else\'s messages, no other account\'s chats');
  assert.equal(g.counts.telegram, 3); // 2 written in the backup + 1 in the Business store
  assert.equal(g.counts.whatsapp, 1);
  assert.deepEqual(g.identity.telegram, [{ id: 777, name: 'Greg HW' }]);
  assert.deepEqual(g.identity.whatsapp, ['16505550100']);
  const c = g.contacts.map((x) => `${x.kind}:${x.value}`);
  assert.ok(c.includes('phone:+16505550100') && c.includes('email:greg@mail.example') && c.includes('telegram:Greg HW'));
  assert.equal(c.filter((k) => k.startsWith('phone')).length, 1, 'the same phone from two sources once');
});

test('"Not them": an excluded Telegram account and phone leave the identity and its sources', async () => {
  const { dossiers, store, vault, telegram, businessDb, memoryDb } = await setup(good);
  dossiers.exclude(1, 'p_greg', 'telegram', '777');
  dossiers.exclude(1, 'p_greg', 'phone', '+1 650 555 0100');
  const g = await gatherSources({ pid: 'p_greg', msGet: dossiers.msGet, vault, store, userId: 1, telegram, businessDb, memoryDb, exclusions: dossiers.exclusions(1, 'p_greg') });
  assert.deepEqual(g.identity.telegram, []);
  assert.deepEqual(g.identity.phones, []);
  assert.ok(!g.sources.some((s) => s.kind === 'telegram' || s.kind === 'whatsapp'));
  dossiers.exclude(1, 'p_greg', 'telegram', '777', true);
  assert.deepEqual(dossiers.exclusions(1, 'p_greg').map((e) => e.kind), ['phone']);
});

test('first ask builds in the background; the answer keeps only cited facts', async () => {
  const { dossiers, calls } = await setup(good);
  const first = await dossiers.get(1, 'p_greg');
  assert.equal(first.status, 'building');
  await settle();
  const r = await dossiers.get(1, 'p_greg');
  assert.equal(r.status, 'ready');
  assert.deepEqual(r.dossier.facts.map((f) => f.text), ['Lives in Denver']);
  assert.equal(r.dossier.threads[0].who, 'you');
  assert.equal(r.dossier.lastContact.date, '2026-11-04');
  assert.ok(r.sources.every((s) => s.ref), 'each cited source says where it is');
  assert.equal(calls.length, 1, 'unchanged sources: no second model call');
  assert.match(calls[0].messages[0].content, /\[S\d+\] meeting · 2026-11-04 · Draft feedback/);
});

test('a new recording rebuilds; refresh rebuilds', async () => {
  const { dossiers, calls, ms } = await setup(good);
  await dossiers.get(1, 'p_greg'); await settle();
  ms['/v1/people/p_greg'].recordings.unshift({ id: 'r2', title: 'New call', meeting_start: '2026-11-10T10:00:00' });
  assert.equal((await dossiers.get(1, 'p_greg')).status, 'building');
  await settle();
  assert.equal(calls.length, 2);
  await dossiers.get(1, 'p_greg', { refresh: true }); await settle();
  assert.equal(calls.length, 3);
});

test('"Not right" strikes a fact now and on every rebuild', async () => {
  const { dossiers, calls } = await setup(good);
  await dossiers.get(1, 'p_greg'); await settle();
  dossiers.reject(1, 'p_greg', 'Lives in Denver');
  assert.deepEqual((await dossiers.get(1, 'p_greg')).dossier.facts, []);
  await dossiers.get(1, 'p_greg', { refresh: true }); await settle();
  assert.deepEqual((await dossiers.get(1, 'p_greg')).dossier.facts, [], 'the model said it again; it stays struck');
  assert.match(calls.at(-1).messages[0].content, /Not right \(never state these\):\n- Lives in Denver/);
});

test('nothing known: no model call', async () => {
  const { dossiers, calls, ms } = await setup(good);
  ms['/v1/people/p_x'] = { id: 'p_x', name: 'Nobody Known', recordings: [], identifiers: [] };
  const r = await dossiers.get(1, 'p_x');
  assert.equal(r.status, 'empty');
  await settle();
  assert.equal(calls.length, 0);
});

test('validation: citations must exist; a malformed last contact is dropped', () => {
  const v = validateDossier({ summary: ' s ', facts: [{ text: 'a', sources: ['S1'] }, { text: 'b', sources: ['S1', 'S9'] }], topics: [], threads: [],
    last_contact: { date: 'yesterday', kind: 'chat', about: 'x', sources: ['S1'] } }, [{ id: 'S1' }]);
  assert.deepEqual(v.facts.map((f) => f.text), ['a']);
  assert.equal(v.lastContact, null);
  assert.equal(v.summary, 's');
});

test('bad person ids are refused', async () => {
  const { dossiers } = await setup(good);
  await assert.rejects(dossiers.get(1, '../etc'), /bad person id/);
});

test('a Telegram export is read message by message, across chunk boundaries', async () => {
  const { readMessages } = await import('../src/telegram-index.js');
  const f = path.join(fs.mkdtempSync(path.join(os.tmpdir(), 'tgx-')), 'big.json');
  const msgs = Array.from({ length: 50 }, (_, i) => ({ id: i, date: 1000 + i, text: `line ${i} with } and " and { inside`, raw: { FromID: { UserID: 7 }, Media: { x: [1, { y: '}' }] } } }));
  fs.writeFileSync(f, JSON.stringify({ id: 1, name: 'x', messages: msgs }));
  for (const size of [7, 64, 1 << 20]) {
    const got = await readMessages(f, size);
    assert.equal(got.length, 50, `chunk ${size}`);
    assert.equal(got[49].text, 'line 49 with } and " and { inside');
    assert.equal(got[3].raw.FromID.UserID, 7);
  }
});

test('the person on screen is built first, before people clicked past', async () => {
  const { SerialQueue } = await import('../src/ai.js');
  const done = [];
  let release;
  const gate = new Promise((r) => { release = r; });
  const q = new SerialQueue(async (key) => { if (key === 'a') await gate; done.push(key); });
  q.push('a');           // running
  q.push('b'); q.push('c');
  q.push('d', {}, { front: true });  // the one he opened last
  q.push('b', {}, { front: true });  // he went back to b
  release();
  await q.idle;
  await new Promise((r) => setTimeout(r, 10));
  assert.deepEqual(done, ['a', 'b', 'd', 'c']);
});
