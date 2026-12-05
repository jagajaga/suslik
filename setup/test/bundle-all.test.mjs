// SPDX-License-Identifier: AGPL-3.0-only
// Every page module must bundle together: the bundler concatenates them, so a top-level name
// used by two modules is a redeclaration. This imports every export of every src module.
import assert from 'node:assert/strict';
import { readFileSync, readdirSync, rmSync, writeFileSync } from 'node:fs';
import { join } from 'node:path';
import { test } from 'node:test';
import { bundle } from '../build.mjs';

const srcDir = join(import.meta.dirname, '..', 'src');
const EXPORT_NAME = /^export (?:async )?(?:function|const|class) ([A-Za-z0-9_$]+)/gm;
const TEMP_ENTRY = /^zz-(?:all|probe|bundle)-\d+\.js$/;

function entrySource(prerelease) {
  const lines = [], used = [];
  for (const file of readdirSync(srcDir).filter((f) => f.endsWith('.js')).sort()) {
    // Entry files the bundling tests write into src/ for a moment (zz-all-, zz-probe-, zz-bundle-<pid>.js), this
    // one's and those of the test files running beside it: not page modules, and one can be gone by the time it
    // is read (ENOENT, 2026-12-05: gate-host-bundle's zz-probe-*.js under this test on a loaded runner).
    if (TEMP_ENTRY.test(file)) continue;
    if (file === 'prerelease.js' && !prerelease) continue;
    const names = [...readFileSync(join(srcDir, file), 'utf8').matchAll(EXPORT_NAME)].map((m) => m[1]);
    if (names.length === 0) continue;
    lines.push(`import { ${names.join(', ')} } from './${file}';`);
    used.push(...names);
  }
  lines.push(`export const zzAll${process.pid} = [${used.join(', ')}];`);
  return { text: lines.join('\n') + '\n', count: used.length };
}

for (const prerelease of [false, true]) {
  test(`all page modules bundle together (${prerelease ? 'prerelease' : 'release'})`, () => {
    const entry = join(srcDir, `zz-all-${process.pid}.js`);
    const { text, count } = entrySource(prerelease);
    assert.ok(count > 50, `found only ${count} exports`);
    writeFileSync(entry, text);
    try {
      const out = bundle(entry, { prerelease });
      assert.ok(out.includes('function linuxCommand'));
    } finally {
      rmSync(entry, { force: true });
    }
  });
}

test('the page modules are not named like a test\'s entry file, so none is ever left out', () => {
  assert.deepEqual(readdirSync(srcDir).filter((f) => f.startsWith('zz-') && !TEMP_ENTRY.test(f)), []);
});
