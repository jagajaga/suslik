// SPDX-License-Identifier: AGPL-3.0-only
// Every guard of Memory ▸ Contours (src/contours.js) can fail: each mutant copies src/ and test/ inside the package (so
// its dependencies resolve), breaks one rule in the copy of src/contours.js, and test/contours.test.js must then fail.
import { test } from 'node:test';
import assert from 'node:assert/strict';
import { spawnSync } from 'node:child_process';
import fs from 'node:fs';
import path from 'node:path';
import { fileURLToPath } from 'node:url';

const PKG = path.resolve(path.dirname(fileURLToPath(import.meta.url)), '..');

const MUTANTS = [
  ['merge keeps never_out of either', 'a.never_out || b.never_out ? 1 : 0', 'b.never_out ? 1 : 0'],
  ['merge allows quoting only if both did', 'a.quotable_ok && b.quotable_ok ? 1 : 0', 'a.quotable_ok || b.quotable_ok ? 1 : 0'],
  ['merge voids both contours\' marks', 'this.voidMarks([a.id, b.id]);', ''],
  ['a split never inherits quotable_ok', ".run(newId('ct_'), p.name, p.description, rank, p.never_out, 0, p.separate_storage, seq, 'split', at, at);", ".run(newId('ct_'), p.name, p.description, rank, p.never_out, a.quotable_ok, p.separate_storage, seq, 'split', at, at);"],
  ['merge keeps separate_storage of either', 'a.separate_storage || b.separate_storage ? 1 : 0', 'b.separate_storage ? 1 : 0'],
  ['a split keeps separate_storage', 'separate_storage: !!a.separate_storage }', 'separate_storage: false }'],
  ['defs publish separate_storage', 'separate_storage: !!c.separate_storage,', 'separate_storage: false,'],
  ['an old store gains separate_storage', "this.db.exec('ALTER TABLE contour ADD COLUMN separate_storage INTEGER NOT NULL DEFAULT 0');", ''],
  ['the switch is hidden without the keyring', "return id !== 'separate_storage' || this.keyring || !!c[id];", 'return true;'],
  ['a contour already locked away shows its switch', "return id !== 'separate_storage' || this.keyring || !!c[id];", "return id !== 'separate_storage' || this.keyring;"],
  ['locking away is refused without the keyring', 'if (on && !this.keyring) throw', 'if (false) throw'],
  ['a new contour is not locked away without the keyring', '    this.mayLock(add.some((c) => c.separate_storage));\n', ''],
  ['the help says when nothing is locked away', "id === 'separate_storage' && !this.keyring ? NOT_LOCKED : FLAG_HELP[id]", 'FLAG_HELP[id]'],
  ['the help says notes are not covered', ' Your notes are not covered: they stay readable in your vault, on your devices and to your assistant.', ''],
  ['no badge says locked away without the keyring', "c[id] && (id !== 'separate_storage' || this.keyring)", 'c[id]'],
  ['a merge without the keyring promises no key', 'narrows.push(this.keyring ?', 'narrows.push(true ?'],
  ['the settings say whether the keyring runs', 'bearerFile, keyring, log });', 'bearerFile, log });'],
  ['a stale version is refused', 'if (Number(v) !== c.version) throw', 'if (false) throw'],
  ['a new description raises the version', "const version = c.version + (set.description != null ? 1 : 0);", 'const version = c.version;'],
  ['a later contour queues every item', "? 'add' : 'proposal';", "? 'proposal' : 'proposal';"],
  ['statements are about him only', 'if (check.names_someone) throw', 'if (false) throw'],
  ['a quote of a fact about someone else is refused', "if (a.do === 'quote' && !r.quote?.ok)", 'if (false)'],
  ['an answer to a changed item is stale', 'if (!r || !r.current) { stale.push(a.ref); continue; }', 'if (!r) { stale.push(a.ref); continue; }'],
  ['the changes chain', '.run(seq, op, JSON.stringify(body), by, at, h.hash, sha(', '.run(seq, op, JSON.stringify(body), by, at, GENESIS, sha('],
  ['the log keeps statements out', "this.change('statement.add', { text: sha(s.text),", "this.change('statement.add', { text: s.text,"],
  ['a deleted floor contour unconfirms the source', '.filter((f) => JSON.parse(f.contours).some((id) => !live.has(this.resolve(id)))).map((f) => f.source));', '.filter(() => false).map((f) => f.source));'],
  ['an automatic part is added once', "if (!AUTO_ID.test(id) || have.has(id) ||", 'if (!AUTO_ID.test(id) ||'],
  ['an automatic part comes with every flag off', "VALUES (?, ?, ?, ?, 0, 0, 0, 1, ?, 'auto', ?, ?)", "VALUES (?, ?, ?, ?, 0, 1, 0, 1, ?, 'auto', ?, ?)"],
  ['the page adds the automatic parts', '    this.syncAuto();\n', ''],
  ['an automatic part needs a kind', '      if (!PART_KINDS.includes(p.kind)) continue;\n', ''],
  ['an automatic part keeps its kind', "this.db.prepare('INSERT OR REPLACE INTO auto_kind (id, kind) VALUES (?, ?)').run(c.id, c.kind);", ''],
  ['the page gives an automatic part its kind', '      ...(kind ? { kind } : {}),\n', ''],
  ['automatic parts stay under the cap', ' || live.length + add.length >= MAX_CONTOURS) continue;', ') continue;'],
  ['an automatic part with a name he uses is skipped', '      if (names.has(folded)) continue;\n', ''],
  ['only the owner', "if (req.device.user_id !== 1) return reply.code(403)", 'if (false) return reply.code(403)'],
];

function runCopy (mutate) {
  const dir = fs.mkdtempSync(path.join(PKG, '.mutant-'));
  try {
    for (const d of ['src', 'assets', 'connectors']) fs.cpSync(path.join(PKG, d), path.join(dir, d), { recursive: true });
    fs.cpSync(path.join(PKG, 'test'), path.join(dir, 'test'), { recursive: true, filter: (p) => !/mutants/.test(path.basename(p)) });
    if (mutate) mutate(path.join(dir, 'src', 'contours.js'));
    // a test runner of its own, reporting in TAP (inside node --test a child would otherwise report to this one)
    const env = { ...process.env };
    delete env.NODE_TEST_CONTEXT;
    return spawnSync(process.execPath, ['--test', '--test-reporter=tap', path.join(dir, 'test', 'contours.test.js')], { encoding: 'utf8', timeout: 120_000, env });
  } finally {
    fs.rmSync(dir, { recursive: true, force: true });
  }
}

test('the unbroken copy passes, so a failing mutant run means the mutant', () => {
  const r = runCopy(null);
  assert.equal(r.status, 0, r.stdout.slice(-2000));
  assert.match(r.stdout, /# pass [1-9]\d*\n# fail 0/);
});

for (const [guard, from, to] of MUTANTS) {
  test(`mutant: ${guard}`, () => {
    const r = runCopy((file) => {
      const text = fs.readFileSync(file, 'utf8');
      assert.equal(text.split(from).length, 2, `the mutant's text is in src/contours.js once: ${from}`);
      fs.writeFileSync(file, text.replace(from, to));
    });
    assert.notEqual(r.status, 0, `no test caught the mutant: ${guard}`);
    assert.match(r.stdout, /# fail [1-9]/, `the copy did not run its tests: ${r.stdout.slice(-1000)}`);
  });
}
