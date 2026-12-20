// SPDX-License-Identifier: AGPL-3.0-only
// The asker id the page pins from its invite link (PROTOCOL.md "What the page binds to"), in Chromium: a link pins it
// only where nothing is pinned yet. Once pinned, a link under the same fingerprint naming another asker re-pins it
// only when its token is fresh and its passkey then registers; a used token, or a fresh one the gate refuses, changes
// nothing (the review's L4: a forged link could otherwise turn every answer on this page into an unchecked one). A
// fresh link for another asker opened while signed in shows one line, to sign out first, with Sign out, and nothing of
// the session's page under it (no form to ask in the other asker's name); no re-pin and no passkey until then, and a
// load without that link shows the session as usual. Signing out ends the session at the gate (DELETE /v1/session)
// and offers the new invite's passkey. Screenshots at both widths, and in Russian. Then mutants of app.js, each
// re-pinned in its own copy of the page, after a green baseline: each must make a check fail; a mutant that breaks the
// run in any other way fails this test.
import assert from "node:assert/strict";
import { mkdirSync, mkdtempSync, rmSync } from "node:fs";
import { tmpdir } from "node:os";
import { join } from "node:path";
import { after, before, test } from "node:test";
import { SHOTS, WIDTHS, chromium, eachMutant, findings, found, mutantPage, pageWithAuthenticator, shots, skip,
         startStand } from "./kit.mjs";

let browser;
before(async () => {
  if (skip) return;
  browser = await chromium.launch();
  mkdirSync(SHOTS, { recursive: true });
});
after(async () => browser?.close());

const asker = (page) => page.evaluate(() => JSON.parse(localStorage.getItem("suslik-asker-v1") || "{}").asker);

const OTHER = "This browser already holds another invite";

