// SPDX-License-Identifier: AGPL-3.0-only
// The asker's time zone goes with every question, and no day or hour is ever worked out from a guessed one. A browser
// that names none is told so in the form and again on Send, before any passkey prompt; one that names a zone that does
// not exist is refused by desk-gate and shown the same line. Either way the question stays in its box. An old name of
// a zone is taken. Pictured at a phone's and a desktop's width in both languages; each mutant of app.js is caught.
import assert from "node:assert/strict";
import { mkdirSync, mkdtempSync, rmSync } from "node:fs";
import { tmpdir } from "node:os";
import { join } from "node:path";
import { after, before, test } from "node:test";
import { SHOTS, WIDTHS, chromium, mutantPage, pageWithAuthenticator, shots, skip, startStand } from "./kit.mjs";

const EN = { locale: "en-GB",
             line: "Your device's time zone couldn't be read. Check its date and time settings." };
const RU = { locale: "ru-RU",
             line: "Не удалось определить часовой пояс вашего устройства. Проверьте настройки даты и времени." };
const TEXT = "Are you free on Friday?";

let browser;
before(async () => {
  if (skip) return;
  browser = await chromium.launch();
  mkdirSync(SHOTS, { recursive: true });
});
after(async () => browser?.close());

/** One asker whose browser names the zone in localStorage "zone"; their passkey's uses are counted. Returns what went
 *  wrong, [] when nothing did. */
async function zoneLife(stand, W = EN, shoot = "") {
  const bad = [];
  const { base, fragment, control } = stand;
  const { ctx, page } = await pageWithAuthenticator(browser, WIDTHS[0], W.locale);
  await page.addInitScript(() => {
    const real = Intl.DateTimeFormat.prototype.resolvedOptions;
    Intl.DateTimeFormat.prototype.resolvedOptions = function () {
      const z = localStorage.getItem("zone");
      return { ...real.call(this), ...(z === null ? {} : { timeZone: z === "none" ? undefined : z }) };
    };
    const get = navigator.credentials.get.bind(navigator.credentials);
    window.prompts = 0;
    navigator.credentials.get = (o) => { window.prompts += 1; return get(o); };
  });
  const open = async (zone) => {
    await page.evaluate((z) => localStorage.setItem("zone", z), zone);
    await page.reload();
    await page.locator("#question").waitFor();
  };
  const message = page.locator("#message");
  const form = () => page.locator("#ask").textContent();
  const send = async () => {
    await page.locator("#question").fill(TEXT);
    await page.locator("#send").click();
    await page.locator("#message:not([hidden]), #asks > *").filter({ hasText: /\S/ }).first()
      .waitFor({ timeout: 10000 });
  };
  const refused = async (what, prompts) => {
    const said = (await message.isVisible()) ? (await message.textContent()).trim() : "nothing";
    if (said !== W.line) bad.push(`${what}: ${said}`);
    if (await page.locator("#question").inputValue() !== TEXT) bad.push(`${what}: the question is gone from its box`);
    const asked = await page.evaluate(() => window.prompts);
    if (asked !== prompts) bad.push(`${what}: ${asked} passkey prompts`);
  };
  try {
    await page.goto(`${base}/${fragment}`);
    await page.locator("#create").click();
    await page.locator("#device:not([hidden])").waitFor();
    await control("pending");
    await control("confirm");

    await open("none");
    if (!(await form()).includes(W.line)) bad.push("no zone: the form does not say so");
    if (shoot) await shots(page, `zone-1-none-${shoot}`);
    await send();
    await refused("no zone", 0);
    if (shoot) await shots(page, `zone-2-none-sent-${shoot}`);

    await open("Etc/Unknown");
    await send();
    await refused("a zone that does not exist", 1);
    const said = await form();
    if (!said.includes(W.line) || said.includes("Etc/Unknown")) bad.push("a zone that does not exist: the form still names it");
    if (shoot) await shots(page, `zone-3-unknown-${shoot}`);

    await open("Asia/Calcutta");                          // what many a browser still calls Asia/Kolkata
    await send();
    if (await message.isVisible()) bad.push(`an old name: ${(await message.textContent()).trim()}`);
    if (await page.locator("#asks > *").count() !== 1) bad.push("not one question was sent, under the old name");
  } finally {
    await ctx.close();
  }
  return bad;
}

for (const [lang, W] of [["en", EN], ["ru", RU]]) {
  test(`a question with no time zone, or with one that does not exist, is kept in its box and told why (${lang})`,
       { skip }, async () => {
    const stand = await startStand();
    try {
      assert.deepEqual(await zoneLife(stand, W, lang), []);
    } finally {
      stand.p.kill();
    }
  });
}

// [what, text in app.js (exactly once), replacement]
const MUTANTS = [
  ["no zone sent as UTC", 'resolvedOptions().timeZone || ""', 'resolvedOptions().timeZone || "UTC"'],
  ["no zone told only after the passkey", '  if (!tz) return fail("tz");\n', ""],
  ["the form silent about it", '!tz && e.dataset.w === "tz_note" ? "tz" : e.dataset.w', "e.dataset.w"],
  ["the form names a zone that was refused", 'if (error === "tz") {', "if (false) {"],
  ["the gate's refusal a generic error", '["too_long", "tz", "busy"]', '["too_long", "busy"]'],
];

test("each mutant of the page's handling of a time zone is caught", { skip }, async () => {
  const dir = mkdtempSync(join(tmpdir(), "asker-zone-mut-"));
  try {
    for (const [i, [what, text, repl]] of MUTANTS.entries()) {
      const stand = await startStand({ ASKER_PAGE_DIR: mutantPage(join(dir, String(i)), what, text, repl) });
      try {
        const bad = await zoneLife(stand);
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
