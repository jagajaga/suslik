// SPDX-License-Identifier: AGPL-3.0-only

// The assistant's workspace documents in the note viewer (src/workspace-docs.js).
// A reply in a chat linked "[seed suppliers report](suslik://note/../../../home/node/.openclaw/workspace/garden/
// seed-suppliers-2026-01-15.md)": a vault-note link at a file in the bot's workspace, by traversal. The gateway refused it
// ("bad note path"). Now such a path is resolved as the agent sees it and served when, and only when, it lands in the
// workspace (or the vault) and the file's real path is inside it; suslik://workspace/<path> is the proper form.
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
import { Vault } from '../src/notes.js';
import { Workspace, fenced } from '../src/workspace-docs.js';
import { loadConfig } from './test-config.js';
import { FakeOpenClaw } from './fake-openclaw.js';

const SECRET = Buffer.from('12345678901234567890');
const LINKED = '../../../home/node/.openclaw/workspace/garden/seed-suppliers-2026-01-15.md';
const REPORT = '---\ntags: [garden]\n---\n# Garden: best seed suppliers\n\n- Mira Holt → **Oleg** ([[Greg HW]])\n';

function tree () {
  const tmp = fs.mkdtempSync(path.join(os.tmpdir(), 'suslik-wsdocs-'));
  const ws = path.join(tmp, 'workspace');
  const vaultDir = path.join(tmp, 'vault');
  const outside = path.join(tmp, 'outside');
  for (const d of [path.join(ws, 'garden'), path.join(ws, '.git'), path.join(ws, 'sub'), path.join(vaultDir, 'People'), outside]) fs.mkdirSync(d, { recursive: true });
  const w = (rel, body) => fs.writeFileSync(path.join(tmp, rel), body);
  w('workspace/garden/seed-suppliers-2026-01-15.md', REPORT);
  w('workspace/garden/rank.py', 'print("```")\n');
  w('workspace/garden/plan.pdf', Buffer.from('%PDF-1.4\n\0\0binary'));
  w('workspace/garden/latin1.txt', Buffer.from([0x63, 0x61, 0x66, 0xe9, 0x0a])); // "café" in Latin-1: not UTF-8
  w('workspace/garden/big.txt', 'x'.repeat(1024 * 1024 + 1));
  w('workspace/.env', 'TOKEN=secret');
  w('workspace/.git/config', '[core]');
  w('workspace/real.md', '# Real\n');
  w('vault/People/Greg HW.md', '# Greg\n');
  w('outside/secret.md', '# secret outside\n');
  fs.symlinkSync(path.join(outside, 'secret.md'), path.join(ws, 'leak.md'));
  fs.symlinkSync(outside, path.join(ws, 'sub', 'out'));
  fs.symlinkSync(path.join(ws, 'real.md'), path.join(ws, 'alias.md'));
  fs.symlinkSync(path.join(outside, 'secret.md'), path.join(vaultDir, 'Leak.md'));
  return { tmp, ws, vaultDir, outside };
}

async function workspaceWith () {
  const t = tree();
  const vault = new Vault({ root: t.vaultDir });
  await vault.reindex();
  return { ...t, vault, workspace: new Workspace({ root: t.ws, vault, maxBytes: 1024 * 1024 }) };
}

test('locate: proper links, the bot\'s broken ones, and nothing else', async () => {
  const { workspace } = await workspaceWith();
  const ok = [
    ['garden/seed-suppliers-2026-01-15.md', 'workspace', 'workspace', 'garden/seed-suppliers-2026-01-15.md'],
    [LINKED, 'vault', 'workspace', 'garden/seed-suppliers-2026-01-15.md'], // the link from that reply
    ['../../home/node/.openclaw/workspace/a.md', 'vault', 'workspace', 'a.md'], // "../" counted differently
    ['../home/node/.openclaw/workspace/a.md', 'workspace', 'workspace', 'a.md'],
    ['/home/node/.openclaw/workspace/garden/x.md', 'vault', 'workspace', 'garden/x.md'],
    ['home/node/.openclaw/workspace/x.md', 'vault', 'workspace', 'x.md'],
    ['\\home\\node\\.openclaw\\workspace\\x.md', 'vault', 'workspace', 'x.md'],
    ['/vault/People/Greg HW.md', 'vault', 'vault', 'People/Greg HW.md'],
    ['People/Greg HW.md', 'vault', 'vault', 'People/Greg HW.md'],
    ['sub/../real.md', 'workspace', 'workspace', 'real.md'],
  ];
  for (const [p, from, where, rel] of ok) assert.deepEqual(workspace.locate(p, from), { where, rel }, p);
  const refused = [
    '', '\0', '../../../etc/passwd', '/etc/passwd', '/home/node/.openclaw/openclaw.json',
    '/home/node/.openclaw/workspace', '/home/node/.openclaw/workspace/', '/home/node/.openclaw/workspaceX/a.md', '/home/node/.openclaw/workspace-old/a.md',
    '/home/node/.openclaw/workspace/../credentials/x.json', '../../../home/node/.openclaw/workspace/../agents/main/agent/auth.json',
    '/home/node/.openclaw/workspace/.env', '../../../home/node/.openclaw/workspace/.git/config', '.env', 'a/.git/config',
    '../People/Greg HW.md', '/vault/../etc/passwd', 'a\0b.md',
  ];
  for (const p of refused) {
    for (const from of ['vault', 'workspace']) assert.throws(() => workspace.locate(p, from), (e) => e.status === 400 && e.code === 'bad_path', `${from}: ${JSON.stringify(p)}`);
  }
});