/** The whole rule on a fresh stand: returns what went wrong, [] when nothing did. `shoot`: the screenshots too. */
async function life(env = {}, shoot = false) {
  const bad = findings(env);
  const stand = await startStand(env);
  const { ctx, page } = await pageWithAuthenticator(browser, WIDTHS[0]);
  const create = page.getByRole("button", { name: "Create a passkey" });
  const open = async (fragment) => {
    await page.goto("about:blank");             // a new load: from the page itself a link is only a fragment change
    await page.goto(`${stand.base}/${fragment}`);
    await page.locator("h1").waitFor({ state: "attached" });
    await page.waitForLoadState("networkidle");     // the page has fetched what it shows: the rest are checks
  };
  // a check, not a wait the run depends on: false when it does not show in time
  const shows = (loc) => loc.waitFor({ timeout: 5000 }).then(() => true, () => false);
  const registered = () => stand.log().split("POST /v1/webauthn/register 200").length - 1;
  try {
    await open(stand.fragment);
    if ((await asker(page)) !== "as_dana") bad.push(`the first link pinned ${await asker(page)}`);
    await create.click();
    await page.getByText("Waiting for Alex to start the check").waitFor();

    // Dana's own, used token under another asker id: nothing changes, and nothing is offered
    await open(stand.fragment.replace("i=as_dana", "i=as_mallory"));
    if ((await asker(page)) !== "as_dana") bad.push(`a used token re-pinned ${await asker(page)}`);
    if (await page.getByText(OTHER).isVisible()) bad.push("a used token offered as another invite");

    // a real invite for another asker, opened while signed in: one line and Sign out; no re-pin, no passkey
    const invite = await stand.control("invite", { asker: "as_eli", person: "pe_eli" });
    const fragment = `${invite.fragment}&n=${Buffer.from("Alex Lee").toString("base64url")}`;
    await open(fragment);
    if (!(await shows(page.locator("h1", { hasText: OTHER })))) bad.push("signed in: no line about the other invite");
    if ((await asker(page)) !== "as_dana") bad.push(`signed in: a fresh invite re-pinned ${await asker(page)}`);
    if (await create.isVisible()) bad.push("signed in: a passkey offered for the other invite");
    if (registered() !== 1) bad.push(`signed in: ${registered()} registrations`);
    // only the heading and that line: nothing to ask, send or turn on in the signed-in asker's name
    const ofSession = { form: "#question", send: "#send", status: "#device", notify: "#notify-code", history: "#history" };
    const shown = async () => (await Promise.all(Object.entries(ofSession).map(async ([what, sel]) =>
      ((await page.locator(sel).isVisible()) ? [what] : [])))).flat();
    await page.waitForLoadState("networkidle");     // whatever start() fetched to show more has come and gone
    for (const what of await shown()) bad.push(`signed in: the session's ${what} shown under the line`);
    if (shoot) await shots(page, "repin-other-signed-in");

    // the same browser without the link: its session as usual, no line
    await page.goto(`${stand.base}/`);
    if (!(await shows(page.locator("#question")))) bad.push("without the link: the session's form not shown");
    if (await page.getByText(OTHER).isVisible()) bad.push("without the link: the line shown");
    if ((await asker(page)) !== "as_dana") bad.push(`without the link: re-pinned ${await asker(page)}`);

    // the link again: the line, and Sign out
    await open(fragment);
    if (!(await shows(page.locator("h1", { hasText: OTHER })))) bad.push("the link again: no line");

    // Sign out: the gate ends the session; the sign-in screen offers the new invite's passkey
    if (await shows(page.getByRole("button", { name: "Sign out" }))) {
      await page.getByRole("button", { name: "Sign out" }).click();
      if (!(await shows(create))) bad.push("signed out: no passkey offered for the new invite");
      if (await page.getByText(OTHER).isVisible()) bad.push("signed out: the line still shown");
      // the session's signed name goes with it, and the new link's own word shows, as on a fresh load
      if ((await page.locator("h1").textContent()).includes("Alex"))
        bad.push("signed out: the signed name still shown");
      if ((await page.locator("#link-name").textContent()) !== "The link says it's from Alex Lee.")
        bad.push(`signed out: link name ${JSON.stringify(await page.locator("#link-name").textContent())}`);
      const { status } = await page.evaluate(() => fetch("/v1/session").then((r) => ({ status: r.status })));
      if (status !== 404) bad.push(`signed out: the session answers ${status}`);
      if (shoot) await shots(page, "repin-signed-out");
    } else bad.push("signed in: no Sign out");
    if ((await asker(page)) !== "as_dana") bad.push(`signed out: re-pinned ${await asker(page)} before registering`);

    // signed out, a fresh token the gate never issued: offered, refused, nothing changes
    await open(stand.fragment.replace("i=as_dana", "i=as_mallory").replace(/t=[^&]+/, "t=AAAAAAAAAAAAAAAAAAAAAA"));
    if ((await asker(page)) !== "as_dana") bad.push(`a fresh token re-pinned ${await asker(page)} before registering`);
    if (await shows(create)) {
      await create.click();
      await page.getByText("This link doesn't work any more", { exact: true }).waitFor();
    } else bad.push("signed out: a fresh token offered no passkey");
    if ((await asker(page)) !== "as_dana") bad.push(`a refused registration re-pinned ${await asker(page)}`);

    // the real invite again: pinned once its passkey registers
    await open(fragment);
    if (await shows(create)) {
      await create.click();
      await page.getByText("Waiting for Alex to start the check").waitFor();
    } else bad.push("signed out: the real invite offered no passkey");
    if ((await asker(page)) !== "as_eli") bad.push(`a registered invite left ${await asker(page)} pinned`);
  } catch (e) {
    return found(e);
  } finally {
    await ctx.close();
    stand.p.kill();
  }
  return bad;
}

test("a link re-pins the asker only with a fresh token whose passkey registers", { skip }, async () => {
  assert.deepEqual(await life({}, true), []);
});

