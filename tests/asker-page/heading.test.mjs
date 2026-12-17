// SPDX-License-Identifier: AGPL-3.0-only
// The asker page's one heading is the state's own: "Ask Alex a question" stands only over the form that takes one, the
// invite and the sign-in have theirs, and a dead link and the front desk down theirs; each with the line its words pair
// with it (`<key>_note`) under it, when they have one. Every state the page can be in, in English and in Russian: the
// invite, the passkey made (the form), the session on a load without a link, the front desk lost while asking on that
// load, another asker's fresh invite while signed in, signed out from it, signed out with no invite, a link with
// another fingerprint (reset), a browser that never saw the invite, no passkeys, a dead link and the front desk down.
// Another invite, a reset and no passkeys have no heading: their card alone. Screenshots of each at both widths go to
// ASKER_SHOTS, named heading-<lang>-<state>. Then mutants of app.js, each re-pinned in its own copy of the page, after
// a green baseline: each must make a check fail.
import assert from "node:assert/strict";
import { mkdirSync, mkdtempSync, rmSync } from "node:fs";
import { tmpdir } from "node:os";
import { join } from "node:path";
import { after, before, test } from "node:test";
import { SHOTS, WIDTHS, chromium, findings, found, mutantPage, pageWithAuthenticator, shots, skip,
         startStand } from "./kit.mjs";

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
  const bad = findings(env);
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
  // the state has settled when `ready` shows; then the heading is `key`'s (none: null), the form shown with "intro"
  // alone, and the note under the heading exactly when the words pair one with it
  const state = async (page, name, ready, key) => {
    if (!(await shows(page.locator(ready)))) return bad.push(`${name}: ${ready} not shown`);
    await page.waitForLoadState("networkidle");
    const heading = await page.locator("h1").isVisible();
    const asks = await page.locator("#question").isVisible();
    if (asks !== (key === "intro")) bad.push(`${name}: the form ${asks ? "shown" : "not shown"}`);
    if (heading !== (key !== null)) bad.push(`${name}: ${heading ? "a heading" : "no heading"}`);
    const owner = /\{owner\}/;            // the owner's name is the signed one or the fallback: the words around it
    const like = (text, word) => word.split(owner).every((part) => text.includes(part));
    if (heading && key && !like(await page.locator("h1").textContent(), W[key]))
      bad.push(`${name}: another heading: ${await page.locator("h1").textContent()}`);
    const note = await page.locator("#intro-note").isVisible();
    const wantNote = key !== null && `${key}_note` in W;
    if (note !== wantNote) bad.push(`${name}: ${note ? "a note" : "no note"} under the heading`);
    if (note && wantNote && !like(await page.locator("#intro-note").textContent(), W[`${key}_note`]))
      bad.push(`${name}: another note: ${await page.locator("#intro-note").textContent()}`);
    if (shoot) await shots(page, `heading-${lang}-${name}`);
  };
  try {
    const page = await fresh();
    await open(page, `${stand.base}/${stand.fragment}`);
    await state(page, "01-invite", "#create", "heading_invite");
    await page.locator("#create").click();
    await state(page, "02-registered", "#device > p:first-child", "intro");
    await open(page, `${stand.base}/`);
    await state(page, "03-session", "#device > p:first-child", "intro");
    // the front desk lost while asking, on the same load: the page ends with its line alone
    await page.route("**/v1/**", (r) => r.abort());
    await page.locator("#question").fill("Are you free on Friday evening?");
    await page.locator("#send").click();
    await state(page, "03b-lost-while-asking", "#intro-note[data-w=down_note]", "down");
    await page.unroute("**/v1/**");

    // another asker's fresh invite while signed in, then Sign out on the same load
    const invite = await stand.control("invite", { asker: "as_eli", person: "pe_eli" });
    await open(page, `${stand.base}/${invite.fragment}`);
    await state(page, "04-other-signed-in", "#sign-out", null);
    if (await page.locator("#sign-out").isVisible()) {
      await page.locator("#sign-out").click();
      await state(page, "05-signed-out", "#create", "heading_invite");
    }

    // the new invite's passkey, then signed out with no invite left: only Sign in
    await page.locator("#create").click();
    await page.locator("#device > p:first-child").waitFor();
    await page.evaluate(() => fetch("/v1/session", { method: "DELETE" }));
    await open(page, `${stand.base}/`);
    await state(page, "06-sign-in", "#login", "heading_signin");

    // a link with another fingerprint: the pin is not replaced silently
    await open(page, `${stand.base}/${stand.fragment.replace(/f=[0-9a-f]{64}/, `f=${"ab".repeat(32)}`)}`);
    await state(page, "07-reset", "#reset-go", null);

    // a browser that never saw the invite
    const bare = await fresh();
    await open(bare, `${stand.base}/`);
    await state(bare, "08-new-device", "#newdevice", "heading_signin");

    // a browser without passkeys
    const old = await fresh(() => delete window.PublicKeyCredential);
    await open(old, `${stand.base}/${stand.fragment}`);
    await state(old, "09-no-passkeys", "#nopasskey", null);

    // the used invite in a browser without its passkey: a dead link
    const other = await fresh();
    await open(other, `${stand.base}/${stand.fragment}`);
    await other.locator("#create").click();
    await state(other, "10-link-dead", "#intro-note[data-w=link_dead_note]", "link_dead");

    // the front desk down behind a live edge
    await stand.control("down", { on: true });
    await open(page, `${stand.base}/`);
    await state(page, "11-down", "#intro-note[data-w=down_note]", "down");
  } catch (e) {
    return found(e);
  } finally {
    for (const ctx of contexts) await ctx.close();
    stand.p.kill();
  }
  return bad;
}

for (const lang of ["en", "ru"])
  test(`each state shows its own heading and its note, the form's only over the form (${lang})`, { skip }, async () => {
    assert.deepEqual(await walk({}, lang, true), []);
  });

// [what, text in app.js (exactly once), replacement]. No mutant leaves the heading out of PANELS: every state that
// follows another on one load (the passkey made, signed out, a dead link, the front desk lost) sets its own heading,
// and the ones with none (another invite, a reset, no passkeys) come only on a load of their own
const MUTANTS = [
  ["the form's heading never shown", '  $("ask").hidden = false;\n  heading("intro");\n', '  $("ask").hidden = false;\n'],
  ["the form's heading over every state", '  for (const id of PANELS) $(id).hidden = true;\n  if (pinState',
   '  for (const id of PANELS) $(id).hidden = true;\n  heading("intro");\n  if (pinState'],
  ["the invite and sign-in headings swapped", 'heading(store.invite ? "heading_invite" : "heading_signin");',
   'heading(store.invite ? "heading_signin" : "heading_invite");'],
  ["no note under a heading", '  note.hidden = !(`${key}_note` in W);', "  note.hidden = true;"],
  ["a dead link's words in a card, with no heading", "    $(\"message\").hidden = true;\n    $(\"again\").hidden = key !== \"down\";\n    return heading(key);",
   "    return show(\"message\", say(key));"],
];

test("each mutant of the heading's rule is caught", { skip }, async () => {
  const dir = mkdtempSync(join(tmpdir(), "asker-heading-mut-"));
  try {
    for (const [i, [what, text, repl]] of MUTANTS.entries()) {
      const bad = await walk({ ASKER_PAGE_DIR: mutantPage(join(dir, String(i)), what, text, repl) });
      assert.notDeepEqual(bad, [], `no check caught the mutant: ${what}`);
      console.log(`mutant caught: ${what}: ${bad.join("; ")}`);
    }
  } finally {
    rmSync(dir, { recursive: true, force: true });
  }
});
