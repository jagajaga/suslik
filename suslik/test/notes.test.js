// SPDX-License-Identifier: AGPL-3.0-only
import { test } from 'node:test';
import assert from 'node:assert/strict';
import fs from 'node:fs';
import os from 'node:os';
import path from 'node:path';
import { Vault, parseFrontmatter, wikiLinks } from '../src/notes.js';

function vaultWith (files) {
  const root = fs.mkdtempSync(path.join(os.tmpdir(), 'suslik-vault-'));
  for (const [rel, text] of Object.entries(files)) {
    fs.mkdirSync(path.join(root, path.dirname(rel)), { recursive: true });
    fs.writeFileSync(path.join(root, rel), text);
  }
  return root;
}

const FILES = {
  'People/Greg HW.md': '---\nperson_id: p_greg\naliases:\n  - Greg\n  - "Григорий"\ntags: [person]\n---\n# Greg HW\n\nFriend in Denver.\n',
  'Real Meetings/2026-10-27/16-15 Deal.md': '---\ndate: 2026-10-27\nmeeting_id: 20261028-052407-54022d2e\nspeaker_1: "Greg HW"\n---\n\n# Неудачная сделка Грега\n\n![[16-15 Deal.m4a]]\n\nTalked with [[Greg HW|Greg]] about engineers.\n',
  'Daily/2026-10-26.md': '# 2026-10-26\n\nCall [[Greg HW]] tomorrow. Remember [[Missing note]].\n',
  'Server Setup.md': '# Server Setup\n\nCaddy and docker compose.\n',
  '.obsidian/workspace.md': 'hidden',
  'Real Meetings/2026-10-27/16-15 Deal.m4a': 'audio',
};

