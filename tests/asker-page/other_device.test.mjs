// SPDX-License-Identifier: AGPL-3.0-only
// An owner's answer to an ask sent from another device of the same asker (stack/public/asker/lib.js
// `verifyOtherDevice`; the ux-asker-page plan's S4). A confirmed device gets all of its asker's asks from GET /v1/asks,
// but kept the text and hash only of those it sent itself, so for the others it has only the gate's id and hash. The
// answer verifies when the owner signed exactly that id, that hash and this pinned asker, over this text, with a key
// valid on a chain that holds the head this browser has seen and revoked nowhere; so a lying gate can only move a
// genuinely signed answer between this asker's own asks, never forge its text or show another asker's. An ask of this
// browser's own is never checked against the gate's hash, and an automatic answer, whose parse check needs the
// question, stays unchecked. Then each guard is broken in turn in a copy of lib.js, and these same expectations must
// fail. No browser: node, and chains built by tests/asker-page/chain_cases.py.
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
const O = CASES.other;
const clone = (v) => JSON.parse(JSON.stringify(v));

/** Everything the page must conclude about the gate's list items, with lib.js as given: returns what did not hold. */
async function expectations(Lib) {
  const wrong = [];
  const real = await Lib.replayApprovers(Lib.unb64u(O.genesis), O.records);
  const cut = await Lib.replayApprovers(Lib.unb64u(O.genesis), O.records.slice(0, -1));  // the laptop's revocation cut
  const revoked = await Lib.directRevocations(O.narrowed, real);
  const ownIds = new Set([O.own_id]);
  const A = O.answers;
  // a list item as the gate serves it (gate.asks): the ask's id and hash, and the answer
  const item = (answer, id = "ak_elsewhere_1", sha = O.elsewhere_sha256) =>
    ({ id, ask_sha256: sha, received_at: 1, no_answer_after: 2, state: "answered", answer, answered_at: 1,
       visible_until: 2 });
  const check = async (what, it, want, extra = {}) => {
    let got;
    try {
      got = await Lib.verifyOtherDevice(it, { chain: real, asker: "as_dana", ownIds, seenHead: real.head, revoked,
                                              ...extra });
    } catch (e) {
      got = `threw ${e}`;
    }
    if (got !== want) wrong.push(`${what}: ${JSON.stringify(got)}, not ${JSON.stringify(want)}`);
  };

  // the owner's answer to the other device's ask: verifies, also with no head seen yet and with an earlier head seen
  await check("the owner's answer to an ask from another device", item(A.elsewhere), "");
  await check("the same, no head seen yet", item(A.elsewhere), "", { seenHead: null });
  await check("the same, an earlier head seen", item(A.elsewhere), "", { seenHead: real.fingerprint });
  await check("a second ask from another device", item(A.second, "ak_elsewhere_2"), "");

  // what a lying gate can change in the item: the id it lists the answer under, the hash, the text, the answer itself
  await check("an answer listed under another ask's id", item(A.second), "another ask");
  await check("an answer listed under an id it does not name", item(A.elsewhere, "ak_elsewhere_9"), "another ask");
  await check("an answer listed under another hash", item(A.elsewhere, undefined, "0".repeat(64)), "another ask");
  await check("an answer listed under the hash of another question", item(A.elsewhere, undefined, O.own_sha256),
              "another ask");
  await check("an item with no id", item(A.elsewhere, null), "not mine");
  await check("an item with no hash", item(A.elsewhere, undefined, null), "not mine");
  const changed = clone(A.elsewhere);
  changed.body.text = "Yes, and keep it.";
  await check("the text changed", item(changed), "body");
  const noBody = clone(A.elsewhere);
  delete noBody.body;
  await check("no text", item(noBody), "body");
  const person = clone(A.elsewhere);
  person.leaf.to.person = "pe_mallory";
  await check("the signed leaf changed where the page reads nothing", item(person), "signature");
  const channel = clone(A.elsewhere);
  channel.leaf.to.channel = "mail";
  await check("the leaf's channel changed", item(channel), "another asker");
  const otherHead = clone(A.elsewhere);
  otherHead.heads_approvers = real.fingerprint;
  await check("the form's head unlike its leaf's", item(otherHead), "head");
  const forged = clone(A.elsewhere);
  forged.sig = A.second.sig;
  await check("another answer's signature", item(forged), "signature");
  await check("no answer", item(undefined), "shape");
  await check("no item", undefined, "shape");

  // another asker: the owner's answer to bob's ask in the same words, under the same id, never shows on dana's page
  await check("an answer to another asker", item(A.elsewhere_to_bob), "another asker");
  await check("that answer on that asker's own page", item(A.elsewhere_to_bob), "", { asker: "as_bob" });
  await check("no asker pinned", item(A.elsewhere), "not mine", { asker: null });

  // keys: one the chain revoked after it signed, one revoked on the direct path only; a chain cut before the
  // revocation verifies the revoked key's answer only while this browser has not seen the real head
  await check("a key the chain revoked", item(A.laptop), "revoked");
  await check("a key revoked on the direct path", item(A.tablet), "revoked");
  await check("that key with nothing on the direct path", item(A.tablet), "", { revoked: new Set() });
  await check("a revoked key on a cut chain, no head seen", item(A.laptop), "", { chain: cut, seenHead: null });
  await check("a revoked key on a cut chain", item(A.laptop), "chain cut", { chain: cut });
  await check("the owner's answer on a cut chain", item(A.elsewhere), "chain cut", { chain: cut });

  // this browser's own ask: only ever checked against the hash it kept (verifyAnswer), never the gate's
  const own = item(A.own, O.own_id, O.own_sha256);
  await check("an ask this browser sent", own, "own ask");
  await check("no own ids given", item(A.elsewhere), "own asks", { ownIds: undefined });
  await check("own ids as a list", item(A.elsewhere), "own asks", { ownIds: [O.own_id] });
  const ownPath = await Lib.verifyAnswer(A.own, { chain: real, askId: O.own_id, askSha256: O.own_sha256,
                                                  asker: "as_dana", seenHead: real.head, revoked });
  if (ownPath !== "") wrong.push(`the own ask on its own path: ${JSON.stringify(ownPath)}, not ""`);

  // automatic answers: never verified here, even one carrying a genuine owner-signed page form
  await check("an automatic answer", item({ auto: true, ask_sha256: O.elsewhere_sha256, body: { text: "Free." } }),
              "auto");
  await check("a genuine owner's answer marked automatic", item({ ...clone(A.elsewhere), auto: true }), "auto");
  return wrong;
}

