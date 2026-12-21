// SPDX-License-Identifier: AGPL-3.0-only
// The approver chain as the asker page replays it (stack/public/asker/lib.js `replayApprovers`; PROTOCOL.md §4): the
// committed forms desk-gate serves, never the files with the owner's time and counter in them. The page has no clock,
// so the two changes that wait, the recovery key's revocation of a device and a rotation of that key, count at once, as
// a hold that a cancel in the chain ends: the key counts again from there, not for what it signed on a head between.
// A record signed in a batch of decisions is applied by no reader, and a record signed by a key revoked before it fails
// the chain. The shared vectors every chain reader replays (frontdesk/vectors/approvers-fold.json) go through it step
// by step, and each step where the page must differ, for lack of times, is named below. Then each of those guards is
// broken in turn in a copy of lib.js, and these same expectations must fail. No browser: node, and chains built by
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
                                      [new URL("./chain_cases.py", import.meta.url).pathname],
                                      { encoding: "utf8", maxBuffer: 1 << 28 }));
const { fold: FOLD, ...CHAINS } = CASES;

// The steps the writer refuses by what the page is not given or does not read, and that the page therefore takes. None
// reaches it from an honest desk-core, and each needs the signature of one of the owner's own keys.
const TAKEN = {
  "a provisional or young device's revocation or cancel": [10, 12, 14, 25, 37, 54],
  "a cancel of what has taken effect": [42, 59, 87],
  "the old recovery key after its rotation took effect: held, so it only narrows": [60, 134],
  "a device whose key is no point of the curve: the page loads a key only to check a signature": [77],
  "device keys, audit keys and wraps, which the page has no use for and does not read": [
    139, 140, 141, 142, 143, 145, 146, 147, 148, 149, 150, 158, 159, 162, 163],
  "signed out of order or too far from the writer's clock": [16, 63, 64, 65, 69, 91, 107, 108, 110, 111, 112, 113, 117,
                                                              118, 121, 124, 125, 128],
};
// The keys the page judges otherwise than the chain after a step: the new recovery key counts from the rotation on and
// the old one not at all, instead of from a day later; `late`, which the old recovery key added in that day, is held.
const ROTATING = { 0: "recovery recovery0", 50: "recovery recovery2", 53: "found3 recovery recovery2", 57: "recovery recovery3",
                   58: "late recovery recovery3", 123: "recovery3 recovery4", 127: "recovery3 recovery5",
                   129: "recovery5 recovery6", 130: "recovery5 recovery6", 131: "recovery5 recovery6",
                   132: "recovery5 recovery6", 136: "recovery6 recovery7", 151: "recovery6 recovery8",
                   152: "recovery6 recovery8", 157: "recovery8 recovery9" };
const LATE_FROM = 58, LATE_TO = 100;          // at 101 the chain suspends `late` too

/** The shared vectors through the page's replay: what went otherwise than the chain and the lists above say; `first`:
 *  only the first such step. */
