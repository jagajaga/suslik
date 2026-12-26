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
  for (const variant of ["flag", "noauto", "intent", "uncovered", "parse", "two_circles", "person",
                         "parse_asker", "bind_extra", "bind_kind", "bind_asker", "template", "draft_holding",
                         "draft_ask", "draft_asker", "draft_text"])
    vectors[variant] = await stand.control("auto_vector", { variant });
  // after every switch the stand signed, so the chain holds them all
  doc = await stand.control("approvers");
});

after(() => stand?.p.kill());

// Everything the page must conclude about the vectors, with lib.js as given: returns what did not hold.
async function expectations(Lib) {
  const wrong = [];
  const chain = await Lib.replayApprovers(Lib.unb64u(doc.genesis), doc.records || []);
  // what the page pinned itself: its own ask (id, text, hash) and the asker from its invite
  const pins = (v) => ({ askId: v.ask_id, askSha256: v.ask_sha256, ask: v.ask, asker: "as_dana" });
  const check = async (what, answer, v, want, extra = {}) => {
    let got;
    try {
      got = await Lib.verifyAuto(answer, { chain, ...pins(v), ...extra });
    } catch (e) {
      got = `threw ${e}`;
    }
    if (got !== want) wrong.push(`${what}: ${JSON.stringify(got)}, not ${JSON.stringify(want)}`);
  };
  const good = vectors.good;
  const { answer } = good;
  await check("the gate's automatic answer", answer, good, "");
  const tampered = {
    "the gate's ask hash changed": [(a) => (a.ask_sha256 = "0".repeat(64)), ""],      // the page never reads it
    "no body": [(a) => (a.body.text = ""), "shape"],
    "the text changed": [(a) => (a.body.text = "Busy all week."), "body"],
    "no bind": [(a) => delete a.bind, "bind"],
    "no cosig": [(a) => delete a.cosig, "bind"],
    "the bound obj changed": [(a) => (a.bind.obj.at += 1), "bind"],
    "the bound asker changed": [(a) => (a.bind.obj.to.asker = "as_bob"), "bind"],
    "the bind by the co-signer": [(a) => (a.bind.by = "day-signer"), "bind"],
    "the cosig by desk-core": [(a) => (a.cosig.by = "desk-core"), "bind"],
    "desk-core's signature as the cosig": [(a) => (a.cosig.sig = a.bind.sig), "bind"],
    "the co-signer's signature as the bind": [(a) => (a.bind.sig = a.cosig.sig), "bind"],
    "a card's signature as the bind": [(a) => (a.bind.sig = a.parse.sig), "bind"],
    "an extra field beside the binding": [(a) => (a.cosig.obj = a.bind.obj), "bind"],
    "not marked automatic": [(a) => delete a.auto, "shape"],
    "the flag flipped": [(a) => (a.flag.obj.flag = true), "flag"],
    "the flag's auto cleared": [(a) => (a.flag.obj.auto = false), "flag"],
    "the flag by desk-core": [(a) => (a.flag.by = "desk-core"), "flag"],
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
    await check(what, a, good, want);
  }
  await check("a chain without the head this browser saw", answer, good, "chain cut", { seenHead: "f".repeat(64) });
  await check("a chain that holds the head this browser saw", answer, good, "", { seenHead: chain.head });
  await check("a key revoked on the direct path", answer, good, "switch revoked",
              { revoked: new Set([answer.switches[0].key]) });
  // the same signed answer, shown to a page that pinned something else
  await check("an ask this page never kept", answer, good, "not mine", { askId: undefined });
  await check("under another of this page's asks (id)", answer, good, "another ask", { askId: "ak_OTHEROTHEROTHER" });
  await check("under another of this page's asks (hash)", answer, good, "another ask", { askSha256: "0".repeat(64) });
  await check("on another asker's page", answer, good, "another asker", { asker: "as_bob" });
  await check("an ask in another language", answer, good, "another asker", { ask: { ...good.ask, lang: "ru" } });
  await check("an ask from another time zone", answer, good, "another asker",
              { ask: { ...good.ask, tz: "Asia/Tokyo" } });
  await check("this browser's own key differs", answer, good, "another asker", { credSha256: "0".repeat(64) });
  for (const [variant, want] of [["flag", "flag"], ["noauto", "flag"], ["intent", "intent"], ["uncovered", "switch"],
                                 ["parse", "parse"], ["two_circles", "switch"], ["person", "flag"],
                                 ["parse_asker", "another asker"], ["bind_extra", "bind"], ["bind_kind", "bind"],
                                 ["bind_asker", "another asker"], ["template", "draft"], ["draft_holding", "draft"],
                                 ["draft_ask", "draft"], ["draft_asker", "draft"], ["draft_text", "draft"]])
    await check(`signed, but ${variant}`, vectors[variant].answer, vectors[variant], want);
  // never a template: Suslik's written answer is checked, and without it, or changed on the way, it fails; the
  // template form (the day signer's rows, no draft) is refused whatever else is right
  const template = vectors.template.answer;
  for (const [what, [tamper, want]] of Object.entries({
    "the draft by desk-core": [(a) => (a.draft.by = "desk-core"), "draft"],
    "the draft's text changed": [(a) => (a.draft.obj.text = "Busy all week."), "draft"],
    "the draft null": [(a) => (a.draft = null), "draft"],
    "no draft": [(a) => delete a.draft, "draft"],
    "a row beside the draft": [(a) => a.rows.push(clone(template.rows[0])), "rows"],
    "no rows field": [(a) => delete a.rows, "rows"],
  })) {
    const a = clone(answer);
    tamper(a);
    await check(what, a, good, want);
  }
  if (!template.rows.length || template.draft !== undefined) wrong.push("the template vector is not the template form");
  // an automatic answer is not an owner-signed one
  const asOwners = { chain, askId: good.ask_id, askSha256: good.ask_sha256, asker: "as_dana" };
  if ((await Lib.verifyAnswer(answer, asOwners)) === "")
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
  ["a flag for another person", " || flag.person !== o.to.person", ""],
  ["desk-core's binding unverified", 'const o = await verifyComponent(b, BIND_SIGNER, "bind", chain);', "const o = b.obj;"],
  ["the co-signer's binding unverified",
   'if (!o || !(await verifyComponent({ obj: b.obj, sig: c.sig, by: c.by }, AUTO_COSIGNER, "bind", chain)))',
   "if (!o)"],
  ["a binding of another shape", 'if (Object.keys(o).sort().join() !== BIND_FIELDS.join() || o.k !== "auto") return "bind";',
   ""],
  ["the bound ask unchecked", 'if (o.ask !== askId || o.ask_sha256 !== askSha256) return "another ask";', ""],
  ["the bound ask id unchecked", "if (o.ask !== askId || ", "if ("],
  ["the bound asker unchecked", "o.to?.asker !== asker || ", ""],
  ["the bound text unchecked", 'if ((await dhash({ text: ans.body.text })) !== o.body_sha256) return "body";', ""],
  ["the parse's asker unchecked", "if (parse.asker !== asker || ", "if ("],
  ["the parse's lang unchecked", "parse.ask_lang !== ask.lang || ", ""],
  ["the parse's tz unchecked", " || parse.ask_tz !== ask.tz", ""],
  ["the parse's key unchecked", 'if (credSha256 && parse.cred_sha256 !== credSha256) return "another asker";', ""],
  ["an answer to an ask this page never kept", 'if (!askId || !askSha256 || !ask || !asker) return "not mine";', ""],
  ["a switch that is off", "l.body?.on !== true ||", ""],
  ["switches unsigned", "const why = await verifyOwnerSigned(pf, chain, revoked);", 'const why = "";'],
  ["switches of two circles", 'if (circles.size !== 1) return "switch";', ""],
  ["an intent no switch covers", 'if (!intents.every((i) => on.has(i))) return "switch";', ""],
  ["a cut chain", '  if (seenHead !== null && !holdsHead(chain, seenHead)) return "chain cut";\n  const b = ans.bind',
   "  const b = ans.bind"],
  ["no component keys", "if (typeof pub === \"string\") components[name] = pub;", ";"],
  ["an answer with no draft goes", '  if (!draft || draft.k !== "draft" ||',
   '  if (ans.draft === undefined) {} else if (!draft || draft.k !== "draft" ||'],
  ["a draft by any signer", 'const draft = await verifyComponent(ans.draft, "desk-llm-proxy", "draft", chain);',
   "const draft = ans.draft?.obj;"],
  ["a holding reply goes by itself", 'draft.kind !== "answer" || ', ""],
  ["a draft for another ask", "draft.ask_sha256 !== askSha256 ||", ""],
  ["a draft for another asker", "\n      draft.asker !== asker || ", "\n      "],
  ["a draft of another text", " || draft.text !== ans.body.text", ""],
  ["a row beside a draft", " || ans.rows.length) return", ") return"],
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
