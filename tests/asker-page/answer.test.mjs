// SPDX-License-Identifier: AGPL-3.0-only
// An owner's answer as the asker page checks it (stack/public/asker/lib.js `verifyAnswer`, `keptHead`; the circles
// design §7.1 step 10): against the approver chain replayed from the pinned genesis, and only on a chain that holds the
// highest approvers head this browser has seen. A gate holding a revoked approver's stolen key can serve a fork as long
// as the real chain, with the revocation left out (the review's H3): that fork is refused, the real chain taken, and
// the stolen key's answer never verifies. Then each guard is broken in turn in a copy of lib.js, and these same
// expectations must fail. No browser: node, and chains built by tests/asker-page/chain_cases.py.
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
const ASK_SHA256 = CASES.fork.ask_sha256;

/** Everything the page must conclude about the cases, with lib.js as given: returns what did not hold. */
async function expectations(Lib) {
  const wrong = [];
  const replay = (c, records = c.records) => Lib.replayApprovers(Lib.unb64u(c.genesis), records);
  const F = CASES.fork;
  const real = await replay(F);
  const fork = await replay(F.fork);
  const cut = await replay(F, F.records.slice(0, -1));       // the revocation cut off the end
  const is = (what, got, want) => {
    if (got !== want) wrong.push(`${what}: ${JSON.stringify(got)}, not ${JSON.stringify(want)}`);
  };
  const answer = async (what, ans, chain, want, extra = {}) => {
    let got;
    try {
      got = await Lib.verifyAnswer(ans, { chain, askSha256: ASK_SHA256, asker: "as_dana", ...extra });
    } catch (e) {
      got = `threw ${e}`;
    }
    is(what, got, want);
  };

  // the case is the attack: same genesis, same length, and the fork does not hold the real head
  is("the fork's fingerprint", fork.fingerprint, real.fingerprint);
  is("the fork's length", fork.seq, real.seq);

  // the head this browser keeps: none seen yet, the chain's own; a chain holding the seen head, its own (the larger)
  is("no head seen yet", Lib.keptHead(real, null), real.head);
  is("the same head seen", Lib.keptHead(real, real.head), real.head);
  is("an earlier head seen", Lib.keptHead(real, real.fingerprint), real.head);
  is("a fork after the real head was seen", Lib.keptHead(fork, real.head), null);
  is("a chain cut short after its head was seen", Lib.keptHead(cut, real.head), null);
  is("a head that is no chain's", Lib.keptHead(real, "0".repeat(64)), null);
  is("a head named like an object's own property", Lib.keptHead(real, "constructor"), null);

  // the stolen key's answer on the fork: it verifies there with no head seen (the attack is real) and never once the
  // browser has seen the real head
  await answer("the stolen key on the fork, no head seen", F.fork.answers.stolen, fork, "");
  await answer("the stolen key on the fork", F.fork.answers.stolen, fork, "chain cut", { seenHead: real.head });
  await answer("the stolen key on the real chain", F.fork.answers.stolen, real, "head", { seenHead: real.head });
  // signed before the revocation: revoked on the real chain, and on a chain cut before the revocation once its head
  // was seen
  await answer("signed before the revocation", F.answers.stolen_before, real, "revoked", { seenHead: real.head });
  await answer("on a cut chain, no head seen", F.answers.stolen_before, cut, "");
  await answer("on a cut chain", F.answers.stolen_before, cut, "chain cut", { seenHead: real.head });
  // the owner's own answer on the real chain
  await answer("the owner's answer", F.answers.phone, real, "", { seenHead: real.head });
  await answer("the owner's answer, an earlier head seen", F.answers.phone, real, "", { seenHead: real.fingerprint });
  return wrong;
}

test("a fork without the revocation is refused once the real head was seen; the real chain verifies", async () => {
  assert.deepEqual(await expectations(L), []);
});

// [what, text in lib.js (exactly once), replacement]
const MUTANTS = [
  ["a cut or forked chain not detected (J7)",
   '  if (seenHead !== null && !holdsHead(chain, seenHead)) return "chain cut";\n  const l = ans.leaf;',
   "  const l = ans.leaf;"],
  ["the kept head taken whatever the chain", "  return holdsHead(chain, seenHead) ? chain.head : null;",
   "  return chain.head;"],
  ["the seen head kept over the served one", "  return holdsHead(chain, seenHead) ? chain.head : null;",
   "  return holdsHead(chain, seenHead) ? seenHead : null;"],
  ["any head held", 'return typeof head === "string" && Object.hasOwn(chain.positions, head);',
   "return typeof head === \"string\" && chain.positions[head] !== undefined;"],
  ["a count of records for a head", 'return typeof head === "string" && Object.hasOwn(chain.positions, head);',
   "return chain.seq >= 0;"],
];

test("every guard of the answer check can fail: each mutant of lib.js is caught", async () => {
  const src = readFileSync(LIB, "utf8");
  const dir = mkdtempSync(join(tmpdir(), "asker-answer-mut-"));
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
