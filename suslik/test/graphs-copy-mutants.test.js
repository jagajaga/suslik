// SPDX-License-Identifier: AGPL-3.0-only
// Every rule of the Graphs cache against graph-tools' read-only copy (src/graphs.js: `not_ready`, `copyPass`, copy
// mode) can fail: each mutant copies src/ and test/ inside the package, breaks one rule in the copy, and
// test/graphs-copy.test.js must then fail.
import { test } from 'node:test';
import assert from 'node:assert/strict';
import { spawnSync } from 'node:child_process';
import fs from 'node:fs';
import path from 'node:path';
import { fileURLToPath } from 'node:url';

const PKG = path.resolve(path.dirname(fileURLToPath(import.meta.url)), '..');
const G = 'src/graphs.js';

const MUTANTS = [
  // 1. the pass id
  ['an answer records the pass it was built after', G, 'body, view, q, pass };', 'body, view, q };'],
  ['an answer from a new pass drops those of the other passes', G, 'for (const [key, e] of this.cache) if (e.pass !== pass) this.cache.delete(key);', ''],
  ['a load in flight across a pass change is not stored', G, 'this.cache.delete(key);\n    this.generation += 1;', 'this.cache.delete(key);'],
  ['a late answer of a pass that is over is not shown', G, "if (pass && pass !== this.pass) throw new GraphsError(503, NOT_READY, { not_ready: 'copy' });", ''],
  // 2. not_ready
  ['not_ready is recognised and passed on as a 503', G, "if (body?.not_ready === 'copy') throw", 'if (false) throw'],
  ['not_ready drops every view from memory', G, 'every cached view dropped`);\n    this.cache.clear();', 'every cached view dropped`);'],
  ['not_ready drops the cache file', G, 'if (this.file) this.removeFile(this.file);', ''],
  ['not_ready stops loads in flight from being stored', G, 'this.cache.clear();\n    this.generation += 1;', 'this.cache.clear();'],
  ['not_ready lets no request wait on a load from before it', G, 'this.generation += 1;\n    this.pending.clear();\n    this.pass = null;', 'this.generation += 1;\n    this.pass = null;'],
  ['not_ready rebuilds nothing', G, 'if (this.generation !== generation) return;', ''],
  // 3. copy mode
  ['GRAPH_READ_ONLY_COPY=1 turns copy mode on', 'src/config.js', "readOnlyCopy: env.GRAPH_READ_ONLY_COPY === '1'", 'readOnlyCopy: false'],
  ['the gateway hands the mode to Graphs', 'src/main.js', '\n  readOnlyCopy: config.graphTools.readOnlyCopy });', ' });'],
  ['copy mode reads and writes no cache file', G, 'this.file = this.copy ? null : file;', 'this.file = file;'],
  ['copy mode removes a cache file left from before', G, 'if (this.copy && file) this.removeFile(file);', ''],
  ['copy mode keeps no answer between requests (so none is ever stale)', G, 'if (this.copy) return entry;', ''],
  ['copy mode peeks nothing', G, 'if (!this.enabled || this.copy) return null;', 'if (!this.enabled) return null;'],
  ['copy mode refuses an answer that names no pass', G, "if (this.copy && !pass) throw this.notReady(view, 'an answer without copyPass');", ''],
];

function runCopy (mutate) {
  const dir = fs.mkdtempSync(path.join(PKG, '.mutant-'));
  try {
    for (const d of ['src', 'assets', 'connectors', 'contracts']) fs.cpSync(path.join(PKG, d), path.join(dir, d), { recursive: true });
    fs.cpSync(path.join(PKG, 'test'), path.join(dir, 'test'), { recursive: true, filter: (p) => !/mutants/.test(path.basename(p)) });
    if (mutate) mutate(dir);
    const env = { ...process.env };
    delete env.NODE_TEST_CONTEXT;
    return spawnSync(process.execPath, ['--test', '--test-timeout=20000', '--test-reporter=tap', path.join(dir, 'test', 'graphs-copy.test.js')],
      { encoding: 'utf8', timeout: 120_000, env });
  } finally {
    fs.rmSync(dir, { recursive: true, force: true });
  }
}

/**
 * The failures of a TAP run: each `not ok` with its failureType and code. A mutant is caught only by a test that
 * fails on an assertion (ERR_ASSERTION), as in the Python mutants (tests/test_sealed_copy_mutants.py): a copy that
 * does not load, or a test that throws something else, says nothing about the rule.
 */
export function failures (tap) {
  const out = [];
  for (const block of tap.split(/^(?=\s*not ok )/m).filter((b) => /^\s*not ok /.test(b))) {
    const name = block.match(/not ok \d+ - (.*)/)?.[1] ?? '';
    const type = block.match(/failureType: '([^']+)'/)?.[1] ?? '';
    const code = block.match(/code: '([^']+)'/)?.[1] ?? '';
    out.push({ name, type, code });
  }
  return out;
}

export function caught (tap) {
  const f = failures(tap);
  const own = f.filter((x) => x.type !== 'subtestsFailed');   // a suite fails because one of its tests did
  return own.length > 0 && own.every((x) => x.code === 'ERR_ASSERTION');
}

test('only failures on an assertion count as caught', () => {
  const assertion = "not ok 8 - a rule\n  ---\n  failureType: 'testCodeFailure'\n  code: 'ERR_ASSERTION'\n  ...\n";
  const load = "not ok 1 - test/graphs-copy.test.js\n  ---\n  failureType: 'testCodeFailure'\n  code: 'ERR_TEST_FAILURE'\n";
  const thrown = "not ok 3 - a rule\n  ---\n  failureType: 'testCodeFailure'\n  code: 'ERR_INVALID_ARG_TYPE'\n";
  assert.equal(caught(assertion), true);
  assert.equal(caught(load), false);
  assert.equal(caught(thrown), false);
  assert.equal(caught(assertion + load), false);
  assert.equal(caught('ok 1 - all fine\n'), false);
});

test('the unbroken copy passes, so a failing mutant run means the mutant', () => {
  const r = runCopy(null);
  assert.equal(r.status, 0, r.stdout.slice(-2000));
  assert.match(r.stdout, /# pass [1-9]\d*\n# fail 0/);
});

for (const [guard, file, from, to] of MUTANTS) {
  test(`mutant: ${guard}`, () => {
    const r = runCopy((dir) => {
      const f = path.join(dir, file);
      const text = fs.readFileSync(f, 'utf8');
      assert.equal(text.split(from).length, 2, `the mutant's text is in ${file} once: ${from}`);
      fs.writeFileSync(f, text.replace(from, to));
    });
    assert.notEqual(r.status, 0, `no test caught the mutant: ${guard}`);
    assert.ok(caught(r.stdout), `not caught on an assertion: ${JSON.stringify(failures(r.stdout))}`);
  });
}