async function foldExpectations(Lib, first = false) {
  const wrong = [];
  const taken = new Set(Object.values(TAKEN).flat());
  const name = Object.fromEntries(Object.entries(FOLD.names).map(([n, k]) => [k, n]));
  const chain = [];
  for (const s of FOLD.steps) {
    if (first && wrong.length) return wrong;
    let got = null, why = "";
    try {
      got = await Lib.replayApprovers(Lib.unb64u(FOLD.genesis), [...chain, s.record]);
    } catch (e) {
      why = e.message;
    }
    const accepted = s.verdict === "accepted";
    if (!!got !== (accepted || taken.has(s.n))) wrong.push(`step ${s.n} (${s.verdict}) ${got ? "taken" : why}: ${s.what}`);
    if (!accepted) continue;
    if (!got) return wrong;                                   // nothing after it can be replayed
    chain.push(s.record);
    const valid = Object.entries(got.approvers).filter(([, a]) => a.revokedAt === null && !a.held.some((h) => h.to === null))
      .map(([k]) => name[k]);
    const differ = [...valid.filter((k) => !s.valid.includes(k)), ...s.valid.filter((k) => !valid.includes(k))].sort().join(" ");
    const want = ROTATING[s.n] ?? (s.n > LATE_FROM && s.n <= LATE_TO ? "late" : "");
    if (differ !== want) wrong.push(`after step ${s.n}: ${differ || "no key"} judged otherwise, not ${want || "none"}`);
  }
  return wrong;
}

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
  for (const [name, c] of Object.entries(CHAINS)) {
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
  await owner(CASES.unsure, "phone", true);
  await owner(CASES.unsure, "laptop", false);
  await owner(CASES.cancel, "phone", true);
  await owner(CASES.waiting, "phone", true);
  await owner(CASES.waiting, "tablet", false);               // added by a key that may be gone by then
  await owner(CASES.cancel, "new_between", false);           // cancelled: the new key is revoked
  await owner(CASES.cancel, "new_after", false);
  await owner(CASES.cancel, "old_between", false);           // the old one counts again, from the cancel on
  await owner(CASES.cancel, "old_after", true);
  await owner(CASES.cancel, "tablet", true);
  const core = async (c) => (await replay(c)).components["desk-core"];
  if (!(await core(CASES.rotation)) || (await core(CASES.waiting)) !== undefined)
    wrong.push("a component key set by a recovery key that may be gone");
  await owner(CASES.held, "phone", true);
  await owner(CASES.held, "before", false);                  // a waiting revocation counts at once
  await owner(CASES.held, "held", false);
  await owner(CASES.lifted, "before", true);                 // cancelled: the laptop counts again
  await owner(CASES.lifted, "held", false);                  // not for what it signed in between
  await owner(CASES.lifted, "after", true);
  await owner(CASES.for_good, "phone", true);
  await owner(CASES.for_good, "after", false);
  try {
    await replay({ ...CASES.for_good, records: [...CASES.for_good.records, CASES.for_good.cancelled] });
    wrong.push("a cancel of a device's own revocation taken");
  } catch (e) {
    if (!/a bad cancel/.test(e.message)) wrong.push(`a cancel of a device's own revocation: ${e.message}`);
  }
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

test("the page replays the committed forms, counts every revocation at once, and ends a hold with its cancel", async () => {
  assert.deepEqual(await expectations(L), []);
});

test("the page replays the shared approvers vectors, and differs only where it lacks the times or the keys", async () => {
  assert.ok(FOLD.steps.length > 120);
  assert.deepEqual(await foldExpectations(L), []);
});

// [what, text in lib.js (exactly once), replacement]
const MUTANTS = [
  ["a rotation's revocation pending", "      signer.held.push({ from: seq, to: null, why: seq, unsure: true });\n", ""],
  ["a cancel leaves the new key", "      if (w.nu) approvers[w.nu].revokedAt ??= seq;\n", ""],
  ["a cancel leaves the hold", "if (h.why === b.seq) h.to ??= seq;", "void 0;"],
  ["a cancel ends every hold", "if (h.why === b.seq) h.to ??= seq;", "h.to ??= seq;"],
  ["what was signed under a hold counts after it", "h.to === null || (h.from <= at && at < h.to)", "h.to === null"],
  ["a key under a hold still counts", "h.to === null || (h.from <= at && at < h.to)", "h.to !== null && h.from <= at && at < h.to"],
  ["a held device signs on the chain", "|| [hold, ...more].some((h) => h && !h.unsure))", ")"],
  ["the old recovery key's record breaks the chain", "some((h) => h && !h.unsure))", "some((h) => h))"],
  ["a device the old recovery key adds counts", "held: hold ? [{ ...hold, from: seq }] : [] };", "held: [] };"],
  ["a component key the old recovery key sets counts", "      if (hold) delete components[b.name];\n      else components",
   "      components"],
  ["the recovery key's revocation is for good", '      if (signer.kind === "recovery") {\n        t.held', "      if (false) {\n        t.held"],
  ["a device's revocation may be cancelled", '      if (signer.kind === "recovery") {\n        t.held', "      if (true) {\n        t.held"],
  ["a held device cannot be revoked by another", '(waiting && signer.kind === "recovery")', "waiting"],
  ["the recovery key revokes twice", ' || (waiting && signer.kind === "recovery"))', ")"],
  ["a key that is a list revoked", 'typeof b.key === "string" ? approvers[b.key] : null', "approvers[b.key]"],
  ["a second rotation while one waits", 'if (signer.kind !== "recovery" || hold) throw', 'if (signer.kind !== "recovery") throw'],
  ["the recovery key cancels", 'if (!w || signer.kind !== "hardware" || approvers', "if (!w || approvers"],
  ["a cancel of nothing", "const w = waits.get(b.seq);", 'const w = waits.get(b.seq) ?? { key: r.key };'],
  ["the same cancel twice", "      waits.delete(b.seq);\n", ""],
  ["a device the page is unsure of cancels", "      if (hold) continue;  ", "      "],
  ["a batch's approvers record applied", '    if (r.op === "asks.decide") continue;', ""],
  ["the genesis's file taken", 'const g = committedForm(genesisBytes, GENESIS_COMMITTED, "the genesis");',
   "const g = dcborDecode(genesisBytes);"],
  ["the fingerprint of something else", "const fingerprint = hex(await sha256(genesisBytes));",
   'const fingerprint = hex(await sha256(dcbor(Object.fromEntries(Object.entries(g).filter(([k]) => k !== "C")))));'],
  ["a revoked signer accepted in the replay (J8)",
   "signer.added > ap || signer.revokedAt !== null ||", "signer.added > ap ||"],
  ["a head over the leaf alone", "    head = hex(await sha256(raw));", "    head = hex(await leafHash(leaf));"],
];

test("every guard of the chain replay can fail: each mutant of lib.js is caught", async () => {
  const src = readFileSync(LIB, "utf8");
  const dir = mkdtempSync(join(tmpdir(), "asker-chain-mut-"));
  const survived = [];
  try {
    for (const [i, [what, text, repl]] of MUTANTS.entries()) {
      assert.equal(src.split(text).length, 2, `the mutant's text is in lib.js once: ${what}`);
      const f = join(dir, `lib-${i}.js`);
      writeFileSync(f, src.replace(text, repl));
      const Lib = await import(pathToFileURL(f).href);
      const wrong = await expectations(Lib).catch((e) => [e.message]);
      if (!wrong.length) wrong.push(...await foldExpectations(Lib, true));
      if (wrong.length) console.log(`mutant caught: ${what}: ${wrong.join("; ")}`);
      else survived.push(what);
    }
    assert.deepEqual(survived, [], "no expectation caught these mutants");
  } finally {
    rmSync(dir, { recursive: true, force: true });
  }
});
