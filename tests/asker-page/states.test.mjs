// SPDX-License-Identifier: AGPL-3.0-only
// Every state of the asker page in the circles design's §9.1 table, pictured on a phone and a desktop (kit.mjs
// WIDTHS), against a real desk-gate on a stand of its own: the invite, the passkey made, waiting for the owner to
// confirm, the code, sent, waiting, answered with a verified "From <owner>", answered automatically (phase 3), closed,
// a dead link, and the front desk down behind a live edge. The screenshots go to ASKER_SHOTS (default tests/asker-page/shots), named states-*.
//
// Locally: node --test tests/asker-page/states.test.mjs (ASKER_PYTHON names a Python with the front desk's
// requirements).
import assert from "node:assert/strict";
import { mkdirSync } from "node:fs";
import { after, before, test } from "node:test";
import { SHOTS, WIDTHS, chromium, pageWithAuthenticator, shots, skip, startStand } from "./kit.mjs";

let browser, stand;

before(async () => {
  if (skip) return;
  stand = await startStand();
  browser = await chromium.launch();
  mkdirSync(SHOTS, { recursive: true });
});

after(async () => {
  await browser?.close();
  stand?.p.kill();
});

test("every state of the asker page, at a phone's and a desktop's width", { skip }, async () => {
  const { base, fragment, control } = stand;
  const { ctx, page } = await pageWithAuthenticator(browser, WIDTHS[0]);
  const errors = [];
  page.on("pageerror", (e) => errors.push(String(e)));
  const visible = (text) => page.getByText(text, { exact: false }).first().waitFor();

  await page.goto(`${base}/${fragment}`);
  await page.getByRole("button", { name: "Create a passkey" }).waitFor();
  await shots(page, "states-01-invite");

  await page.getByRole("button", { name: "Create a passkey" }).click();
  await visible("Waiting for Alex to start the check");
  await shots(page, "states-02-registered");

  // the owner records the device first (pending), and only then signs a nonce: the page waits, then shows the code
  await control("pending", { nonce: false });
  await page.reload();
  await visible("Waiting for Alex to start the check");
  assert.equal(await page.locator("#code").isVisible(), false, "no code before the owner's signed nonce");
  await shots(page, "states-03-awaiting-confirmation");
  const { code } = await control("nonce");
  await page.reload();
  await page.getByText("Alex will call or meet you and ask for this number", { exact: true }).waitFor();
  assert.equal((await page.locator("#code").textContent()).replace(/\s/g, ""), code);
  await shots(page, "states-04-code");

  await control("confirm");
  await page.reload();
  await page.locator("#question").fill("Are you free on Friday evening?");
  await page.getByRole("button", { name: "Send", exact: true }).click();
  await visible("No answer yet. If none comes, it closes");
  await shots(page, "states-05-sent");

  await control("advance", { seconds: 300 });
  await page.reload();
  await visible("No answer yet. If none comes, it closes");
  await shots(page, "states-06-waiting");

  await control("answer", { text: "Mostly free on Friday evening, after seven." });
  await page.reload();
  await visible("Mostly free on Friday evening, after seven.");
  await visible("From Alex");
  await shots(page, "states-07-answered");

  // phase 3: a question the owner's switch covers, answered automatically at a release moment, and labelled so
  await page.locator("#question").fill("Are you free next Tuesday?");
  await page.getByRole("button", { name: "Send", exact: true }).click();
  await page.locator("#asks .card", { hasText: "Are you free next Tuesday?" }).waitFor();
  await control("auto", { text: "Free next Tuesday." });
  await page.reload();
  await visible("Free next Tuesday.");
  await visible("Automatic answer, as Alex set up");
  assert.equal(await page.getByText("From Alex", { exact: true }).count(), 1, "the approved answer keeps its label");
  await shots(page, "states-07b-automatic");

  // a second question nobody answers: past the ask's time to live it is closed, in the same words for every reason
  await page.locator("#question").fill("Could you lend me the long ladder next week?");
  await page.getByRole("button", { name: "Send", exact: true }).click();
  await page.locator("#asks .card", { hasText: "Could you lend me the long ladder next week?" }).waitFor();
  await control("advance", { seconds: 8 * 86400 });
  await page.reload();
  await visible("without an answer.");
  await shots(page, "states-08-closed");

  // the front desk down behind a live edge: the edge's 503, and the page says so without the owner's name
  await control("down", { on: true });
  try {
    await page.reload();
    await visible("Can't connect right now");
    await visible("Nothing you typed is lost.");
    assert.ok(!(await page.locator("body").innerText()).includes("Alex"), "no owner name while the front desk is down");
    assert.equal(await page.locator("h1").textContent(), "Can't connect right now");     // its own heading
    await shots(page, "states-10-down");
  } finally {
    await control("down", { on: false });
  }
  assert.deepEqual(errors, []);
  await ctx.close();

  // the used invite in a browser without the passkey: the same words as an expired or revoked link, no owner name
  const other = await pageWithAuthenticator(browser, WIDTHS[0]);
  await other.page.goto(`${base}/${fragment}`);
  await other.page.getByRole("button", { name: "Create a passkey" }).click();
  await other.page.getByText("This link doesn't work any more", { exact: true }).waitFor();
  await other.page.getByText("If not, ask the person who sent it for a new link.").waitFor();
  assert.ok(!(await other.page.locator("body").innerText()).includes("Alex"), "a dead link names nobody");
  assert.equal(await other.page.getByRole("button", { name: "Create a passkey" }).isVisible(), false);
  await shots(other.page, "states-09-link-dead");
  await other.ctx.close();
});
