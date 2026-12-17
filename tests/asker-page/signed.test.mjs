// SPDX-License-Identifier: AGPL-3.0-only
// What the owner signs for the asker page outside an answer (stack/public/asker/lib.js `ownerChange`, `ownerWords`,
// `confirmNonce`): his display name, his holding reply and a device's confirmation nonce. Each is taken only as a
// `change` leaf of its own chain and op, signed in a change envelope, never inside a decision, by a valid key; the
// name is cleaned by the invite name's rule (frontdesk/vectors/invite_name.json). A record of another kind, signed
// correctly, is not taken (the review's L3). Then each guard is broken in turn in a copy of lib.js, and these same
// expectations must fail. No browser: node, and records built by tests/asker-page/chain_cases.py.
import assert from "node:assert/strict";
import { execFileSync } from "node:child_process";
import { mkdtempSync, readFileSync, rmSync, writeFileSync } from "node:fs";
import { tmpdir } from "node:os";
import { join } from "node:path";
import { test } from "node:test";
import { pathToFileURL } from "node:url";
import * as L from "../../stack/public/asker/lib.js";

const LIB = new URL("../../stack/public/asker/lib.js", import.meta.url);
const CASES = JSON.parse(execFileSync(process.env.ASKER_PYTHON || "python3",
                                      [new URL("./chain_cases.py", import.meta.url).pathname], { encoding: "utf8" }));
const C = CASES.words;
const LONG = "Bartholomew Fitzwilliam Montgomery-Abernathy, Keeper of the Invented Shire Lighthouse";
const CRED = "ab".repeat(32);

/** Everything the page must conclude about the records, with lib.js as given: returns what did not hold. */
async function expectations(Lib) {
  const wrong = [];
  const chain = await Lib.replayApprovers(Lib.unb64u(C.genesis), C.records);
  const f = C.forms;
  const is = (what, got, want) => {
    if (JSON.stringify(got) !== JSON.stringify(want))
      wrong.push(`${what}: ${JSON.stringify(got)}, not ${JSON.stringify(want)}`);
  };
  const words = async (names, lang = "en") => Lib.ownerWords(names.map((n) => f[n]), chain, lang);

  // the name: cleaned as a link's name is, and only from an owner.name change of the release chain
  is("the name, cleaned", (await words(["name"])).name, "Alex");
  is("a long name, cut at 64 clusters", (await words(["name_long"])).name, LONG.slice(0, 64));
  is("a right-to-left name, as written", (await words(["name_rtl"])).name, "אלכס 2");
  is("a name nothing is left of", (await words(["name_empty"])).name, null);
  is("a name nothing is left of keeps the last", (await words(["name", "name_empty"])).name, "Alex");
  for (const bad of ["name_stranger", "name_in_batch", "name_in_card", "name_askers", "name_text_leaf",
                     "name_as_wording", "holding_as_name"])
    is(`the name from ${bad}`, (await words(["name", bad])).name, "Alex");
  is("a revoked key's name", (await Lib.ownerWords([f.name], chain, "en", new Set([f.name.key]))).name, null);

  // the holding reply: a wording.set of the release chain, in the page's language
  const reply = "Thanks, {owner} will see this soon.";
  is("the holding reply", (await words(["holding"])).holding, reply);
  is("the holding reply in another language", (await words(["holding_ru"])).holding, null);
  is("the holding reply in Russian", (await words(["holding_ru"], "ru")).holding, reply);
  is("the holding reply signed in a batch", (await words(["holding_in_batch"])).holding, null);
  is("nothing signed", await words([]), { name: null, holding: null });

  // the nonce: an asker.nonce of the askers chain, for this asker and this browser's key
  const nonce = (n, asker = "as_dana", cred = CRED) => Lib.confirmNonce(f[n], chain, asker, cred);
  is("the nonce", await nonce("nonce"), "AAECAwQFBgc");
  is("the nonce for another asker", await nonce("nonce", "as_bob"), null);
  is("the nonce for another key", await nonce("nonce", "as_dana", "cd".repeat(32)), null);
  for (const bad of ["nonce_release", "nonce_in_batch", "nonce_as_confirm", "nonce_text_leaf", "nonce_stranger"])
    is(`the nonce from ${bad}`, await nonce(bad), null);
  is("no nonce at all", await Lib.confirmNonce(null, chain, "as_dana", CRED), null);
  return wrong;
}

test("the owner's name, wording and nonce are taken only from records of their own kind", async () => {
  assert.deepEqual(await expectations(L), []);
});

// [what, text in lib.js (exactly once), replacement]
const MUTANTS = [
  ["any leaf type", '  if (!l || l.t !== "change" || l.chain', "  if (!l || l.chain"],
  ["any chain", " || l.chain !== chainName || ", " || "],
  ["any op", " || l.op !== op || typeof pf.op", " || typeof pf.op"],
  ["a change signed in a decision", "      DECIDE_OPS.has(pf.op) || !l.body", "      !l.body"],
  ["the signature unchecked", '  return (await verifyOwnerSigned(pf, chain, revoked)) === "" ? l.body : null;',
   "  return l.body;"],
  ["the name not cleaned", "const clean = n ? cleanInviteName(n.name) : null;",
   'const clean = n && typeof n.name === "string" ? n.name : null;'],
  ["the holding reply in any language", "if (w && w.lang === lang && ", "if (w && "],
  ["the nonce for any asker", "  return b && b.asker === asker && ", "  return b && "],
  ["the nonce for any key", " && b.cred_sha256 === credSha256 && ", " && "],
];

test("every guard of the owner's words and nonce can fail: each mutant of lib.js is caught", async () => {
  const src = readFileSync(LIB, "utf8");
  const dir = mkdtempSync(join(tmpdir(), "asker-signed-mut-"));
  try {
    for (const [i, [what, text, repl]] of MUTANTS.entries()) {
      assert.equal(src.split(text).length, 2, `the mutant's text is in lib.js once: ${what}`);
      const f = join(dir, `lib-${i}.js`);
      writeFileSync(f, src.replace(text, repl));
      const wrong = await expectations(await import(pathToFileURL(f).href));
      assert.notDeepEqual(wrong, [], `no expectation caught the mutant: ${what}`);
      console.log(`mutant caught: ${what}: ${wrong.join("; ")}`);
    }
  } finally {
    rmSync(dir, { recursive: true, force: true });
  }
});
