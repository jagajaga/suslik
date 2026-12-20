// SPDX-License-Identifier: AGPL-3.0-only
// A question asked before the device check, followed against a real desk-gate (stand.py) from the moment it is sent
// to the moment an answer can reach it: every line under it must be true at that moment (README of the redesign, §3).
//   held by the gate (the owner's app has not named the device)      "Saved. It goes to Alex when the check starts."
//   with the owner, device not confirmed                             "With Alex. No answer can reach you until ..."
//   with the owner, device confirmed                                 "No answer yet. If none comes, it closes ..."
//   refused by desk-core                                             "This didn't reach Alex. ..."
// "No answer yet" never shows before desk-core can have it and an answer can reach this device, and the code and the
// confirmation show up without a reload (the page asks the gate again while the owner has a step to take). Then
// mutants of app.js, each re-pinned in its own copy of the page: each must make a check fail.
import assert from "node:assert/strict";
import { mkdtempSync, readFileSync, rmSync } from "node:fs";
import { tmpdir } from "node:os";
import { join } from "node:path";
import { after, before, test } from "node:test";
import { WIDTHS, chromium, eachMutant, findings, found, mutantPage, pageWithAuthenticator, skip,
         startStand } from "./kit.mjs";

const HELD = "Saved. It goes to Alex when the check starts.";
const WITH = "With Alex. No answer can reach you until the number is checked.";
const WAITING = "No answer yet. If none comes, it closes";
const FAILED = "This didn't reach Alex. Nothing is waiting for an answer.";
const Q = "Are you free for a call on Tuesday afternoon?";
const Q2 = "And is Saturday lunch still on?";

let browser;
before(async () => {
  if (skip) return;
  browser = await chromium.launch();
});
after(async () => browser?.close());

/** The whole life on a fresh stand: returns what went wrong, [] when nothing did. */
async function life(env = {}) {
  const bad = findings(env);
  const stand = await startStand(env);
  const { control } = stand;
  const { ctx, page } = await pageWithAuthenticator(browser, WIDTHS[0]);
  // every line the thread has shown, as the page changed it: a line that came and went is caught too
  await page.addInitScript(() => {
    window.seen = [];
    new MutationObserver(() => {
      for (const p of document.querySelectorAll("#asks .state")) window.seen.push(p.textContent);
    }).observe(document, { subtree: true, childList: true, characterData: true });
  });
  const lineOf = (q) => page.locator("#asks .card", { hasText: q }).locator(".state").first();
  const seen = () => page.evaluate(() => window.seen.splice(0));
  const shows = (loc, timeout = 8000) => loc.waitFor({ timeout }).then(() => true, () => false);
  try {
    await page.goto(`${stand.base}/${stand.fragment}`);
    await page.getByRole("button", { name: "Create a passkey" }).click();
    await page.getByText("Waiting for Alex to start the check").waitFor();
    await page.locator("#question").fill(Q);
    await page.getByRole("button", { name: "Send", exact: true }).click();
    if (!(await shows(lineOf(Q).filter({ hasText: HELD })))) bad.push(`held: ${await lineOf(Q).textContent()}`);
    await page.reload();
    if (!(await shows(lineOf(Q).filter({ hasText: HELD })))) bad.push(`held, reloaded: ${await lineOf(Q).textContent()}`);
    for (const l of await seen()) if (!l.startsWith(HELD)) bad.push(`while held: ${l}`);

    // the owner starts the check: the gate lets the question go, and the code comes, with no reload
    await control("pending");
    if (!(await shows(page.locator("#code-row"), 25000))) bad.push("the code never came without a reload");
    if (!(await shows(lineOf(Q).filter({ hasText: WITH })))) bad.push(`with the owner: ${await lineOf(Q).textContent()}`);
    for (const l of await seen()) if (l.startsWith(WAITING)) bad.push(`before the confirmation: ${l}`);

    // the owner types the code: the device is confirmed, with no reload, and only now "No answer yet"
    await control("confirm");
    if (!(await shows(page.getByText("Alex confirmed this device.", { exact: false }), 25000)))
      bad.push("the confirmation never came without a reload");
    if (!(await shows(lineOf(Q).filter({ hasText: WAITING })))) bad.push(`confirmed: ${await lineOf(Q).textContent()}`);

    // a question desk-core refuses: never pending
    await page.locator("#question").fill(Q2);
    await page.getByRole("button", { name: "Send", exact: true }).click();
    await lineOf(Q2).waitFor();
    await control("fail");
    await page.reload();
    if (!(await shows(lineOf(Q2).filter({ hasText: FAILED })))) bad.push(`refused: ${await lineOf(Q2).textContent()}`);
  } catch (e) {
    return found(e);
  } finally {
    await ctx.close();
    stand.p.kill();
  }
  return bad;
}

test("a question asked before the check says where it stands at every step", { skip, timeout: 120000 }, async () => {
  assert.deepEqual(await life(), []);
});

// The page's slot length is desk-gate's: a close day it names is right only if the two agree.
test("the page's delivery slot is desk-gate's", () => {
  const root = new URL("../../", import.meta.url);
  const gate = readFileSync(new URL("frontdesk/gate.py", root), "utf8").match(/^SLOT_S = (\d+)/m)[1];
  const page = readFileSync(new URL("stack/public/asker/app.js", root), "utf8").match(/^const SLOT_S = (\d+);/m)[1];
  assert.equal(page, gate);
});

// [what, text in app.js (exactly once), replacement]
const MUTANTS = [
  ["a held question read as with the owner", '  } else if (item.state === "held") {\n', '  } else if (false) {\n'],
  ["\"No answer yet\" before the confirmation", '  } else if (session?.device !== "confirmed") {',
   "  } else if (false) {"],
  ["a refused question read as pending", '  } else if (item.state === "failed") {', "  } else if (false) {"],
  ["the code only after a reload",
   "  if (r.doc.device !== session.device || r.doc.nonce !== session.nonce || r.doc.nonce_id !== session.nonce_id) {",
   "  if (false) {"],
];

test("each mutant of the question's lines is caught", { skip, timeout: 300000 }, async () => {
  const dir = mkdtempSync(join(tmpdir(), "asker-held-mut-"));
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
