// SPDX-License-Identifier: AGPL-3.0-only
// The invite link's owner name in lib.js (cleanInviteName, decodeInviteName, parseInvite's `name`) against the shared
// vectors (frontdesk/vectors/invite_name.json), the ones both apps check their writing against, and mutants of the
// rule, each of which a vector must catch.
import assert from "node:assert/strict";
import { mkdtempSync, readFileSync, rmSync, writeFileSync } from "node:fs";
import { tmpdir } from "node:os";
import { join } from "node:path";
import { test } from "node:test";
import { pathToFileURL } from "node:url";
import * as L from "../../stack/public/asker/lib.js";

const LIB = new URL("../../stack/public/asker/lib.js", import.meta.url);
const V = JSON.parse(readFileSync(new URL("../../frontdesk/vectors/invite_name.json", import.meta.url)));
const F = "ab".repeat(32);

/** What lib does not get right: each case's clean and its encoding, each decode case, and the fragment's `n`. */
function wrong(lib) {
  const out = [];
  for (const c of V.cases) {
    if (lib.cleanInviteName(c.input) !== c.output) out.push(`clean: ${c.why}`);
    if (c.n !== null && (lib.b64u(lib.utf8(c.output)) !== c.n || lib.decodeInviteName(c.n) !== c.output))
      out.push(`n: ${c.why}`);
    const inv = lib.parseInvite(`#i=as_dana&t=AAAAAAAAAAAAAAAAAAAAAA&f=${F}${c.n === null ? "" : `&n=${c.n}`}`);
    if (!inv || inv.name !== c.output) out.push(`link: ${c.why}`);
  }
  for (const d of V.decode) {
    if (lib.decodeInviteName(d.n) !== d.output) out.push(`decode: ${d.why}`);
    const inv = lib.parseInvite(`#i=as_dana&t=AAAAAAAAAAAAAAAAAAAAAA&f=${F}&n=${encodeURIComponent(d.n)}`);
    if (!inv || inv.name !== d.output) out.push(`link: ${d.why}`);              // a bad name never spoils the link
  }
  return out;
}

test("the clean rule and the encoding equal the shared vectors", () => {
  assert.ok(V.cases.length >= 40 && V.decode.length >= 7);
  assert.deepEqual([V.max_clusters, V.max_bytes, V.max_n_chars],
                   [L.NAME_MAX_CLUSTERS, L.NAME_MAX_BYTES, L.NAME_MAX_CHARS]);
  assert.deepEqual(wrong(L), []);
});

test("a link without a name opens as before", () => {
  assert.deepEqual(L.parseInvite(`#i=as_dana&t=AAAAAAAAAAAAAAAAAAAAAA&f=${F}`),
                   { asker: "as_dana", token: "AAAAAAAAAAAAAAAAAAAAAA", fingerprint: F, name: null });
  assert.equal(L.parseInvite(`#i=as_dana&t=AAAA&f=${F}&n=QWxleA`), null);   // a name never rescues a bad link
});

// [what, text in lib.js (exactly once), replacement]
const MUTANTS = [
  ["bidi controls kept", "\\u061C\\u200E\\u200F\\u202A-\\u202E\\u2066-\\u2069]/gu", "]/gu"],
  ["only one bidi control dropped", "\\u202A-\\u202E", "\\u202E"],
  ["controls kept", "[\\p{Cc}\\p{Zl}\\p{Zp}", "[\\p{Zl}\\p{Zp}"],
  ["line and paragraph separators kept", "\\p{Cc}\\p{Zl}\\p{Zp}", "\\p{Cc}"],
  ["no trim", '.replace(NAME_TRIM, "")', ""],
  ["trimmed before dropping", 's.replace(NAME_DROP, "").replace(NAME_TRIM, "")',
   's.replace(NAME_TRIM, "").replace(NAME_DROP, "")'],
  ["JS's trim (drops the BOM too)", '.replace(NAME_TRIM, "")', ".trim()"],
  ["cut by code points, not clusters", 'for (const { segment } of new Intl.Segmenter("und", { granularity: "grapheme" }).segment(t)) {',
   "for (const segment of t) {"],
  ["no cluster cut", "    if (out.length === NAME_MAX_CLUSTERS) break;\n", ""],
  ["no byte cap", "  while (out.length && utf8(out.join(\"\")).length > NAME_MAX_BYTES) out.pop();\n", ""],
  ["an empty name kept", 'return out.length ? out.join("") : null;', 'return out.join("");'],
  ["a name too long to read read anyway", " || n.length > NAME_MAX_CHARS", ""],
  ["bytes that are not UTF-8 read loosely", "{ fatal: true, ignoreBOM: true }", "{ ignoreBOM: true }"],
  ["a leading BOM eaten by the decoder", "{ fatal: true, ignoreBOM: true }", "{ fatal: true }"],
  ["the link's name taken uncleaned", "name: decodeInviteName(p.get(\"n\"))",
   "name: p.get(\"n\") ? new TextDecoder().decode(unb64u(p.get(\"n\"))) : null"],
];

test("each mutant of the rule gets a vector wrong", async () => {
  const src = readFileSync(LIB, "utf8");
  const dir = mkdtempSync(join(tmpdir(), "asker-name-"));
  try {
    for (const [i, [what, text, repl]] of MUTANTS.entries()) {
      assert.equal(src.split(text).length, 2, `the mutant's text is in lib.js once: ${what}`);
      const f = join(dir, `lib-${i}.mjs`);
      writeFileSync(f, src.replace(text, repl));
      let got;
      try {
        got = wrong(await import(pathToFileURL(f).href));
      } catch (e) {
        got = [String(e)];
      }
      assert.notDeepEqual(got, [], `no vector caught the mutant: ${what}`);
    }
  } finally {
    rmSync(dir, { recursive: true, force: true });
  }
});
