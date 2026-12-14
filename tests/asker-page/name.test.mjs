// SPDX-License-Identifier: AGPL-3.0-only
// The owner's name an invite link carries (`n`, PROTOCOL.md "The invite link") on the asker page in Chromium, at a
// phone's width and a desktop's: before sign-in it shows as the link's word, as plain text in an isolated run, never
// as the owner's signed name; after sign-in it is gone and only the signed name shows. A name with controls or bidi
// overrides renders inert, and a long one is cut at 64 grapheme clusters without overflowing its card. Mutants of
// app.js, each re-pinned in its own copy of the page, are each caught.
import assert from "node:assert/strict";
import { mkdirSync, mkdtempSync, rmSync } from "node:fs";
import { tmpdir } from "node:os";
import { join } from "node:path";
import { after, before, test } from "node:test";
import { SHOTS, WIDTHS, chromium, mutantPage, pageWithAuthenticator, shot, skip, startStand } from "./kit.mjs";

const b64u = (s) => Buffer.from(s, "utf8").toString("base64url");
const FAMILY = "\u{1F468}‍\u{1F469}‍\u{1F467}‍\u{1F466}";
// forged: an emoji family, markup and a trailing override the page must drop
const FORGED = `Mallory ${FAMILY} <b>Boss</b>‮`;
const FORGED_SHOWN = `Mallory ${FAMILY} <b>Boss</b>`;
const LONG = "Bartholomew Fitzwilliam Montgomery-Abernathy, Keeper of the Invented Shire Lighthouse";
const LONG_SHOWN = [...new Intl.Segmenter("und", { granularity: "grapheme" }).segment(LONG)].slice(0, 64)
  .map((s) => s.segment).join("");
const LABEL = (name) => `Invited by ${name} (as written in the link)`;

let browser;
before(async () => {
  if (skip) return;
  browser = await chromium.launch();
  mkdirSync(SHOTS, { recursive: true });
});
after(async () => browser?.close());

async function linkPage(stand, name, width = WIDTHS[0]) {
  const { ctx, page } = await pageWithAuthenticator(browser, width);
  await page.goto(`${stand.base}/${stand.fragment}&n=${b64u(name)}`);
  await page.getByRole("button", { name: "Create a passkey" }).waitFor();
  return { ctx, page };
}

const at = async (page, width, name) => {
  await page.setViewportSize({ width, height: 900 });
  await shot(page, name);
};

/** The forged name's whole life: what the invite screen shows, then what is left once signed in. Returns what went
 *  wrong, [] when nothing did. */
async function forgedLife(stand, shoot = false) {
  const bad = [];
  const { ctx, page } = await linkPage(stand, FORGED);
  const sent = [];
  page.on("request", (r) => sent.push(`${r.url()} ${JSON.stringify(r.headers())} ${r.postData() || ""}`));
  try {
    if (new URL(page.url()).hash !== "") bad.push("left in the address bar");
    const p = page.locator("#link-name");
    if ((await p.textContent()) !== LABEL(FORGED_SHOWN)) bad.push(`label: ${await p.textContent()}`);
    if (await p.locator("b").count()) bad.push("markup rendered");
    if ((await p.locator("bdi").count()) !== 1) bad.push("not isolated");
    if ((await page.locator("h1").textContent()).includes("Mallory")) bad.push("taken for the owner's name");
    if (shoot) for (const w of WIDTHS) await at(page, w, "name-1-link");
    await page.setViewportSize({ width: WIDTHS[0], height: 900 });
    await page.getByRole("button", { name: "Create a passkey" }).click();
    await page.getByText("Waiting for Alex to confirm this device.").waitFor();
    if (await page.getByText("Mallory").count()) bad.push("still shown once signed in");
    if (!(await page.locator("h1").textContent()).includes("Alex")) bad.push("no signed name once signed in");
    await page.reload();
    await page.getByText("Waiting for Alex to confirm this device.").waitFor();
    if (await page.getByText("Mallory").count()) bad.push("back after a reload");
    if (await page.evaluate(() => Object.values(localStorage).some((v) => v.includes("Mallory"))))
      bad.push("kept in storage");
    if (shoot) for (const w of WIDTHS) await at(page, w, "name-2-signed-in");
    // the fragment is the browser's alone: the name reaches no request and no log
    const seen = sent.join("\n") + stand.log();
    if (seen.includes(b64u(FORGED)) || seen.includes("Mallory") || seen.includes(encodeURIComponent("Mallory")))
      bad.push("sent or logged");
    if (!stand.log().includes("POST /v1/webauthn/register 200")) bad.push("the log scan saw no log");
  } finally {
    await ctx.close();
  }
  return bad;
}

