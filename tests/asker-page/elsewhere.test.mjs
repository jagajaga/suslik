// SPDX-License-Identifier: AGPL-3.0-only
// Answers on another device of the same asker, against a real desk-gate (stand.py): one browser makes the passkey,
// is confirmed and asks; a second browser holding the same passkey (a synced one, copied between the two virtual
// authenticators) opens the same invite, signs in and sees each of those asks under "Asked on another device".
//   the owner's answer                  shown, from the owner, checked against the id and hash the gate lists
//   an answer the gate reworded         not shown: "couldn't check it"
//   an automatic answer                 not checked there (its parse needs the asking browser's key): a line that
//                                       says it may have come, for the gate's "automatic" is not checked either
//   another asker's genuine answer      not shown: "couldn't check it" (the asker is the invite's, not the answer's)
//   a gate listing every ask twice      each ask shown once
// Then mutants of app.js, each re-pinned in its own copy of the page: each must make a check fail.
import assert from "node:assert/strict";
import { mkdtempSync, rmSync } from "node:fs";
import { tmpdir } from "node:os";
import { join } from "node:path";
import { after, before, test } from "node:test";
import { WIDTHS, chromium, eachMutant, findings, found, mutantPage, pageWithAuthenticator, shot, skip,
         startStand } from "./kit.mjs";

const ELSEWHERE = "Asked on another device · ";
const UNCHECKED = "An answer came, but this page couldn't check it came from";
const AUTO_HERE = "An automatic answer may have come. Check the device you asked from.";
const Q1 = "Are you free for a call on Tuesday afternoon?";
const A1 = "Tuesday at four works.";
const Q2 = "Is Saturday lunch still on?";
const A2 = "Saturday is still on.";
const Q3 = "Can you send me the address?";
const A3 = "It's on the invitation.";

let browser;
before(async () => {
  if (skip) return;
  browser = await chromium.launch();
});
after(async () => browser?.close());

/** The whole run on a fresh stand: returns what went wrong, [] when nothing did. */
async function life(env = {}, pictures = false) {
  const bad = findings(env);
  const stand = await startStand(env);
  const { control } = stand;
  const a = await pageWithAuthenticator(browser, WIDTHS[0]);
  let b = null;
  try {
    // the first browser: passkey, check, three questions, each answered differently
    await a.page.goto(`${stand.base}/${stand.fragment}`);
    await a.page.getByRole("button", { name: "Create a passkey" }).click();
    await a.page.getByText("Waiting for Alex to start the check").waitFor();
    await control("pending");
    await control("confirm");
    await a.page.reload();
    const ask = async (q) => {
      await a.page.locator("#question").fill(q);
      await a.page.getByRole("button", { name: "Send", exact: true }).click();
      await a.page.locator("#asks .card", { hasText: q }).waitFor();
    };
    await ask(Q1);
    await control("answer", { text: A1 });
    await ask(Q2);
    await control("answer", { text: A2, forge: "body" });
    await ask(Q3);
    await control("auto", { text: A3 });
    await a.page.reload();
    await a.page.locator("#asks .card", { hasText: A1 }).waitFor();

    // the second browser: the same passkey, synced; the same invite; "I already have one"
    const { credentials } = await a.cdp.send("WebAuthn.getCredentials", { authenticatorId: a.authenticatorId });
    b = await pageWithAuthenticator(browser, WIDTHS[0]);
    for (const credential of credentials)
      await b.cdp.send("WebAuthn.addCredential", { authenticatorId: b.authenticatorId, credential });
    await b.page.goto(`${stand.base}/${stand.fragment}`);
    await b.page.getByRole("button", { name: "I already have one" }).click();
    const cards = b.page.locator("#asks .card");
    await cards.first().waitFor({ timeout: 15000 });
    await b.page.waitForFunction(() => document.querySelectorAll("#asks .card").length >= 3, null, { timeout: 15000 })
      .catch(() => {});
    const texts = await cards.allInnerTexts();
    if (texts.length !== 3) bad.push(`${texts.length} cards, not 3: ${JSON.stringify(texts)}`);
    for (const t of texts) if (!t.startsWith(ELSEWHERE)) bad.push(`label: ${t.split("\n")[0]}`);
    for (const q of [Q1, Q2, Q3]) if (texts.some((t) => t.includes(q))) bad.push(`question text shown: ${q}`);
    const [t1 = "", t2 = "", t3 = ""] = texts;
    if (!(t1.includes("From Alex") && t1.includes(A1))) bad.push(`the owner's answer: ${t1}`);
    if (t2.includes("Free all week") || !t2.includes(UNCHECKED)) bad.push(`the reworded answer: ${t2}`);
    if (t3.includes(A3) || t3.includes(UNCHECKED) || !t3.includes(AUTO_HERE)) bad.push(`the automatic answer: ${t3}`);
    if (pictures) await shot(b.page, "elsewhere");

    // the owner's genuine answer to another asker, listed as one more ask of this one: refused
    const refusedBefore = await b.page.getByText(UNCHECKED).count();
    const { forged } = await control("gate_forge", { case: "owner_asker_extra" });
    await b.page.reload();
    await b.page.waitForFunction(() => document.querySelectorAll("#asks .card").length >= 4, null, { timeout: 15000 })
      .catch(() => {});
    if (await b.page.getByText(forged).count()) bad.push(`another asker's answer shown: ${forged}`);
    const refusedAfter = await b.page.getByText(UNCHECKED).count();
    if (refusedAfter !== refusedBefore + 1) bad.push(`another asker's answer: ${refusedAfter - refusedBefore} more refused`);
    await control("gate_forge", { case: "off" });

    // a gate listing every ask twice: each still once
    await control("repeat", { on: true });
    await b.page.reload();
    await cards.first().waitFor({ timeout: 15000 });
    await b.page.waitForTimeout(500);
    const again = await cards.count();
    if (again !== 3) bad.push(`${again} cards with every ask listed twice`);
  } catch (e) {
    try {
      return found(e);
    } catch {
      // not a finding but a broken run: what the stand said, for a control that fails says nothing of why
      console.log(`the stand's log:\n${stand.log().slice(-4000)}`);
      throw e;
    }
  } finally {
    await control("repeat", { on: false }).catch(() => {});
    await a.ctx.close();
    await b?.ctx.close();
    stand.p.kill();
  }
  return bad;
}

