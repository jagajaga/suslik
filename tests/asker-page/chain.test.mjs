// SPDX-License-Identifier: AGPL-3.0-only
// The approver chain as the asker page replays it (stack/public/asker/lib.js `replayApprovers`; PROTOCOL.md §4): the
// committed forms desk-gate serves, never the files with the owner's time and counter in them. The page has no clock
// for a recovery rotation's 24-hour delay, so it counts the rotation's revocation of the old key at once, and a cancel
// revokes the new key without bringing the old one back. A record signed in a batch of decisions is applied by no
// reader, and a record signed by a key revoked before it fails the chain. Then each of those guards is broken in turn
// in a copy of lib.js, and these same expectations must fail. No browser: node, and chains built by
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

/** Everything the page must conclude about the cases, with lib.js as given: returns what did not hold. */
async function expectations(Lib) {
  const wrong = [];
  const replay = (c) => Lib.replayApprovers(Lib.unb64u(c.genesis), c.records);
  const owner = async (c, name, want) => {
    let got;
    try {
      got = await Lib.verifyOwnerSigned(c.forms[name], await replay(c));
    } catch (e) {
      got = `the chain refused: ${e.message}`;
    }
    if ((got === "") !== want) wrong.push(`${name}: ${got || "taken"}`);
  };
  for (const [name, c] of Object.entries(CASES)) {
    try {
      const chain = await replay(c);
      if (chain.fingerprint !== c.fingerprint) wrong.push(`${name}: fingerprint ${chain.fingerprint}`);
      if (chain.head !== c.head) wrong.push(`${name}: head ${chain.head}`);
    } catch (e) {
      wrong.push(`${name}: ${e.message}`);
      continue;
    }
    // the files, which keep the owner's time and counter, are not what the page takes
    try {
      await Lib.replayApprovers(Lib.unb64u(c.raw_genesis), c.records);
      wrong.push(`${name}: the genesis's file taken`);
    } catch { /* refused */ }
    if (c.files.length) {
      try {
        await Lib.replayApprovers(Lib.unb64u(c.genesis), c.files);
        wrong.push(`${name}: the records' files taken`);
      } catch { /* refused */ }
    }
  }
  await owner(CASES.empty, "phone", true);
  await owner(CASES.rotation, "phone", true);
  await owner(CASES.rotation, "old_before", false);          // revoked anywhere counts
  await owner(CASES.rotation, "old_after", false);           // the rotation's revocation, at once
  await owner(CASES.rotation, "new_after", true);
  await owner(CASES.cancel, "phone", true);
  await owner(CASES.cancel, "new_after", false);             // cancelled: the new key is revoked
  await owner(CASES.cancel, "old_after", false);             // and the old one stays so
  await owner(CASES.batch, "phone", true);
  await owner(CASES.batch, "stray", false);                  // an approver.add in a batch adds nobody
  // a record signed by a key the chain revoked before it: the whole chain fails; the same record by a valid key not
  try {
    await replay(CASES.keys.revoked_signer);
    wrong.push("a record by a revoked key taken");
  } catch (e) {
    if (!/not signed by a valid approver/.test(e.message)) wrong.push(`a record by a revoked key: ${e.message}`);
  }
  try {
    await replay(CASES.keys.valid_signer);
  } catch (e) {
    wrong.push(`the same record by a valid key: ${e.message}`);
  }
  return wrong;
}

test("the page replays the committed forms and counts every revocation at once", async () => {
  assert.deepEqual(await expectations(L), []);
});

// [what, text in lib.js (exactly once), replacement]
const MUTANTS = [
  ["a rotation's revocation pending", "      signer.revokedAt = seq;                        // at once: the page cannot tell when the delay ends\n", ""],
  ["a cancel leaves the new key", "      if (approvers[rot.nu].revokedAt === null) approvers[rot.nu].revokedAt = seq;\n", ""],
  ["a batch's approvers record applied", '    if (r.op === "asks.decide") continue;', ""],
  ["the genesis's file taken", 'const g = committedForm(genesisBytes, GENESIS_COMMITTED, "the genesis");',
   "const g = dcborDecode(genesisBytes);"],
  ["the fingerprint of something else", "const fingerprint = hex(await sha256(genesisBytes));",
   'const fingerprint = hex(await sha256(dcbor(Object.fromEntries(Object.entries(g).filter(([k]) => k !== "C")))));'],
  ["a revoked signer accepted in the replay (J8)",
   "    if (!signer || signer.added > ap || (signer.revokedAt !== null && signer.revokedAt <= ap))",
   "    if (!signer || signer.added > ap)"],
  ["a head over the leaf alone", "    head = hex(await sha256(raw));", "    head = hex(await leafHash(leaf));"],
];

test("every guard of the chain replay can fail: each mutant of lib.js is caught", async () => {
  const src = readFileSync(LIB, "utf8");
  const dir = mkdtempSync(join(tmpdir(), "asker-chain-mut-"));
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
