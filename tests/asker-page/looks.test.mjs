// SPDX-License-Identifier: AGPL-3.0-only
// Every screen of the asker page, walked through against a real desk-gate on a stand (stand.py), at 360, 390, 768 and
// 1280 px, light and dark, each measured by looks.mjs and pictured (ASKER_SHOTS, named looks-<screen>-<width>[-dark]):
// the invite, the passkey made, a question asked before the check (held), the code, the device confirmed, answers
// (the owner's, an automatic one, one closed), a question that did not reach the owner and one not sent, sign-in,
// a dead link, a browser without passkeys, the front desk down, a reset link, and another invite in this browser.
// Each line is checked against what the gate holds at that moment: a held question is never "with" the owner, and
// "No answer yet" shows only once the owner has the question and an answer can reach this device.
//
// Locally: node --test tests/asker-page/looks.test.mjs (ASKER_PYTHON names a Python with the front desk's
// requirements).
import assert from "node:assert/strict";
import { mkdirSync } from "node:fs";
import { join } from "node:path";
import { after, before, test } from "node:test";
import { looks } from "./looks.mjs";
import { SHOTS, chromium, pageWithAuthenticator, skip, startStand } from "./kit.mjs";

export const LOOK_WIDTHS = [360, 390, 768, 1280];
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

// The screen at every width, light and dark: what looks.mjs found, and a picture of each.
async function screen(page, name, bad) {
  const first = page.viewportSize();
  for (const scheme of ["light", "dark"]) {
    await page.emulateMedia({ colorScheme: scheme });
    for (const width of LOOK_WIDTHS) {
      await page.setViewportSize({ width, height: 900 });
      const at = `${name} at ${width}${scheme === "dark" ? " dark" : ""}`;
      for (const f of await looks(page)) bad.push(`${at}: ${f}`);
      await page.screenshot({ path: join(SHOTS, `looks-${name}-${width}${scheme === "dark" ? "-dark" : ""}.png`),
                              fullPage: true });
    }
  }
  await page.emulateMedia({ colorScheme: "light" });
  await page.setViewportSize(first);
}

// The state line under the question that reads `q`.
const stateOf = (page, q) => page.locator("#asks .card", { hasText: q }).locator(".state, .answer .from").first();

