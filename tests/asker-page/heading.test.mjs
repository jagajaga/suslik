// SPDX-License-Identifier: AGPL-3.0-only
// The asker page's heading asks for a question ("Ask Alex a question..."), so it stands only over the form that takes
// one. Every state the page can be in, in English and in Russian: the invite, the passkey made (the form), the session
// on a load without a link, the front desk lost while asking on that load, another asker's fresh invite while signed
// in, signed out from it, signed out with no invite, a link with another fingerprint (reset), a browser that never saw
// the invite, no passkeys, a dead link and the front desk down. In each the heading is visible exactly when the form
// is. Screenshots of each at both widths go to ASKER_SHOTS, named heading-<lang>-<state>. Then mutants of app.js, each
// re-pinned in its own copy of the page, after a green baseline: each must make a check fail.
import assert from "node:assert/strict";
import { mkdirSync, mkdtempSync, rmSync } from "node:fs";
import { tmpdir } from "node:os";
import { join } from "node:path";
import { after, before, test } from "node:test";
import { SHOTS, WIDTHS, chromium, mutantPage, pageWithAuthenticator, shots, skip, startStand } from "./kit.mjs";

let browser, WORDS;
before(async () => {
  if (skip) return;
  ({ WORDS } = await import("../../stack/public/asker/words.js"));
  browser = await chromium.launch();
  mkdirSync(SHOTS, { recursive: true });
});
after(async () => browser?.close());

const LOCALE = { en: "en-GB", ru: "ru-RU" };

/** Every state on a fresh stand in `lang`: returns what went wrong, [] when nothing did. `shoot`: the screenshots. */
async function walk(env = {}, lang = "en", shoot = false) {
  const bad = [];
  const W = WORDS[lang];
  const stand = await startStand(env);
  const contexts = [];
  const open = async (page, url) => {
    await page.goto("about:blank");             // a new load: from the page itself a link is only a fragment change
    await page.goto(url);
    await page.waitForLoadState("networkidle");     // the page has fetched what it shows: the rest are checks
  };
  const fresh = async (init) => {
    const it = await pageWithAuthenticator(browser, WIDTHS[0], LOCALE[lang]);
    if (init) await it.page.addInitScript(init);
    contexts.push(it.ctx);
    return it.page;
  };
  // a check, not a wait the run depends on: false when it does not show in time
  const shows = (loc) => loc.waitFor({ timeout: 5000 }).then(() => true, () => false);
  // the state has settled when `ready` shows; then the heading stands exactly over the form
  const state = async (page, name, ready, form) => {
    if (!(await shows(page.locator(ready)))) return bad.push(`${name}: ${ready} not shown`);
    await page.waitForLoadState("networkidle");
    const heading = await page.locator("h1").isVisible();
    const asks = await page.locator("#question").isVisible();
    if (asks !== form) bad.push(`${name}: the form ${asks ? "shown" : "not shown"}`);
    if (heading !== asks) bad.push(`${name}: the heading ${heading ? "over" : "missing from"} ${asks ? "the form" :
      "a state that takes no question"}`);
    if (heading && !(await page.locator("h1").textContent()).startsWith(W.intro.split("{owner}")[0]))
      bad.push(`${name}: another heading: ${await page.locator("h1").textContent()}`);
    if (shoot) await shots(page, `heading-${lang}-${name}`);
  };
  try {
    const page = await fresh();
    await open(page, `${stand.base}/${stand.fragment}`);
    await state(page, "01-invite", "#create", false);
    await page.locator("#create").click();
    await state(page, "02-registered", "#device > p:first-child", true);
    await open(page, `${stand.base}/`);
    await state(page, "03-session", "#device > p:first-child", true);
    // the front desk lost while asking, on the same load: the page ends with its line alone
    await page.route("**/v1/**", (r) => r.abort());
    await page.locator("#question").fill("Are you free on Friday evening?");
    await page.locator("#send").click();
    await state(page, "03b-lost-while-asking", "#message", false);
    await page.unroute("**/v1/**");

    // another asker's fresh invite while signed in, then Sign out on the same load
    const invite = await stand.control("invite", { asker: "as_eli", person: "pe_eli" });
    await open(page, `${stand.base}/${invite.fragment}`);
    await state(page, "04-other-signed-in", "#sign-out", false);
    if (await page.locator("#sign-out").isVisible()) {
      await page.locator("#sign-out").click();
      await state(page, "05-signed-out", "#create", false);
    }

    // the new invite's passkey, then signed out with no invite left: only Sign in
    await page.locator("#create").click();
    await page.locator("#device > p:first-child").waitFor();
    await page.evaluate(() => fetch("/v1/session", { method: "DELETE" }));
    await open(page, `${stand.base}/`);
    await state(page, "06-sign-in", "#login", false);

    // a link with another fingerprint: the pin is not replaced silently
    await open(page, `${stand.base}/${stand.fragment.replace(/f=[0-9a-f]{64}/, `f=${"ab".repeat(32)}`)}`);
    await state(page, "07-reset", "#reset-go", false);

    // a browser that never saw the invite
    const bare = await fresh();
    await open(bare, `${stand.base}/`);
    await state(bare, "08-new-device", "#newdevice", false);

    // a browser without passkeys
    const old = await fresh(() => delete window.PublicKeyCredential);
    await open(old, `${stand.base}/${stand.fragment}`);
    await state(old, "09-no-passkeys", "#nopasskey", false);

    // the used invite in a browser without its passkey: a dead link
    const other = await fresh();
    await open(other, `${stand.base}/${stand.fragment}`);
    await other.locator("#create").click();
    await state(other, "10-link-dead", "#message", false);

    // the front desk down behind a live edge
    await stand.control("down", { on: true });
    await open(page, `${stand.base}/`);
    await state(page, "11-down", "#message", false);
  } finally {
    for (const ctx of contexts) await ctx.close();
    stand.p.kill();
  }
  return bad;
}

for (const lang of ["en", "ru"])
  test(`the heading stands only over the form, in every state (${lang})`, { skip }, async () => {
    assert.deepEqual(await walk({}, lang, true), []);
  });

// [what, text in app.js (exactly once), replacement]
const MUTANTS = [
  ["the heading never shown", '  $("intro").hidden = false;\n', ""],
  ["the heading over every state", '  for (const id of PANELS) $(id).hidden = true;\n  if (pinState',
   '  for (const id of PANELS) $(id).hidden = true;\n  $("intro").hidden = false;\n  if (pinState'],
  ["the heading kept from the state before", 'const PANELS = ["intro", "signin"', 'const PANELS = ["signin"'],
];

test("each mutant of the heading's rule is caught", { skip }, async () => {
  const dir = mkdtempSync(join(tmpdir(), "asker-heading-mut-"));
  try {
    assert.deepEqual(await walk(), [], "the baseline is green");
    for (const [i, [what, text, repl]] of MUTANTS.entries()) {
      const bad = await walk({ ASKER_PAGE_DIR: mutantPage(join(dir, String(i)), what, text, repl) });
      assert.notDeepEqual(bad, [], `no check caught the mutant: ${what}`);
      console.log(`mutant caught: ${what}: ${bad.join("; ")}`);
    }
  } finally {
    rmSync(dir, { recursive: true, force: true });
  }
});