test('frontmatter and wiki-links', () => {
  const { fm, body } = parseFrontmatter(FILES['People/Greg HW.md']);
  assert.equal(fm.person_id, 'p_greg');
  assert.deepEqual(fm.aliases, ['Greg', 'Григорий']);
  assert.deepEqual(fm.tags, ['person']);
  assert.match(body, /^# Greg HW/);
  assert.deepEqual(wikiLinks('a [[X|y]] ![[img.png]] [[Z#h]]'), [{ target: 'X', embed: false }, { target: 'img.png', embed: true }, { target: 'Z', embed: false }]);
  // In a table the label's pipe is escaped: [[Name\|label]] still links to Name.
  assert.deepEqual(wikiLinks('| [[Greg HW\\|Greg]] | [[Z#h\\|z]] | ![[a.png\\|200]] |'),
    [{ target: 'Greg HW', embed: false }, { target: 'Z', embed: false }, { target: 'a.png', embed: true }]);
});

test('vault: index, browse, search, note with links and backlinks, person / meeting / daily', async () => {
  const v = new Vault({ root: vaultWith(FILES) });
  const r = await v.reindex();
  assert.equal(r.notes, 4, 'only .md outside dot folders');
  const top = v.browse('');
  assert.deepEqual(top.folders.map((f) => [f.name, f.count]), [['Daily', 1], ['People', 1], ['Real Meetings', 1]]);
  assert.deepEqual(top.notes.map((n) => n.path), ['Server Setup.md']);
  assert.deepEqual(v.browse('Real Meetings').folders.map((f) => f.path), ['Real Meetings/2026-10-27']);

  assert.equal(v.search('грега').notes[0].path, 'Real Meetings/2026-10-27/16-15 Deal.md', 'Cyrillic, prefix, case-insensitive');
  assert.match(v.search('caddy').notes[0].snippet, /«Caddy»/);
  assert.deepEqual(v.search('"; DROP').notes, [], 'query syntax is neutralised');

  const n = v.note('Daily/2026-10-26.md');
  assert.ok(n.mtime > 1_600_000_000 && n.mtime < Date.now() / 1000 + 5, 'note carries its modified time (unix seconds)');
  assert.deepEqual(n.links, { 'Greg HW': 'People/Greg HW.md', 'Missing note': null });
  const greg = v.note('People/Greg HW.md');
  assert.equal(greg.personId, 'p_greg');
  assert.deepEqual(greg.backlinks.map((b) => b.path).sort(), ['Daily/2026-10-26.md', 'Real Meetings/2026-10-27/16-15 Deal.md']);

  assert.equal(v.person('p_greg').note.path, 'People/Greg HW.md');
  assert.equal(v.person('p_greg').mentions.length, 2);
  assert.equal(v.person('p_nobody').note, null);
  assert.equal(v.person('voice_7', 'greg hw').note.path, 'People/Greg HW.md', 'by name when the id is not a registry id');
  assert.equal(v.meeting('20261028-052407-54022d2e').notes[0].title, 'Неудачная сделка Грега');
  assert.equal(v.daily('2026-10-26').note.path, 'Daily/2026-10-26.md');
  assert.equal(v.daily('2026-10-25').note, null);
});

test('vault: never reads outside the vault or non-notes; picks up edits and deletions', async () => {
  const root = vaultWith(FILES);
  const v = new Vault({ root });
  await v.reindex();
  for (const bad of ['../etc/passwd.md', 'People/../../x.md', '/etc/passwd', 'Real Meetings/2026-10-27/16-15 Deal.m4a', '.obsidian/workspace.md', '']) {
    assert.throws(() => v.note(bad), /bad note path/, bad);
  }
  assert.throws(() => v.note('Nope.md'), /no such note/);
  assert.throws(() => v.browse('../'), /bad folder/);
  fs.writeFileSync(path.join(root, 'Server Setup.md'), '# Server Setup\n\nNow with tailscale.\n');
  fs.utimesSync(path.join(root, 'Server Setup.md'), new Date(), new Date(Date.now() + 5000));
  fs.rmSync(path.join(root, 'Daily/2026-10-26.md'));
  const r = await v.reindex();
  assert.deepEqual([r.changed, r.removed], [1, 1]);
  assert.equal(v.search('tailscale').notes.length, 1);
  assert.equal(v.search('caddy').notes.length, 0);
  assert.equal(v.person('p_greg').mentions.length, 1, 'links of a deleted note are gone');
});

test('notes API: owner session, errors as statuses', async () => {
  const crypto = await import('node:crypto');
  const { openDb, Store } = await import('../src/db.js');
  const { Auth, totpAt } = await import('../src/auth.js');
  const { Bridge } = await import('../src/bridge.js');
  const { buildServer } = await import('../src/server.js');
  const { loadConfig } = await import('./test-config.js');
  const { FakeOpenClaw } = await import('./fake-openclaw.js');
  const SECRET = Buffer.from('12345678901234567890');
  const config = loadConfig({ SUSLIK_SECRET_KEY: crypto.randomBytes(32).toString('hex'), SUSLIK_DATA_DIR: fs.mkdtempSync(path.join(os.tmpdir(), 'suslik-n-')), SUSLIK_BOT_TOKEN: 'x' });
  const db = openDb(':memory:');
  const store = new Store(db);
  const auth = new Auth({ db, config });
  auth.setPassword('owner password 123');
  auth.setTotpSecret(SECRET);
  const vault = new Vault({ root: vaultWith(FILES) });
  await vault.reindex();
  const app = buildServer({ config, auth, bridge: new Bridge({ store, oc: new FakeOpenClaw(), config }), store, vault });
  assert.equal((await app.inject({ method: 'GET', url: '/api/v1/notes' })).statusCode, 401);
  const login = await app.inject({ method: 'POST', url: '/api/v1/auth/login', payload: { password: 'owner password 123', totp: totpAt(SECRET, Math.floor(Date.now() / 30_000)) } });
  const h = { authorization: `Bearer ${login.json().token}` };
  const note = await app.inject({ method: 'GET', url: '/api/v1/notes/note?path=' + encodeURIComponent('People/Greg HW.md'), headers: h });
  assert.equal(note.json().personId, 'p_greg');
  assert.equal((await app.inject({ method: 'GET', url: '/api/v1/notes/note?path=..%2Fx.md', headers: h })).statusCode, 400);
  assert.equal((await app.inject({ method: 'GET', url: '/api/v1/notes/note?path=Nope.md', headers: h })).statusCode, 404);
  assert.equal((await app.inject({ method: 'GET', url: '/api/v1/notes/search?q=greg', headers: h })).json().notes.length >= 1, true);
  const page1 = (await app.inject({ method: 'GET', url: '/api/v1/notes/search?q=greg&limit=1', headers: h })).json();
  const page2 = (await app.inject({ method: 'GET', url: '/api/v1/notes/search?q=greg&limit=1&offset=1', headers: h })).json();
  assert.equal(page1.hasMore, true);
  assert.notEqual(page2.notes[0].path, page1.notes[0].path, 'the route passes offset on');
  assert.equal((await app.inject({ method: 'GET', url: '/api/v1/notes/person/p_greg', headers: h })).json().mentions.length, 2);
});

const INVENTED = {
  'Projects/Lighthouse.md': '# Lighthouse\n\nThe invented lighthouse project, with a keeper named [[Orla Finch]].\n',
  'People/Orla Finch.md': '---\nperson_id: p_orla\n---\n# Orla Finch\n\nAn invented keeper.\n',
  'Daily/2031-01-02.md': '# 2031-01-02\n\nPainted the lamp room.\n',
};

const ftsRows = (v) => v.db.prepare('SELECT COUNT(*) AS n FROM notes_fts').get().n;
const aligned = (v) => v.db.prepare('SELECT COUNT(*) AS n FROM notes_fts f JOIN notes n ON n.rowid = f.rowid AND n.path = f.path').get().n;

test('vault: a changed or deleted note\'s search row is found by its id, never by scanning for its path', async () => {
  const root = vaultWith(INVENTED);
  const v = new Vault({ root });
  await v.reindex();
  assert.equal(aligned(v), 3, 'each search row has its note\'s id');
  // A note in the middle (not the newest row): its new search row must still carry its id.
  fs.writeFileSync(path.join(root, 'People/Orla Finch.md'), '---\nperson_id: p_orla\n---\n# Orla Finch\n\nNow retired.\n');
  fs.utimesSync(path.join(root, 'People/Orla Finch.md'), new Date(), new Date(Date.now() + 5000));
  fs.rmSync(path.join(root, 'Daily/2031-01-02.md'));
  const sql = [];
  const prepare = v.db.prepare.bind(v.db);
  v.db.prepare = (q) => { sql.push(q); return prepare(q); };
  const r = await v.reindex();
  v.db.prepare = prepare;
  assert.deepEqual([r.changed, r.removed], [1, 1]);
  assert.deepEqual(sql.filter((q) => /notes_fts\s+WHERE\s+path/i.test(q)), [], 'FTS5 cannot index path: such a delete reads the whole table');
  assert.equal(ftsRows(v), 2);
  assert.equal(aligned(v), 2);
  assert.equal(v.search('retired').notes.length, 1);
  assert.equal(v.search('keeper').notes.length, 1, 'only the lighthouse now');
  assert.equal(v.search('lamp').notes.length, 0);
});

test('vault: an index made before note ids is rebuilt once, then kept', async () => {
  const root = vaultWith(INVENTED);
  const file = path.join(fs.mkdtempSync(path.join(os.tmpdir(), 'suslik-notes-idx-')), 'notes-index.sqlite');
  const first = [];
  const old = new Vault({ root, indexFile: file, log: (l) => first.push(l) });
  assert.deepEqual(first.filter((l) => /thrown away/.test(l)), [], 'a new index file is not an old one');
  await old.reindex();
  // What the previous version left: search rows with ids of their own, no index version, and (a process that was
  // killed) its write-ahead log next to it.
  old.db.exec(`DELETE FROM notes_fts; PRAGMA user_version = 0;
    INSERT INTO notes_fts (rowid, path, title, body) SELECT rowid + 1000, path, title, 'stale words' FROM notes;`);
  const wal = fs.readFileSync(`${file}-wal`);
  old.db.close();
  fs.writeFileSync(`${file}-wal`, wal);

  const logs = [];
  const v = new Vault({ root, indexFile: file, log: (l) => logs.push(l) });
  assert.match(logs.join('\n'), /index from before note ids was thrown away/);
  assert.equal(ftsRows(v), 0);
  assert.equal(v.db.prepare('SELECT COUNT(*) AS n FROM notes').get().n, 0, 'a fresh index');
  const r = await v.reindex();
  assert.equal(r.changed, 3, 'every note read again');
  assert.equal(aligned(v), 3);
  assert.equal(v.search('stale').notes.length, 0);
  assert.equal(v.search('keeper').notes.length, 2);
  v.db.close();

  const again = new Vault({ root, indexFile: file, log: (l) => logs.push(l) });
  assert.equal(logs.filter((l) => /thrown away/.test(l)).length, 1, 'no second rebuild');
  assert.equal((await again.reindex()).changed, 0);
  assert.equal(again.search('keeper').notes.length, 2);
  again.db.close();
});

test('a block scalar in frontmatter is its text, not ">" (a skill\'s folded description)', () => {
  const md = '---\nname: trip\ndescription: >\n  Plans a trip from what you said,\n  then books it.\n\n  Asks first.\nsteps: |\n  one\n  two\nkeep: |+\n  x\n\ntags: [a, b]\n---\nBody';
  const { fm, body } = parseFrontmatter(md);
  assert.equal(fm.description, 'Plans a trip from what you said, then books it.\nAsks first.');
  assert.equal(fm.steps, 'one\ntwo');
  assert.equal(fm.keep, 'x\n');
  assert.deepEqual(fm.tags, ['a', 'b']);
  assert.equal(fm.name, 'trip');
  assert.equal(body, 'Body');
});
