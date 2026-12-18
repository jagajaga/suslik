// SPDX-License-Identifier: AGPL-3.0-only
// Every guard of the Mac tools relay can fail: each mutant copies src/ (inside the package, so its dependencies
// resolve), breaks one rule in the copy of src/mac-tools.js, and the guard that holds that rule must then fail.
import { test } from 'node:test';
import assert from 'node:assert/strict';
import fs from 'node:fs';
import path from 'node:path';
import { fileURLToPath, pathToFileURL } from 'node:url';
import { guards } from './mac-tools-guards.js';

const PKG = path.resolve(path.dirname(fileURLToPath(import.meta.url)), '..');

const MUTANTS = [
  // A socket that left OPEN but is not detached yet no longer counts as dropped: its tools vanish before the grace.
  ['a closing Mac keeps its tools listed, and list_changed comes only after the grace', 'const dropped = macs.at(-1)?.[1] || this.gone;', 'const dropped = this.gone;'],
  // The grace cut short: list_changed goes out before its end.
  ['a closing Mac keeps its tools listed, and list_changed comes only after the grace', "this.changed('mac offline'); }, this.graceMs);", "this.changed('mac offline'); }, this.graceMs / 2);"],
];

for (const [guard, from, to] of MUTANTS) {
  test(`mutant: ${guard} (${from.slice(0, 40)}…)`, async () => {
    assert.ok(guards[guard], `no guard named ${guard}`);
    const dir = fs.mkdtempSync(path.join(PKG, '.mutant-'));
    try {
      fs.cpSync(path.join(PKG, 'src'), path.join(dir, 'src'), { recursive: true });
      const file = path.join(dir, 'src', 'mac-tools.js');
      const text = fs.readFileSync(file, 'utf8');
      assert.equal(text.split(from).length, 2, `the mutant's text is in src/mac-tools.js once: ${from}`);
      fs.writeFileSync(file, text.replace(from, to));
      const mod = await import(pathToFileURL(file).href);
      await assert.rejects(Promise.resolve().then(() => guards[guard](mod)), `the guard "${guard}" fails with the rule broken`);
    } finally {
      fs.rmSync(dir, { recursive: true, force: true });
    }
  });
}
