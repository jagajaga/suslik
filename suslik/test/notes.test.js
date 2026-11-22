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
  assert.equal((await app.inject({ method: 'GET', url: '/api/v1/notes/person/p_greg', headers: h })).json().mentions.length, 2);
});
