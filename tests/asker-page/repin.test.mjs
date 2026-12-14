// SPDX-License-Identifier: AGPL-3.0-only
// The asker id the page pins from its invite link (PROTOCOL.md "What the page binds to"), in Chromium: a link pins it
// only where nothing is pinned yet. Once pinned, a link under the same fingerprint naming another asker re-pins it
// only when its token is fresh and its passkey then registers; a used token, or a fresh one the gate refuses, changes
// nothing (the review's L4: a forged link could otherwise turn every answer on this page into an unchecked one). Then
// mutants of app.js, each re-pinned in its own copy of the page, must each be caught.
import assert from "node:assert/strict";
import { mkdtempSync, rmSync } from "node:fs";
import { tmpdir } from "node:os";
import { join } from "node:path";
import { after, before, test } from "node:test";
import { WIDTHS, chromium, mutantPage, pageWithAuthenticator, skip, startStand } from "./kit.mjs";

let browser;
before(async () => {
  if (skip) return;
  browser = await chromium.launch();
});
after(async () => browser?.close());

const asker = (page) => page.evaluate(() => JSON.parse(localStorage.getItem("suslik-asker-v1") || "{}").asker);

/** The whole rule on a fresh stand: returns what went wrong, [] when nothing did. */
async function life(env = {}) {
  const bad = [];
  const stand = await startStand(env);
  const { ctx, page } = await pageWithAuthenticator(browser, WIDTHS[0]);
  const open = async (fragment) => {
    await page.goto("about:blank");             // a new load: from the page itself a link is only a fragment change
    await page.goto(`${stand.base}/${fragment}`);
    await page.locator("h1").waitFor();
    await page.getByRole("button", { name: "Create a passkey" }).or(page.locator("#question"))
      .or(page.getByRole("button", { name: "Sign in with your passkey" })).first().waitFor();
  };
  try {
    await open(stand.fragment);
    if ((await asker(page)) !== "as_dana") bad.push(`the first link pinned ${await asker(page)}`);
    await page.getByRole("button", { name: "Create a passkey" }).click();
    await page.getByText("Waiting for Alex to confirm this device.").waitFor();

    // Dana's own, used token under another asker id: nothing changes
    await open(stand.fragment.replace("i=as_dana", "i=as_mallory"));
    if ((await asker(page)) !== "as_dana") bad.push(`a used token re-pinned ${await asker(page)}`);

    // a session goes (it expired, or the owner revoked this device and invites her again): the sign-in screen
    await ctx.clearCookies();

    // a fresh token the gate never issued: offered, refused, nothing changes
    await open(stand.fragment.replace("i=as_dana", "i=as_mallory").replace(/t=[^&]+/, "t=AAAAAAAAAAAAAAAAAAAAAA"));
    if ((await asker(page)) !== "as_dana") bad.push(`a fresh token re-pinned ${await asker(page)} before registering`);
    await page.getByRole("button", { name: "Create a passkey" }).click();
    await page.getByText("This link no longer works; ask for a new one.").waitFor();
    if ((await asker(page)) !== "as_dana") bad.push(`a refused registration re-pinned ${await asker(page)}`);

    // a real invite for another asker: pinned once its passkey registers
    const { fragment } = await stand.control("invite", { asker: "as_eli", person: "pe_eli" });
    await open(fragment);
    if ((await asker(page)) !== "as_dana") bad.push(`a real invite re-pinned ${await asker(page)} before registering`);
    await page.getByRole("button", { name: "Create a passkey" }).click();
    await page.getByText("Waiting for Alex to confirm this device.").waitFor();
    if ((await asker(page)) !== "as_eli") bad.push(`a registered invite left ${await asker(page)} pinned`);
  } finally {
    await ctx.close();
    stand.p.kill();
  }
  return bad;
}

test("a link re-pins the asker only with a fresh token whose passkey registers", { skip }, async () => {
  assert.deepEqual(await life(), []);
});

// [what, text in app.js (exactly once), replacement]
const MUTANTS = [
  ["every link re-pins (the review's L4)", "  if (!store.fingerprint || !store.asker) {",
   "  if (true) {"],
  ["a fresh link re-pins before it registers", "    if (inv.asker !== store.asker) store.inviteAsker = inv.asker;",
   "    if (inv.asker !== store.asker) store.asker = inv.asker;"],
  ["a registered link never re-pins", "    store.asker = store.inviteAsker;", "    void 0;"],
];

test("each mutant of the page's asker pin is caught", { skip }, async () => {
  const dir = mkdtempSync(join(tmpdir(), "asker-repin-mut-"));
  try {
    for (const [i, [what, text, repl]] of MUTANTS.entries()) {
      const bad = await life({ ASKER_PAGE_DIR: mutantPage(join(dir, String(i)), what, text, repl) });
      assert.notDeepEqual(bad, [], `no check caught the mutant: ${what}`);
      console.log(`mutant caught: ${what}: ${bad.join("; ")}`);
    }
  } finally {
    rmSync(dir, { recursive: true, force: true });
  }
});
