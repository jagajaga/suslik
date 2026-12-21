// SPDX-License-Identifier: AGPL-3.0-only
// The asker page in Chromium with a virtual authenticator (CDP WebAuthn), against a real desk-gate on a stand
// (tests/asker-page/stand.py): invite, passkey, commit-then-reveal code, an ask, the holding reply, a verified answer,
// and the refusals (an answer a gate stand-in reworded, a link with another fingerprint, a browser that never saw the
// invite, HTML under /v1/). Screenshots at two widths go to ASKER_SHOTS (default tests/asker-page/shots).
//
// Uses the setup harness's Playwright (tests/setup-e2e: npm ci there first). In CI it runs with the setup-e2e
// harness job's Chromium (.github/workflows/test.yml). Locally: node --test tests/asker-page/page.test.mjs
import assert from "node:assert/strict";
import { mkdirSync } from "node:fs";
import { after, before, test } from "node:test";
import { SHOTS, WIDTHS, chromium, pageWithAuthenticator as withAuth, shot, skip, startStand } from "./kit.mjs";

let browser, stand, base, fragment, control;
const pageWithAuthenticator = (width) => withAuth(browser, width);

before(async () => {
  if (skip) return;
  stand = await startStand();
  ({ base, fragment, control } = stand);
  browser = await chromium.launch();
  mkdirSync(SHOTS, { recursive: true });
});

after(async () => {
  await browser?.close();
  stand?.p.kill();
});

test("invite, passkey, code, ask, a verified answer", { skip }, async () => {
  const { ctx, page } = await pageWithAuthenticator(WIDTHS[0]);
  const errors = [];
  page.on("pageerror", (e) => errors.push(String(e)));
  page.on("console", (m) => m.type() === "error" && errors.push(m.text()));
  await page.goto(`${base}/${fragment}`);
  await page.getByRole("button", { name: "Create a passkey" }).waitFor();
  assert.equal(new URL(page.url()).hash, "", "the fragment leaves the address bar");
  await shot(page, "1-invite");
  await page.getByRole("button", { name: "Create a passkey" }).click();
  await page.getByText("Waiting for Alex to start the check").waitFor();
  const cookies = await ctx.cookies();
  const c = cookies.find((x) => x.name === "__Host-desk");
  assert.ok(c && c.httpOnly && c.secure && c.sameSite === "Strict" && c.path === "/");

  // commit before reveal: the owner records the device, then the nonce; the page shows the code it computes
  const { code } = await control("pending");
  await page.reload();
  await page.getByText("Alex will call or meet you and ask for this number", { exact: true }).waitFor();
  assert.equal((await page.locator("#code").textContent()).replace(/\s/g, ""), code);
  await shot(page, "2-code");
  await control("confirm");
  await page.reload();
  await page.locator("#question").waitFor();
  assert.ok(await page.locator("#device").isHidden());

  // a word that counts, in its plural form (lib.js plural, words.js "counter#<form>"), shown only near the limit
  await page.locator("#question").fill("x".repeat(899));
  assert.equal(await page.locator("#counter").isVisible(), false, "no counter far from the limit");
  await page.locator("#question").fill("x".repeat(1001));
  assert.equal(await page.locator("#counter").textContent(), "1001 of 1000");
  assert.equal(await page.locator("#counter.warn").count(), 1, "past the limit, the counter says so");
  await page.locator("#question").fill("Are you free on Friday evening?");
  assert.equal(await page.locator("#counter").isVisible(), false);
  const t0 = Date.now();
  await page.getByRole("button", { name: "Send", exact: true }).click();
  await page.locator("#asks .card", { hasText: "Are you free on Friday evening?" }).getByText("No answer yet.",
                                                                                              { exact: false }).waitFor();
  assert.ok(Date.now() - t0 >= 2000, "the gate answers the ask after two seconds");
  await shot(page, "3-sent");

  await control("advance", { seconds: 300 });
  await page.reload();
  await page.getByText("No answer yet. If none comes, it closes", { exact: false }).waitFor();
  await control("answer", { text: "Mostly free on Friday evening." });
  await page.reload();
  await page.getByText("Mostly free on Friday evening.").waitFor();
  await page.getByText("From Alex").waitFor();
  await shot(page, "4-answered");
  for (const w of WIDTHS.slice(1)) {
    await page.setViewportSize({ width: w, height: 900 });
    await shot(page, "4-answered");
  }

  // a gate stand-in rewords the owner's next answer: the page refuses to show it as his
  await page.setViewportSize({ width: WIDTHS[0], height: 900 });
  await page.locator("#question").fill("And on Saturday?");
  await page.getByRole("button", { name: "Send", exact: true }).click();
  await page.locator("#asks .card", { hasText: "And on Saturday?" }).waitFor();
  await control("answer", { text: "Busy on Saturday.", forge: "body" });
  await page.reload();
  await page.getByText("An answer came, but this page couldn't check it came from Alex, so it's hidden.").waitFor();
  assert.equal(await page.getByText("Free all week, come over.").count(), 0);
  await shot(page, "5-unchecked");
  // the session's 404 before sign-in is the gate's answer to a stranger, not a page error
  assert.deepEqual(errors.filter((e) => !e.includes("404")), []);
  await ctx.close();
});

