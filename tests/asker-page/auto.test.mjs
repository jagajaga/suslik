// SPDX-License-Identifier: AGPL-3.0-only
// Phase 3's automatic answers as the asker page checks them (stack/public/asker/lib.js `verifyAuto`; the circles
// design §7.2, §19 phase 3): what a real desk-gate delivers verifies against the approver chain it serves; copies
// signed correctly but outside the owner's switch, or tampered on the way, do not. Then every guard of verifyAuto is
// broken in turn in a copy of lib.js, and these same expectations must fail. No browser: node and the stand.
import assert from "node:assert/strict";
import { mkdtempSync, readFileSync, rmSync, writeFileSync } from "node:fs";
import { tmpdir } from "node:os";
import { join } from "node:path";
import { after, before, test } from "node:test";
import { pathToFileURL } from "node:url";
import * as L from "../../stack/public/asker/lib.js";
import { startStand } from "./kit.mjs";

const LIB = new URL("../../stack/public/asker/lib.js", import.meta.url);
let stand, doc;
const vectors = {};
const clone = (v) => JSON.parse(JSON.stringify(v));

before(async () => {
  stand = await startStand();
  vectors.good = await stand.control("auto_vector");
  for (const variant of ["flag", "noauto", "row", "intent", "uncovered", "parse", "two_circles"])
    vectors[variant] = await stand.control("auto_vector", { variant });
  // after every switch the stand signed, so the chain holds them all
  doc = await (await fetch(`${stand.base}/v1/approvers`)).json();
});

after(() => stand?.p.kill());

// Everything the page must conclude about the vectors, with lib.js as given: returns what did not hold.
async function expectations(Lib) {
  const wrong = [];
  const chain = await Lib.replayApprovers(Lib.unb64u(doc.genesis), doc.records || []);
  const check = async (what, answer, h, want, extra = {}) => {
    let got;
    try {
      got = await Lib.verifyAuto(answer, { chain, askSha256: h, ...extra });
    } catch (e) {
      got = `threw ${e}`;
    }
    if (got !== want) wrong.push(`${what}: ${JSON.stringify(got)}, not ${JSON.stringify(want)}`);
  };
  const { answer, ask_sha256: h } = vectors.good;
  await check("the gate's automatic answer", answer, h, "");
  const tampered = {
    "another ask": [(a) => (a.ask_sha256 = "0".repeat(64)), "another ask"],
    "no body": [(a) => (a.body.text = ""), "shape"],
    "not marked automatic": [(a) => delete a.auto, "shape"],
    "the flag flipped": [(a) => (a.flag.obj.flag = true), "flag"],
    "the flag's auto cleared": [(a) => (a.flag.obj.auto = false), "flag"],
    "the flag by desk-core": [(a) => (a.flag.by = "desk-core"), "flag"],
    "a row changed": [(a) => (a.rows[0].obj.state = "busy"), "rows"],
    "a row from desk-export": [(a) => (a.rows[0].by = "desk-export"), "rows"],
    "the parse changed": [(a) => (a.parse.obj.parse.asks[0].intent = "plans"), "parse"],
    "the parse by the day signer": [(a) => (a.parse.by = "day-signer"), "parse"],
    "the switch turned off": [(a) => (a.switches[0].leaf.body.on = false), "switch"],
    "the switch's signature from elsewhere": [(a) => (a.switches[0].sig = a.parse.sig), "switch signature"],
    "no switch": [(a) => (a.switches = []), "switch"],
    "a switch on an unknown head": [(a) => (a.switches[0].heads_approvers = "f".repeat(64)), "switch head"],
  };
  for (const [what, [tamper, want]] of Object.entries(tampered)) {
    const a = clone(answer);
    tamper(a);
    await check(what, a, h, want);
  }
  await check("a chain served shorter than seen", answer, h, "chain cut", { minSeq: chain.seq + 1 });
  await check("a key revoked on the direct path", answer, h, "switch revoked",
              { revoked: new Set([answer.switches[0].key]) });
  for (const [variant, want] of [["flag", "flag"], ["noauto", "flag"], ["row", "rows"], ["intent", "intent"], ["uncovered", "switch"],
                                 ["parse", "parse"], ["two_circles", "switch"]])
    await check(`signed, but ${variant}`, vectors[variant].answer, vectors[variant].ask_sha256, want);
  // an automatic answer is not an owner-signed one
  if ((await Lib.verifyAnswer(answer, { chain, askSha256: h, asker: "as_dana" })) === "")
    wrong.push("an automatic answer passed as an owner-signed one");
  return wrong;
}

test("an automatic answer from the gate verifies; tampered or outside the switch, it does not", async () => {
  assert.equal(vectors.good.answer.auto, true);
  assert.deepEqual(await expectations(L), []);
});

// (what breaks, text in lib.js, replacement)
const MUTANTS = [
  ["the parse for any ask", " || parse.ask_sha256 !== askSha256", ""],
  ["any signer", "o.by !== signer || ", ""],
  ["component signatures unchecked", "return (await verifyRaw(pub, msg, o.sig)) ? o.obj : null;", "return o.obj;"],
  ["quote intents automatic", "!intents.every((i) => AUTO_INTENTS.has(i))", "false"],
  ["a blocking flag", "flag.flag !== false || ", ""],
  ["a range not cleared to go out automatically", "flag.auto !== true || ", ""],
  ["rows of another person", " || row.person !== flag.person", ""],
  ["a switch that is off", "l.body?.on !== true ||", ""],
  ["switches unsigned", "const why = await verifyOwnerSigned(pf, chain, revoked);", 'const why = "";'],
  ["switches of two circles", 'if (circles.size !== 1) return "switch";', ""],
  ["an intent no switch covers", 'if (!intents.every((i) => on.has(i))) return "switch";', ""],
  ["another ask's answer", 'if (ans.ask_sha256 !== askSha256) return "another ask";', ""],
  ["a cut chain", '  if (chain.seq < minSeq) return "chain cut";\n  if (ans.ask_sha256', "  if (ans.ask_sha256"],
  ["no component keys", "if (typeof pub === \"string\") components[name] = pub;", ";"],
];

test("every guard of verifyAuto can fail: each mutant of lib.js is caught", async () => {
  const src = readFileSync(LIB, "utf8");
  const dir = mkdtempSync(join(tmpdir(), "asker-lib-"));
  try {
    for (const [i, [what, text, repl]] of MUTANTS.entries()) {
      assert.equal(src.split(text).length, 2, `the mutant's text is in lib.js once: ${what}`);
      const f = join(dir, `lib-${i}.mjs`);
      writeFileSync(f, src.replace(text, repl));
      const wrong = await expectations(await import(pathToFileURL(f).href));
      assert.notDeepEqual(wrong, [], `no expectation caught the mutant: ${what}`);
    }
  } finally {
    rmSync(dir, { recursive: true, force: true });
  }
});