test("an answer to another device's ask verifies only as the owner signed it, for this asker and that ask", async () => {
  assert.deepEqual(await expectations(L), []);
});

// [what, text in lib.js (exactly once), replacement]
const MUTANTS = [
  ["own ids not required", '  if (!(ownIds instanceof Set)) return "own asks";\n', ""],
  ["an own ask checked against the gate's hash", '  if (ownIds.has(item.id)) return "own ask";\n', ""],
  ["an automatic answer let through", '  if (item.answer?.auto === true) return "auto";\n', ""],
  ["the ask id taken from the leaf", "askId: item.id, askSha256", "askId: item.answer?.leaf?.ask, askSha256"],
  ["the ask hash taken from the leaf", "askSha256: item.ask_sha256, asker",
   "askSha256: item.answer?.leaf?.ask_sha256, asker"],
  ["the asker taken from the leaf", "askSha256: item.ask_sha256, asker, seenHead",
   "askSha256: item.ask_sha256, asker: item.answer?.leaf?.to?.asker, seenHead"],
  ["the seen head dropped", "asker, seenHead, revoked });", "asker, revoked });"],
  ["direct-path revocations dropped", "asker, seenHead, revoked });", "asker, seenHead });"],
  ["the body unchecked",
   '  if (typeof ans.body?.text !== "string" || (await dhash({ text: ans.body.text })) !== l.body_sha256) return "body";\n',
   ""],
  ["the form's head unlike its leaf's", '  if (l.heads_approvers !== ans.heads_approvers) return "head";\n', ""],
  ["the signature unchecked", '  if (!(await verifyPageForm(pf, a.pub))) return "signature";\n', ""],
  ["a key the chain revoked taken", "  if (a.revokedAt !== null || revoked.has(pf.key) ||",
   "  if (revoked.has(pf.key) ||"],
];

test("every guard of the other device's answer check can fail: each mutant of lib.js is caught", async () => {
  const src = readFileSync(LIB, "utf8");
  const dir = mkdtempSync(join(tmpdir(), "asker-other-mut-"));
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
