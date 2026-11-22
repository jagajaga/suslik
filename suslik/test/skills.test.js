// SPDX-License-Identifier: AGPL-3.0-only
import { test } from 'node:test';
import assert from 'node:assert/strict';
import fs from 'node:fs';
import os from 'node:os';
import path from 'node:path';
import { Skills, lineDiff, stampMs, trimContext } from '../src/skills.js';

const V1 = '---\nname: community-people-scouting\ndescription: Find people in communities\n---\n# Scouting\n\nStep one.\nStep two.\n';
const V2 = V1.replace('Step two.', 'Step two, with replies.');
const V3 = V2 + 'Step three: follow up on replies.\n';
const V4 = V3.replace('description: Find people in communities', 'description: Find people in communities and follow up');

function root (files) {
  const r = fs.mkdtempSync(path.join(os.tmpdir(), 'suslik-skills-'));
  for (const [rel, text] of Object.entries(files)) {
    fs.mkdirSync(path.join(r, path.dirname(rel)), { recursive: true });
    fs.writeFileSync(path.join(r, rel), text);
  }
  return r;
}

// Two review runs: Nov 12 (two patches 100 ms apart: V1 → V2 → V3) and Nov 15 (V3 → V4, the skill now).
const A = '.archive/community-people-scouting/';
const R = root({
  [A + '20261112T013934566Z-patch/SKILL.md']: V1,
  [A + '20261112T013934664Z-patch/SKILL.md']: V2,
  [A + '20261115T005920495Z-patch/SKILL.md']: V3,
  'community-people-scouting/SKILL.md': V4,
  'fresh-skill/SKILL.md': '---\nname: fresh-skill\n---\nNew.\n',
  [A.replace('community-people-scouting', 'gone') + '20261110T000000000Z-archive/SKILL.md']: V1,
});

test('archive folder names are times', () => {
  assert.equal(stampMs('20261115T005920495Z-patch'), Date.UTC(2026, 10, 15, 0, 59, 20, 495));
  assert.equal(stampMs('notes'), null);
});

test('line diff and context', () => {
  assert.deepEqual(lineDiff('a\nb\nc', 'a\nB\nc'), [{ op: ' ', text: 'a' }, { op: '-', text: 'b' }, { op: '+', text: 'B' }, { op: ' ', text: 'c' }]);
  const d = trimContext(lineDiff('1\n2\n3\n4\n5\n6\n7\n8', '1\n2\n3\n4\n5\n6\n7\nX'), 1);
  assert.deepEqual(d, [{ op: '…', skipped: 6 }, { op: ' ', text: '7' }, { op: '-', text: '8' }, { op: '+', text: 'X' }]);
});

test('a notice shows the change its own review run made', () => {
  const s = new Skills({ root: R });
  const latest = s.get('community-people-scouting');
  assert.equal(latest.title, 'community-people-scouting');
  assert.equal(latest.description, 'Find people in communities and follow up');
  assert.match(latest.markdown, /^# Scouting/);
  assert.equal(latest.archived, false);
  assert.equal(latest.versions, 4);
  assert.equal(latest.change.at, Date.UTC(2026, 10, 15, 0, 59, 20, 495));
  assert.deepEqual([latest.change.added, latest.change.removed], [1, 1]);
  assert.ok(latest.change.diff.some((d) => d.op === '+' && d.text.includes('and follow up')));

  // The Nov 12 notice (posted a minute after its run): both patches of that run, up to the Nov 15 snapshot.
  const nov12 = s.get('community-people-scouting', { atMs: Date.UTC(2026, 10, 12, 1, 40, 30) });
  assert.equal(nov12.change.at, Date.UTC(2026, 10, 12, 1, 39, 34, 664));
  const plus = nov12.change.diff.filter((d) => d.op === '+').map((d) => d.text);
  assert.deepEqual(plus, ['Step two, with replies.', 'Step three: follow up on replies.']);
  assert.ok(!nov12.change.diff.some((d) => d.text?.includes('and follow up')), 'not the later run');
});

test('a created skill is all new; an archived one is still readable; bad names are refused', () => {
  const s = new Skills({ root: R });
  const fresh = s.get('fresh-skill', { atMs: Date.now() });
  assert.equal(fresh.change.created, true);
  assert.deepEqual(fresh.change.diff.filter((d) => d.op !== '+'), []);
  const gone = s.get('gone');
  assert.equal(gone.archived, true);
  assert.equal(gone.change.archived, true);
  assert.throws(() => s.get('../etc'), { status: 400 });
  assert.throws(() => s.get('.archive'), { status: 400 });
  assert.throws(() => s.get('nope'), { status: 404 });
});

test('GET /api/v1/skills/:name is the owner\'s', async () => {
  const crypto = await import('node:crypto');
  const { openDb, Store } = await import('../src/db.js');
  const { Auth, totpAt } = await import('../src/auth.js');
  const { Bridge } = await import('../src/bridge.js');
  const { buildServer } = await import('../src/server.js');
  const { loadConfig } = await import('./test-config.js');
  const { FakeOpenClaw } = await import('./fake-openclaw.js');
  const SECRET = Buffer.from('12345678901234567890');
  const config = loadConfig({ SUSLIK_SECRET_KEY: crypto.randomBytes(32).toString('hex'), SUSLIK_DATA_DIR: fs.mkdtempSync(path.join(os.tmpdir(), 'suslik-s-')), SUSLIK_BOT_TOKEN: 'x' });
  const db = openDb(':memory:');
  const store = new Store(db);
  const auth = new Auth({ db, config });
  auth.setPassword('owner password 123');
  auth.setTotpSecret(SECRET);
  const app = buildServer({ config, auth, bridge: new Bridge({ store, oc: new FakeOpenClaw(), config }), store, skills: new Skills({ root: R }) });
  assert.equal((await app.inject({ method: 'GET', url: '/api/v1/skills/fresh-skill' })).statusCode, 401);
  const login = await app.inject({ method: 'POST', url: '/api/v1/auth/login', payload: { password: 'owner password 123', totp: totpAt(SECRET, Math.floor(Date.now() / 30_000)) } });
  const h = { authorization: `Bearer ${login.json().token}` };
  const at = Date.UTC(2026, 10, 12, 1, 40, 30);
  const r = await app.inject({ method: 'GET', url: `/api/v1/skills/community-people-scouting?at=${at}`, headers: h });
  assert.equal(r.statusCode, 200);
  assert.equal(r.json().change.at, Date.UTC(2026, 10, 12, 1, 39, 34, 664));
  assert.equal((await app.inject({ method: 'GET', url: '/api/v1/skills/nope', headers: h })).statusCode, 404);
  assert.equal((await app.inject({ method: 'GET', url: '/api/v1/skills/..%2Fx', headers: h })).statusCode, 400);
});
