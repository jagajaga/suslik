// SPDX-License-Identifier: AGPL-3.0-only
// lib.js's plural(lang, n) against the plural vectors (CLDR cardinal rules, integers; en one/other, ru one/few/many),
// what it does with a language it has no rule for, and mutants of its rules, each of which a vector must catch.
// The vectors are frontdesk/plural_vectors.json, the ones desk-core's words are checked against too.
import assert from "node:assert/strict";
import { mkdtempSync, readFileSync, rmSync, writeFileSync } from "node:fs";
import { tmpdir } from "node:os";
import { join } from "node:path";
import { test } from "node:test";
import { pathToFileURL } from "node:url";
import * as L from "../../stack/public/asker/lib.js";

const LIB = new URL("../../stack/public/asker/lib.js", import.meta.url);
const VECTORS = JSON.parse(readFileSync(new URL("../../frontdesk/plural_vectors.json", import.meta.url)));

function wrong(lib) {
  const out = [];
  for (const [lang, cases] of Object.entries(VECTORS))
    for (const [n, form] of Object.entries(cases))
      if (lib.plural(lang, Number(n)) !== form) out.push(`${lang} ${n}`);
  return out;
}

test("plural forms equal the vectors in every language they cover", () => {
  assert.deepEqual(Object.keys(VECTORS).sort(), ["en", "ru"]);
  for (const cases of Object.values(VECTORS)) assert.ok(Object.keys(cases).length >= 15);
  assert.deepEqual(wrong(L), []);
});

test("no rule, no language or no count is 'other', and nothing throws", () => {
  for (const [lang, n] of [["de", 1], [undefined, 1], ["", 2], [null, 0], ["ru", 1.5], ["en", -1], ["ru", NaN],
                           ["en", "1"], ["ru", 2 ** 60]])
    assert.equal(L.plural(lang, n), "other", `${lang} ${n}`);
});

// [what, text in lib.js (exactly once), replacement]
const MUTANTS = [
  ["en: one for 0 too", 'return n === 1 ? "one" : "other";', 'return n <= 1 ? "one" : "other";'],
  ["ru: 11 is one", "if (d === 1 && h !== 11) return \"one\";", "if (d === 1) return \"one\";"],
  ["ru: 12 to 14 are few", "if (d >= 2 && d <= 4 && !(h >= 12 && h <= 14)) return \"few\";",
   "if (d >= 2 && d <= 4) return \"few\";"],
  ["ru: 5 is few", "d >= 2 && d <= 4 &&", "d >= 2 && d <= 5 &&"],
  ["ru: the rest is other", 'return "many";\n', 'return "other";\n'],
  ["ru: by the whole number, not its last digits", "const d = n % 10, h = n % 100;", "const d = n, h = n;"],
];

test("each mutant of the rules gets a vector wrong", async () => {
  const src = readFileSync(LIB, "utf8");
  const dir = mkdtempSync(join(tmpdir(), "asker-plural-"));
  try {
    for (const [i, [what, text, repl]] of MUTANTS.entries()) {
      assert.equal(src.split(text).length, 2, `the mutant's text is in lib.js once: ${what}`);
      const f = join(dir, `lib-${i}.mjs`);
      writeFileSync(f, src.replace(text, repl));
      assert.notDeepEqual(wrong(await import(pathToFileURL(f).href)), [], `no vector caught the mutant: ${what}`);
    }
  } finally {
    rmSync(dir, { recursive: true, force: true });
  }
});