test("an answer to an ask sent from another device shows, checked, on this one", { skip, timeout: 120000 },
     async () => {
       assert.deepEqual(await life({}, true), []);
     });

// [what, text in app.js (exactly once), replacement]. Not here, for no page can tell them apart: the seen head
// dropped from the call (loadChain has already refused a chain without that head, so the chain checked here always
// holds it; lib.js's own check is caught in other_device.test.mjs), and the own ids emptied (the call is made only
// for an ask this browser did not send).
const MUTANTS = [
  ["another device's ask labelled as this browser's", 'say(mine ? "you_asked" : "asked_elsewhere",',
   'say("you_asked",'],
  ["another device's answers not checked", "      if (mine) why = auto ?", "      if (true) why = auto ?"],
  ["another device's automatic answer read as unchecked", '    if (!mine && why === "auto") {',
   "    if (false) {"],
  ["another asker's answer checked against its own asker",
   "why = await L.verifyOtherDevice(item, { chain, asker: store.asker,",
   "why = await L.verifyOtherDevice(item, { chain, asker: item.answer?.leaf?.to?.asker,"],
  ["an ask listed twice shown twice", "(doc.asks || []).filter((a) => !seen.has(a.id) && seen.add(a.id))",
   "(doc.asks || [])"],
];

test("each mutant of the other-device answers is caught", { skip, timeout: 300000 }, async () => {
  const dir = mkdtempSync(join(tmpdir(), "asker-elsewhere-mut-"));
  try {
    await eachMutant(MUTANTS, 2, async ([what, text, repl], i) => {
      const bad = await life({ ASKER_PAGE_DIR: mutantPage(join(dir, String(i)), what, text, repl) });
      assert.ok(bad.length > 0, `no check caught the mutant: ${what}`);
      console.log(`mutant caught: ${what}: ${bad.join("; ")}`);
    });
  } finally {
    rmSync(dir, { recursive: true, force: true });
  }
});