test("a used invite in another browser gets the dead-link words", { skip }, async () => {
  const { ctx, page } = await pageWithAuthenticator(WIDTHS[1]);
  // a second invite on the stand is not needed: the same passkey's browser state is per context, so sign in again
  await page.goto(`${base}/${fragment}`);
  await page.getByRole("button", { name: "Sign in with your passkey" }).or(
    page.getByRole("button", { name: "Create a passkey" })).first().waitFor();
  // this context has no passkey: the invite is used, so creating one fails with the same words as a dead link
  await page.getByRole("button", { name: "Create a passkey" }).click();
  await page.getByText("This link doesn't work any more", { exact: true }).waitFor();
  // a passkey made with it before still signs in
  assert.equal(await page.getByRole("button", { name: "Sign in with your passkey" }).isVisible(), true);
  await shot(page, "6-link-dead");
  await ctx.close();
});

test("a link with another fingerprint never replaces the pin silently", { skip }, async () => {
  const { ctx, page } = await pageWithAuthenticator(WIDTHS[0]);
  await page.goto(`${base}/${fragment}`);
  await page.getByRole("button", { name: "Create a passkey" }).waitFor();
  const other = fragment.replace(/f=[0-9a-f]{64}/, `f=${"ab".repeat(32)}`);
  await page.goto(`${base}/${other}`);
  await page.reload();
  await page.getByText("This page was set up again", { exact: true }).waitFor();
  await page.getByRole("button", { name: "Make a new passkey" }).waitFor();
  await shot(page, "7-reset");
  await ctx.close();
});

test("a browser that never saw the invite labels nothing as the owner's", { skip }, async () => {
  const { ctx, page } = await pageWithAuthenticator(WIDTHS[1]);
  await page.goto(`${base}/`);
  await page.getByText("Welcome back", { exact: true }).waitFor();
  await page.getByRole("button", { name: "Sign in with your passkey" }).waitFor();
  assert.ok(!(await page.locator("body").innerText()).includes("Alex"), "no name without the pin");
  await shot(page, "8-new-device");
  await ctx.close();
});

test("HTML under /v1/ runs nothing on the page's origin", { skip }, async () => {
  const { ctx, page } = await pageWithAuthenticator(WIDTHS[0]);
  await control("evil_v1", { on: true });
  try {
    const r = await page.goto(`${base}/v1/approvers`);
    assert.equal(r.headers()["content-security-policy"], "sandbox; default-src 'none'");
    assert.equal(r.headers()["x-content-type-options"], "nosniff");
    assert.notEqual(await page.title(), "pwned");
  } finally {
    await control("evil_v1", { on: false });
  }
  await ctx.close();
});
