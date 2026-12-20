// SPDX-License-Identifier: AGPL-3.0-only
// The highest approvers head the asker page keeps (app.js loadChain, lib.js keptHead; the circles design §7.1 step 10),
// in Chromium: visit 1 sees head N and stores it; a reload reads it back from storage, not memory; visit 2 is served a
// fork as long as the real chain without N (a compromised gate leaving a record out) and verifies nothing on it, the
// stored head unchanged; visit 3 gets the real chain grown past N and takes it, keeping its new head. Then a mutant of
// each line that keeps the head, each re-pinned in its own copy of the page: each must make a check here fail. Only a
// failed check counts as caught; a mutant that breaks the run in any other way fails this test.
import assert from "node:assert/strict";
import { mkdtempSync, rmSync } from "node:fs";
import { tmpdir } from "node:os";
import { join } from "node:path";
import { after, before, test } from "node:test";
import { WIDTHS, chromium, findings, found, mutantPage, pageWithAuthenticator, skip, startStand } from "./kit.mjs";

// the start of the line, which names the owner only when the signed name is verified
const UNCHECKED = "An answer came, but this page couldn't check it came from";
const QUESTION = "Are you free on Friday evening?";
const ANSWER = "Mostly free on Friday evening.";

let browser;
before(async () => {
  if (skip) return;
  browser = await chromium.launch();
});
after(async () => browser?.close());

const kept = (page) => page.evaluate(() => {
  const s = JSON.parse(localStorage.getItem("suslik-asker-v1") || "{}");
  return s.heads?.[s.fingerprint] ?? null;
});

/** Visits 1 to 3 on a fresh stand: what went wrong, [] when nothing did. Throws when the run itself breaks. */
async function visits(env = {}) {
  const bad = findings(env);
  const stand = await startStand(env);
  const { control } = stand;
  const { ctx, page } = await pageWithAuthenticator(browser, WIDTHS[0]);
  // what one visit shows of the answer: its text when the page verified it, the unchecked line when it did not
  const visit = async () => {
    await page.reload();
    const card = page.locator("#asks .card", { hasText: QUESTION });
    await card.getByText(ANSWER).or(card.getByText(UNCHECKED)).first().waitFor();
    return { shown: (await card.getByText(ANSWER).count()) > 0, h1: await page.locator("h1").textContent() };
  };
  try {
    // enrolled, confirmed, asked and answered: the answer is kept in this browser's history from here on
    await page.goto(`${stand.base}/${stand.fragment}`);
    await page.getByRole("button", { name: "Create a passkey" }).click();
    await page.getByText("Waiting for Alex to start the check").waitFor();
    await control("pending");
    await control("confirm");
    await page.reload();
    await page.locator("#question").fill(QUESTION);
    await page.getByRole("button", { name: "Send", exact: true }).click();
    await page.locator("#asks .card", { hasText: QUESTION }).first().waitFor();
    await control("advance", { seconds: 300 });
    await control("answer", { text: ANSWER });
    await page.reload();
    await page.getByText(ANSWER).waitFor();

    // visit 1: the owner added a device, so the head is N, and the page keeps it
    const { head: n } = await control("approver_add");
    const v1 = await visit();
    if (!v1.shown) bad.push("visit 1: the answer on the real chain not shown");
    if ((await kept(page)) !== n) bad.push(`visit 1: kept ${await kept(page)}, not head N`);

    // visit 2, a reload, so the head comes back from storage: a fork as long as the real chain, without N
    const { head: forkHead } = await control("approvers_fork", { on: true });
    if (forkHead === n) throw new Error("the stand's fork is the real chain");
    const v2 = await visit();
    if (v2.shown) bad.push("visit 2: the answer shown on a fork without head N");
    if (v2.h1.includes("Alex")) bad.push("visit 2: the owner's name taken from a fork without head N");
    if ((await kept(page)) !== n) bad.push(`visit 2: kept ${await kept(page)}, not head N`);

    // visit 3: the real chain again, grown past N: taken, and its new head kept
    await control("approvers_fork", { on: false });
    const { head: n2 } = await control("approver_add");
    const v3 = await visit();
    if (!v3.shown) bad.push("visit 3: the answer on a chain that extends N not shown");
    if (!v3.h1.includes("Alex")) bad.push("visit 3: the owner's name not taken from a chain that extends N");
    if ((await kept(page)) !== n2) bad.push(`visit 3: kept ${await kept(page)}, not the new head`);
  } catch (e) {
    return found(e);
  } finally {
    await ctx.close();
    stand.p.kill();
  }
  return bad;
}

test("the page keeps the highest head it saw, refuses a fork without it, and takes a chain that extends it",
     { skip }, async () => {
  assert.deepEqual(await visits(), []);
});

// [what, text in app.js (exactly once), replacement]: one per line that keeps the head
const MUTANTS = [
  ["the kept head never read back", "L.keptHead(chain, store.heads?.[chain.fingerprint] ?? null)",
   "L.keptHead(chain, null)"],
  ["a chain without the kept head still used", "      if (keep === null) chain = null;\n      else {",
   "      if (keep === null) {\n      } else {"],
  ["the head never kept", "        store.heads = { ...(store.heads || {}), [chain.fingerprint]: keep };\n", ""],
  ["the kept head never saved", "[chain.fingerprint]: keep };\n        save(store);\n",
   "[chain.fingerprint]: keep };\n"],
];

test("a mutant of each line that keeps the head is caught by a failed check", { skip }, async () => {
  const dir = mkdtempSync(join(tmpdir(), "asker-head-mut-"));
  try {
    for (const [i, [what, text, repl]] of MUTANTS.entries()) {
      const bad = await visits({ ASKER_PAGE_DIR: mutantPage(join(dir, String(i)), what, text, repl) });
      assert.notDeepEqual(bad, [], `no check caught the mutant: ${what}`);
      console.log(`mutant caught: ${what}: ${bad.join("; ")}`);
    }
  } finally {
    rmSync(dir, { recursive: true, force: true });
  }
});
