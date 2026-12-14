// SPDX-License-Identifier: AGPL-3.0-only
// An owner's answer as the asker page checks it (stack/public/asker/lib.js `verifyAnswer`, `keptHead`; the circles
// design §7.1 step 10): against the approver chain replayed from the pinned genesis, and only on a chain that holds the
// highest approvers head this browser has seen. A gate holding a revoked approver's stolen key can serve a fork as long
// as the real chain, with the revocation left out (the review's H3): that fork is refused, the real chain taken, and
// the stolen key's answer never verifies. A key counts only from where the chain added it, an answer only for the
// pinned asker, and a revocation on the direct path as one in the chain. Then each guard is broken in turn in a copy
// of lib.js, and these same expectations must fail. No browser: node, and chains built by
// tests/asker-page/chain_cases.py.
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
const ASK_SHA256 = CASES.fork.ask_sha256, ASK_ID = CASES.fork.ask_id;

/** Everything the page must conclude about the cases, with lib.js as given: returns what did not hold. */
async function expectations(Lib) {
  const wrong = [];
  const replay = (c, records = c.records) => Lib.replayApprovers(Lib.unb64u(c.genesis), records);
  const F = CASES.fork;
  const real = await replay(F);
  const fork = await replay(F.fork);
  const cut = await replay(F, F.records.slice(0, -1));       // the revocation cut off the end
  const is = (what, got, want) => {
    if (JSON.stringify(got) !== JSON.stringify(want))
      wrong.push(`${what}: ${JSON.stringify(got)}, not ${JSON.stringify(want)}`);
  };
  const answer = async (what, ans, chain, want, extra = {}) => {
    let got;
    try {
      got = await Lib.verifyAnswer(ans, { chain, askId: ASK_ID, askSha256: ASK_SHA256, asker: "as_dana", ...extra });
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

  // the ask it answers, by id as well as by hash (the review's M3): an earlier ask in the same words has the same hash
  await answer("the owner's answer to an earlier ask in the same words", F.answers.earlier_ask, real, "another ask");
  await answer("an answer whose leaf names no ask", F.answers.no_ask_id, real, "shape");
  await answer("an answer whose leaf has a field more", F.answers.extra_field, real, "shape");
  await answer("an answer under another of this page's ids", F.answers.phone, real, "another ask",
               { askId: "ak_friday_1" });
  await answer("an answer under another hash", F.answers.phone, real, "another ask", { askSha256: "0".repeat(64) });
  await answer("an ask this page never kept", F.answers.phone, real, "not mine", { askId: undefined });

  // keys and askers (the review's J1, J4, J5): a key is good only from where the chain added it, an answer only for
  // the asker the page pinned, and a revocation on the direct path counts as one in the chain
  const K = CASES.keys;
  const keys = await replay(K);
  await answer("the second device's answer", K.answers.laptop, keys, "");
  await answer("signed on a head before its key was added (J4)", K.answers.laptop_before_added, keys, "key");
  await answer("the phone's answer", K.answers.phone, keys, "");
  await answer("an answer to another asker (J1)", K.answers.phone_to_bob, keys, "another asker");
  await answer("that answer on that asker's own page", K.answers.phone_to_bob, keys, "", { asker: "as_bob" });
  const direct = (names) => Lib.directRevocations(names.map((n) => K.narrowed[n]), keys);
  is("a revocation on the direct path", [...(await direct(["by_phone"]))], [K.laptop]);
  is("a revocation by a key the chain never had", [...(await direct(["by_stranger"]))], []);
  is("a revocation signed in a batch of decisions", [...(await direct(["in_batch"]))], []);
  is("nothing on the direct path", [...(await Lib.directRevocations(undefined, keys))], []);
  await answer("a key revoked on the direct path (J5)", K.answers.laptop, keys, "revoked",
               { revoked: await direct(["by_stranger", "by_phone"]) });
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
  ["the leaf's ask id unchecked (M3)", "  if (l.ask !== askId || l.ask_sha256 !== askSha256)",
   "  if (l.ask_sha256 !== askSha256)"],
  ["a page leaf of other fields",
   '  if (Object.keys(ans.leaf).sort().join() !== PAGE_KEYS.join()) return "shape";\n', ""],
  ["the leaf's ask hash unchecked", "  if (l.ask !== askId || l.ask_sha256 !== askSha256)", "  if (l.ask !== askId)"],
  ["an answer to an ask this page never kept",
   '  if (!askId || !askSha256 || !asker) return "not mine";\n  if (seenHead', "  if (seenHead"],
  ["an answer to another asker (J1)",
   '  if (l.to?.channel !== "link" || l.to?.asker !== asker) return "another asker";',
   '  if (l.to?.channel !== "link") return "another asker";'],
  ["a key valid before it was added (J4)", '  if (!a || a.added > at) return "key";', '  if (!a) return "key";'],
  ["direct-path revocations ignored (J5)", '    if (typeof b?.key === "string") out.add(b.key);', "    void b;"],
  ["a direct-path revocation of any kind",
   '    const b = await ownerChange(pf, chain, "approvers", "approver.revoke");',
   '    const b = (await verifyOwnerSigned(pf, chain)) === "" ? pf.leaf.body : null;'],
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