// Russian runs longer: the notice and, after Sign out, the fresh invite's card, each painted inside its card (text and
// button, no horizontal overflow) at both widths, with screenshots.
test("in Russian, the notice and the signed-out card fit at both widths", { skip }, async () => {
  const { WORDS } = await import("../../stack/public/asker/words.js");
  const ru = WORDS.ru;
  const stand = await startStand();
  const { ctx, page } = await pageWithAuthenticator(browser, WIDTHS[0], "ru-RU");
  const inside = (id) => page.evaluate((id) => {
    const card = document.getElementById(id), c = card.getBoundingClientRect();
    return [...card.querySelectorAll("p, button")].filter((e) => e.getClientRects().length).flatMap((e) => {
      const r = e.getBoundingClientRect();
      return e.scrollWidth <= e.clientWidth + 0.5 && r.left >= c.left && r.right <= c.right && r.bottom <= c.bottom
        ? [] : [`${e.id || e.tagName}: ${r.left.toFixed(1)}-${r.right.toFixed(1)} in ` +
                `${c.left.toFixed(1)}-${c.right.toFixed(1)}`];
    });
  }, id);
  try {
    await page.goto(`${stand.base}/${stand.fragment}`);
    await page.locator("#create").click();
    await page.locator("#check-title").waitFor();
    const invite = await stand.control("invite", { asker: "as_eli", person: "pe_eli" });
    await page.goto("about:blank");
    await page.goto(`${stand.base}/${invite.fragment}&n=${Buffer.from("Алекс Ли").toString("base64url")}`);
    await page.locator("h1", { hasText: ru.other_signed_in }).waitFor();
    assert.equal(await page.locator("#sign-out").textContent(), ru.sign_out);
    for (const width of WIDTHS) {
      await page.setViewportSize({ width, height: 900 });
      assert.deepEqual(await inside("other"), [], `the notice at ${width}`);
    }
    await shots(page, "repin-ru-other-signed-in");
    await page.setViewportSize({ width: WIDTHS[0], height: 900 });
    await page.locator("#sign-out").click();
    await page.locator("#create").waitFor();
    for (const width of WIDTHS) {
      await page.setViewportSize({ width, height: 900 });
      assert.deepEqual(await inside("invite"), [], `the signed-out card at ${width}`);
    }
    await shots(page, "repin-ru-signed-out");
  } finally {
    await ctx.close();
    stand.p.kill();
  }
});

// [what, text in app.js (exactly once), replacement]
const MUTANTS = [
  ["every link re-pins (the review's L4)", "  if (!store.fingerprint || !store.asker) {",
   "  if (true) {"],
  ["a fresh link re-pins before it registers", "    if (inv.asker !== store.asker) store.inviteAsker = inv.asker;",
   "    if (inv.asker !== store.asker) store.asker = inv.asker;"],
  ["a registered link never re-pins", "    store.asker = store.inviteAsker;", "    void 0;"],
  ["no line about the other invite", '    heading("other_signed_in");\n', ""],
  ["no Sign out under the line", '    $("other").hidden = false;\n', ""],
  ["the session's page still shown under the line", '    $("other").hidden = false;\n    return;\n',
   '    $("other").hidden = false;\n'],
  ["the line on every load while an invite waits", "  return otherLink && !!store.inviteAsker;",
   "  return !!store.inviteAsker;"],
  ["sign out leaves the session", '  const r = await api("DELETE", "/v1/session");', "  const r = { status: 200 };"],
  ["sign out never starts again", "  session = null;\n  await start();\n}", "  session = null;\n}"],
];

test("each mutant of the page's asker pin is caught", { skip }, async () => {
  const dir = mkdtempSync(join(tmpdir(), "asker-repin-mut-"));
  try {
    await eachMutant(MUTANTS, 2, async ([what, text, repl], i) => {
      const bad = await life({ ASKER_PAGE_DIR: mutantPage(join(dir, String(i)), what, text, repl) });
      assert.notDeepEqual(bad, [], `no check caught the mutant: ${what}`);
      console.log(`mutant caught: ${what}: ${bad.join("; ")}`);
    });
  } finally {
    rmSync(dir, { recursive: true, force: true });
  }
});