test('doc: markdown, text, files to download, and what is refused or gone', async () => {
  const { workspace } = await workspaceWith();
  const md = workspace.doc('garden/seed-suppliers-2026-01-15.md');
  assert.equal(md.source, 'workspace');
  assert.equal(md.kind, 'markdown');
  assert.equal(md.title, 'seed-suppliers-2026-01-15');
  assert.equal(md.name, 'seed-suppliers-2026-01-15.md');
  assert.equal(md.path, 'garden/seed-suppliers-2026-01-15.md');
  assert.equal(md.markdown, '# Garden: best seed suppliers\n\n- Mira Holt → **Oleg** ([[Greg HW]])\n', 'frontmatter dropped');
  assert.deepEqual(md.links, { 'Greg HW': 'People/Greg HW.md' });
  assert.equal(md.size, Buffer.byteLength(REPORT));
  assert.equal(md.contentType, 'text/markdown; charset=utf-8');
  assert.deepEqual([md.backlinks, md.personId, md.meetingId, md.aliases], [[], null, null, []]);
  assert.ok(md.mtime > 1e9);

  const py = workspace.doc('garden/rank.py');
  assert.equal(py.kind, 'text');
  assert.equal(py.title, 'rank.py');
  assert.equal(py.markdown, '````python\nprint("```")\n````\n', 'the fence outlasts any backticks inside');
  for (const f of ['garden/plan.pdf', 'garden/latin1.txt', 'garden/big.txt']) {
    const d = workspace.doc(f);
    assert.equal(d.kind, 'file', f);
    assert.equal(d.markdown, '', f);
  }
  assert.equal(workspace.doc('garden/plan.pdf').contentType, 'application/pdf');
  assert.equal(workspace.doc('alias.md').markdown, '# Real\n', 'a symlink inside the workspace is fine');

  // Symlinks out of the workspace (a file, or a directory on the way) are refused like traversal.
  for (const p of ['leak.md', 'sub/out/secret.md']) assert.throws(() => workspace.doc(p), (e) => e.status === 400 && e.code === 'bad_path', p);
  assert.throws(() => workspace.doc('garden'), (e) => e.status === 400, 'a directory');
  assert.throws(() => workspace.doc('garden/gone.md'), (e) => e.status === 404 && e.code === 'file_gone' && /no longer in the assistant's workspace/.test(e.message));
  assert.throws(() => workspace.doc('real.md/x.md'), (e) => e.status === 404 && e.code === 'file_gone');
  assert.equal(fenced('a'), '```\na\n```\n');
});

test('vault: a symlink out of the vault is refused too', async () => {
  const { vault } = await workspaceWith();
  assert.throws(() => vault.note('Leak.md'), (e) => e.status === 400 && e.code === 'bad_path');
  assert.equal(vault.note('People/Greg HW.md').source, 'vault');
});

async function server ({ withWorkspace = true } = {}) {
  const t = await workspaceWith();
  const config = loadConfig({ SUSLIK_PACE_MS: '0', SUSLIK_SECRET_KEY: crypto.randomBytes(32).toString('hex'), SUSLIK_DATA_DIR: t.tmp });
  const db = openDb(':memory:');
  const store = new Store(db);
  const auth = new Auth({ db, config });
  auth.setPassword('owner password 123');
  auth.setTotpSecret(SECRET);
  const app = buildServer({ config, auth, bridge: new Bridge({ store, oc: new FakeOpenClaw(), config }), store, vault: t.vault, workspace: withWorkspace ? t.workspace : null });
  const login = async (payload) => {
    const r = await app.inject({ method: 'POST', url: '/api/v1/auth/login', payload });
    assert.equal(r.statusCode, 200, r.body);
    return { authorization: `Bearer ${r.json().token}` };
  };
  const owner = await login({ password: 'owner password 123', totp: totpAt(SECRET, Math.floor(Date.now() / 30_000)), deviceName: 'Mac' });
  const u = auth.createTestUser('tester');
  const tester = await login({ username: 'tester', password: u.password, totp: totpAt(base32Decode(u.totpSecret), Math.floor(Date.now() / 30_000)), deviceName: 'X' });
  const get = (url, headers = owner) => app.inject({ method: 'GET', url, headers });
  return { app, owner, tester, get };
}

const q = (p) => encodeURIComponent(p);

test('API: the linked report path opens the report; workspace links, downloads, errors; owner only', async () => {
  const { tester, get } = await server();
  // The link already in history, through the note endpoint every app version calls.
  let r = await get('/api/v1/notes/note?path=' + q(LINKED));
  assert.equal(r.statusCode, 200, r.body);
  assert.equal(r.json().source, 'workspace');
  assert.equal(r.json().title, 'seed-suppliers-2026-01-15');
  assert.match(r.json().markdown, /^# Garden: best seed suppliers/);
  r = await get('/api/v1/notes/workspace?path=' + q('garden/seed-suppliers-2026-01-15.md'));
  assert.equal(r.statusCode, 200);
  assert.equal(r.json().path, 'garden/seed-suppliers-2026-01-15.md');
  // Vault notes are unchanged (now labelled), also when the bot wrote the vault's agent path.
  assert.equal((await get('/api/v1/notes/note?path=' + q('People/Greg HW.md'))).json().source, 'vault');
  assert.equal((await get('/api/v1/notes/note?path=' + q('/vault/People/Greg HW.md'))).json().path, 'People/Greg HW.md');

  r = await get('/api/v1/notes/workspace/file?path=' + q('garden/plan.pdf'));
  assert.equal(r.statusCode, 200);
  assert.equal(r.headers['content-type'], 'application/pdf');
  assert.equal(r.headers['content-disposition'], "attachment; filename*=UTF-8''plan.pdf");
  assert.equal(r.headers['x-content-type-options'], 'nosniff');
  assert.match(r.headers['content-security-policy'], /sandbox/);
  assert.deepEqual(r.rawPayload, Buffer.from('%PDF-1.4\n\0\0binary'));
  r = await get('/api/v1/notes/workspace/file?path=' + q(LINKED));
  assert.equal(r.statusCode, 200, 'the same normalisation for downloads');
  assert.equal(r.headers['content-type'], 'text/markdown; charset=utf-8');
  assert.equal((await get('/api/v1/notes/workspace/file?path=' + q('garden/big.txt'))).statusCode, 413);

  r = await get('/api/v1/notes/workspace?path=' + q('garden/gone.md'));
  assert.equal(r.statusCode, 404);
  assert.deepEqual(r.json(), { error: "This file is no longer in the assistant's workspace.", code: 'file_gone' });
  const WS = '/home/node/.openclaw/workspace/';
  for (const p of ['../../../etc/passwd', '/home/node/.openclaw/openclaw.json', WS + 'leak.md', WS + 'sub/out/secret.md', WS + '.env', 'leak.md', 'sub/out/secret.md',
    '.env', '../../../home/node/.openclaw/workspace/.git/config', '../../../home/node/.openclaw/workspace/sub/out/secret.md']) {
    // A plain relative path is the vault's on the note endpoint (no such note there), the workspace's elsewhere.
    for (const url of [...(p.startsWith('/') || p.includes('..') || p.startsWith('.') ? ['/api/v1/notes/note?path='] : []), '/api/v1/notes/workspace?path=', '/api/v1/notes/workspace/file?path=']) {
      r = await get(url + q(p));
      assert.equal(r.statusCode, 400, url + p);
      assert.equal(r.json().code, 'bad_path', url + p);
      assert.doesNotMatch(r.body, /secret|TOKEN/, url + p);
    }
  }
  assert.equal((await get('/api/v1/notes/workspace/file?path=' + q('/vault/People/Greg HW.md'))).statusCode, 400, 'downloads are workspace files only');

  for (const url of ['/api/v1/notes/note?path=' + q(LINKED), '/api/v1/notes/workspace?path=' + q('real.md'), '/api/v1/notes/workspace/file?path=' + q('real.md')]) {
    assert.equal((await get(url, tester)).statusCode, 403, url);
    assert.equal((await get(url, {})).statusCode, 401, url);
  }
});

test('API: without a workspace the old answers stand', async () => {
  const { get } = await server({ withWorkspace: false });
  const r = await get('/api/v1/notes/note?path=' + q(LINKED));
  assert.equal(r.statusCode, 400);
  assert.deepEqual(r.json(), { error: 'bad note path', code: 'bad_path' });
  assert.equal((await get('/api/v1/notes/workspace?path=real.md')).json().code, 'no_workspace');
  assert.equal((await get('/api/v1/notes/note?path=' + q('People/Greg HW.md'))).statusCode, 200);
});