test("every screen of the asker page looks right at four widths, light and dark", { skip, timeout: 240000 },
     async () => {
  const { base, fragment, control } = stand;
  const bad = [];
  const { ctx, page, cdp, authenticatorId } = await pageWithAuthenticator(browser, 390);
  const errors = [];
  page.on("pageerror", (e) => errors.push(String(e)));
  const see = (text) => page.getByText(text, { exact: false }).first().waitFor();

  await page.goto(`${base}/${fragment}`);
  await page.getByRole("button", { name: "Create a passkey" }).waitFor();
  assert.equal(await page.getByRole("button", { name: "I already have one" }).isVisible(), true);
  await screen(page, "s01-invite", bad);

  await page.getByRole("button", { name: "Create a passkey" }).click();
  await see("Waiting for Alex to start the check");
  assert.equal(await page.locator("#code-row").isVisible(), false, "no code before the owner starts the check");
  await screen(page, "s02-ready", bad);

  // asked before the check: the gate holds it, and the page says so (never "with Alex", never "No answer yet")
  const q1 = "Hi! Are you free for a 30-minute call next Tuesday or Wednesday afternoon (my time, Paris)?";
  await page.locator("#question").fill(q1);
  await page.getByRole("button", { name: "Send", exact: true }).click();
  await stateOf(page, q1).getByText("Saved. It goes to Alex when the check starts.").waitFor();
  await screen(page, "s03-held", bad);

  // the owner starts the check: the code comes without a reload, and the held question goes to the owner
  const { code } = await control("pending");
  await page.locator("#code-row").waitFor({ timeout: 30000 });
  assert.equal((await page.locator("#code").textContent()).replace(/\s/g, ""), code);
  await stateOf(page, q1).getByText("With Alex. No answer can reach you until the number is checked.").waitFor();
  assert.equal(await page.locator("#device.now").count(), 1, "the steps card has the ring while the code waits");
  await screen(page, "s04-code", bad);

  // the owner types the code: the page sees it without a reload, once
  await control("confirm");
  await see("Alex confirmed this device. Answers can reach it now.");
  await stateOf(page, q1).getByText("No answer yet. If none comes, it closes", { exact: false }).waitFor();
  assert.equal(await page.locator("#device").isVisible(), false);
  await screen(page, "s05-waiting", bad);

  // answers: the owner's, an automatic one, and a question closed without an answer
  await control("answer", { text: "Tuesday 22 Dec: free in the afternoon (14:00–18:00 your time). Wednesday is busy." });
  const q2 = "Are you free tomorrow evening?";
  await page.locator("#question").fill(q2);
  await page.getByRole("button", { name: "Send", exact: true }).click();
  await stateOf(page, q2).waitFor();
  await control("auto", { text: "Busy on Sun 20 Dec in the evening (18:00–22:00 your time)." });
  await page.reload();
  await see("From Alex");
  await see("Automatic answer, as Alex set up");
  assert.equal(await page.locator("#confirmed").isVisible(), false, "the confirmation is said once");
  const q3 = "Can you recommend a dentist near the river?";
  await page.locator("#question").fill(q3);
  await page.getByRole("button", { name: "Send", exact: true }).click();
  await stateOf(page, q3).waitFor();
  await control("advance", { seconds: 8 * 86400 });
  await page.reload();
  await stateOf(page, q3).getByText("without an answer", { exact: false }).waitFor();
  await screen(page, "s06-answered", bad);

  // a question desk-core refused: it says it didn't reach the owner, and offers its text again; then a send cancelled
  const q4 = "Is Saturday lunch still on?";
  await page.locator("#question").fill(q4);
  await page.getByRole("button", { name: "Send", exact: true }).click();
  await stateOf(page, q4).waitFor();
  await control("fail");
  await page.reload();
  await stateOf(page, q4).getByText("This didn't reach Alex. Nothing is waiting for an answer.").waitFor();
  await page.getByRole("button", { name: "Edit and send again" }).click();
  assert.equal(await page.locator("#question").inputValue(), q4);
  await cdp.send("WebAuthn.setUserVerified", { authenticatorId, isUserVerified: false });
  await page.getByRole("button", { name: "Send", exact: true }).click();
  await see("Not sent: the passkey check was cancelled. Your text is still here.");
  assert.equal(await page.locator("#question").inputValue(), q4, "the text stays");
  await screen(page, "s09-not-sent", bad);
  await cdp.send("WebAuthn.setUserVerified", { authenticatorId, isUserVerified: true });

  // the front desk down: no name, and a way to try again
  await control("down", { on: true });
  try {
    await page.reload();
    await see("Can't connect right now");
    assert.ok(!(await page.locator("body").innerText()).includes("Alex"), "no owner name while the front desk is down");
    await screen(page, "s12-down", bad);
  } finally {
    await control("down", { on: false });
  }

  // back without a session: sign in, with the passkey made before
  await ctx.clearCookies();
  await page.goto(`${base}/`);
  await see("Welcome back");
  await screen(page, "s07-signin", bad);
  await page.getByRole("button", { name: "Sign in with your passkey" }).click();
  await page.locator("h1", { hasText: "Ask Alex" }).waitFor();

  // another invite opened in this browser while signed in
  const { fragment: other } = await control("invite", { asker: "as_bob", person: "pe_bob" });
  await page.goto(`${base}/${other}`);
  await page.reload();
  await see("This browser already holds another invite");
  await screen(page, "s14-other-invite", bad);
  assert.deepEqual(errors, []);
  await ctx.close();

  // the used link on another browser: the passkey can't be made, and a sign-in is offered
  const used = await pageWithAuthenticator(browser, 390);
  await used.page.goto(`${base}/${fragment}`);
  await used.page.getByRole("button", { name: "Create a passkey" }).click();
  await used.page.getByText("This link doesn't work any more").waitFor();
  assert.equal(await used.page.getByRole("button", { name: "Sign in with your passkey" }).isVisible(), true);
  await screen(used.page, "s10-link-dead", bad);
  // a link from another setup on top of a pinned one
  await used.page.goto(`${base}/${fragment.replace(/f=[0-9a-f]{64}/, `f=${"0".repeat(64)}`)}`);
  await used.page.reload();
  await used.page.getByText("This page was set up again").waitFor();
  await screen(used.page, "s13-reset", bad);
  await used.ctx.close();

  // an app's own browser that can't make passkeys: copy the whole link
  const inapp = await browser.newContext({ viewport: { width: 390, height: 900 }, deviceScaleFactor: 2,
                                           locale: "en-GB", timezoneId: "Europe/Lisbon" });
  await inapp.addInitScript(() => delete window.PublicKeyCredential);
  const p = await inapp.newPage();
  await p.goto(`${base}/${fragment}`);
  await p.getByText("Open this link in your browser").waitFor();
  await screen(p, "s11-in-app", bad);
  await inapp.close();

  assert.deepEqual(bad, []);
});