test("a forged link name is the link's word until sign-in, then gone", { skip }, async () => {
  const stand = await startStand();
  try {
    assert.deepEqual(await forgedLife(stand, true), []);
  } finally {
    stand.p.kill();
  }
});

test("controls and bidi overrides render inert; a long name is cut at 64 clusters and wraps", { skip }, async () => {
  const stand = await startStand();
  try {
    for (const width of WIDTHS) {
      let { ctx, page } = await linkPage(stand, "Al‮ex\u0007 ", width);
      assert.equal(await page.locator("#link-name").textContent(), LABEL("Alex"));
      await ctx.close();
      ({ ctx, page } = await linkPage(stand, "‎‮ \u0007", width));    // nothing left: no name at all
      assert.ok(await page.locator("#link-name").isHidden());
      await ctx.close();
      ({ ctx, page } = await linkPage(stand, LONG, width));
      assert.equal(LONG_SHOWN.length, 64);
      assert.equal(await page.locator("#link-name").textContent(), LABEL(LONG_SHOWN));
      // what is painted stays inside its card: no horizontal overflow at either width
      const fits = await page.evaluate(() => {
        const p = document.getElementById("link-name"), card = p.closest(".card");
        const a = p.getBoundingClientRect(), c = card.getBoundingClientRect();
        return p.scrollWidth <= p.clientWidth && a.left >= c.left && a.right <= c.right;
      });
      assert.ok(fits, `the long name overflows at ${width}`);
      await shot(page, "name-3-long");
      await ctx.close();
    }
  } finally {
    stand.p.kill();
  }
});

// [what, text in app.js (exactly once), replacement]
const MUTANTS = [
  ["the link's name left up after sign-in", '  linkName(null);\n  if ("inviteName" in store) {',
   '  if ("inviteName" in store) {'],
  ["the link's name as markup", "  b.textContent = name;", "  b.innerHTML = name;"],
  ["the link's name taken for the owner's", "return ownerName || W.owner_fallback;",
   "return ownerName || store.inviteName || W.owner_fallback;"],
  ["the link's name not isolated", 'document.createElement("bdi")', 'document.createElement("span")'],
  ["the link's name sent to desk-gate", '"/v1/webauthn/register", { invite: token,',
   '"/v1/webauthn/register", { name: store.inviteName, invite: token,'],
  ["the link's name kept after sign-in", '    delete store.inviteName;\n    save(store);\n  }\n',
   "  }\n"],
];

test("each mutant of the page's handling of the link name is caught", { skip }, async () => {
  const dir = mkdtempSync(join(tmpdir(), "asker-name-mut-"));
  try {
    for (const [i, [what, text, repl]] of MUTANTS.entries()) {
      const stand = await startStand({ ASKER_PAGE_DIR: mutantPage(join(dir, String(i)), what, text, repl) });
      try {
        const bad = await forgedLife(stand);
        assert.notDeepEqual(bad, [], `no check caught the mutant: ${what}`);
        console.log(`mutant caught: ${what}: ${bad.join("; ")}`);
      } finally {
        stand.p.kill();
      }
    }
  } finally {
    rmSync(dir, { recursive: true, force: true });
  }
});
