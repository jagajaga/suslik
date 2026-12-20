// SPDX-License-Identifier: AGPL-3.0-only
// A phone that changes network while the page loads loses every request in flight (net::ERR_NETWORK_CHANGED): the page
// asks again a few times before it says the front desk can't be reached, and then offers Try again. Only a GET that got
// no answer at all is repeated: never a POST, and never an answer, whatever its status. Against a real desk-gate on a
// stand of its own; the requests are lost in the browser.
import assert from "node:assert/strict";
import { mkdirSync, mkdtempSync, rmSync } from "node:fs";
import { tmpdir } from "node:os";
import { join } from "node:path";
import { after, before, test } from "node:test";
import { SHOTS, WIDTHS, chromium, eachMutant, findings, found, mutantPage, pageWithAuthenticator, shots, skip,
         startStand } from "./kit.mjs";
import { WORDS } from "../../stack/public/asker/words.js";

const QUESTION = "Are you free on Friday?";
let browser;
before(async () => {
  if (skip) return;
  browser = await chromium.launch();
  mkdirSync(SHOTS, { recursive: true });
});
after(async () => browser?.close());

/** One browser through a lost request at each step of a load: what went wrong, [] when nothing did. */
async function life(env = {}, lang = "en", shoot = false) {
  const bad = findings(env);
  const W = WORDS[lang];
  const stand = await startStand(env);
  const { ctx, page } = await pageWithAuthenticator(browser, WIDTHS[0], lang === "ru" ? "ru-RU" : "en-GB");
  page.setDefaultTimeout(8000);
  const sent = {};
  page.on("request", (r) => {
    const k = `${r.method()} ${new URL(r.url()).pathname}`;
    sent[k] = (sent[k] || 0) + 1;
  });
  const count = async (k, act) => {
    const was = sent[k] || 0;
    await act();
    return (sent[k] || 0) - was;
  };
  const shows = (sel) => page.locator(sel).first().waitFor({ timeout: 8000 }).then(() => true, () => false);
  const want = async (what, sel) => {
    if (!(await shows(sel))) bad.push(`${what}: ${sel} not shown, the heading is ${await page.locator("h1").getAttribute("data-w")}`);
  };
  const DOWN = "#intro-note[data-w=down_note]:not([hidden])";
  const lose = (path, times) => page.route(`**${path}`, (r) => r.abort("internetdisconnected"), { times });
  const again = page.locator("#try-again");
  try {
    await lose("/v1/session", 1);
    await page.goto(`${stand.base}/${stand.fragment}`);
    await want("the session lost once", "#create");
    await page.locator("#create").click();
    await want("registered", "#question");
    await stand.control("pending");                    // the owner's signed nonce: the page shows its code
    await lose("/v1/approvers", 1);
    await page.reload();
    await want("the chain lost once", "#question");
    await want("the chain lost once", "#code-row:not([hidden])");
    await lose("/v1/nonce", 1);
    await page.reload();
    await want("the nonce lost once", "#code-row:not([hidden])");

    // the network gone while asking: the one POST, the page's line, and what was typed still there afterwards
    await page.locator("#question").fill(QUESTION);
    await page.route("**/v1/**", (r) => r.abort("internetdisconnected"));
    const posts = await count("POST /v1/asks/options", async () => {
      await page.locator("#send").click();
      await want("lost while asking", DOWN);
    });
    if (posts !== 1) bad.push(`a POST sent ${posts} times`);
    if (!(await again.isVisible())) return [...bad, "no Try again when the front desk can't be reached"];
    if ((await again.textContent()) !== W.try_now) bad.push(`Try now reads ${await again.textContent()}`);
    if (await page.locator("#ask").isVisible()) bad.push("the form shown under the line");
    if (shoot) await shots(page, `network-${lang}-down`);
    // Try again is back once its four tries are over: 3.2 s of the page's own pauses, and four requests through this
    // process, which a busy CI box made take over 8 s (20 Dec). 15 s, as the page's loads get elsewhere
    const gets = await count("GET /v1/session", async () => {
      await again.click();
      if (!(await again.isDisabled())) bad.push("Try again can be pressed while it tries");
      await page.waitForFunction(() => !document.getElementById("try-again").disabled, null, { timeout: 15000 });
    });
    if (gets !== 4) bad.push(`a lost GET sent ${gets} times, not 4`);
    if (!(await page.locator(DOWN).isVisible()) || !(await again.isVisible())) bad.push("the line gone while nothing answers");
    await page.unroute("**/v1/**");
    await again.click();
    await want("the network back", "#question");
    if (await again.isVisible()) bad.push("Try again left up once the page is back");
    if ((await page.locator("#question").inputValue()) !== QUESTION) bad.push("the typed question lost");

    // an answer is taken as it is: a front desk down behind a live edge, asked once
    await page.route("**/v1/session", (r) => r.fulfill({ status: 503, body: "" }));
    const asked = await count("GET /v1/session", async () => {
      await page.reload();
      await want("a 503", DOWN);
    });
    if (asked !== 1) bad.push(`a 503 asked for ${asked} times`);
    if (await count("GET /v1/session", async () => {
      await again.click();
      await page.waitForFunction(() => !document.getElementById("try-again").disabled, null, { timeout: 15000 });
    }) !== 1 || !(await page.locator(DOWN).isVisible())) bad.push("a 503 to Try again ends the line");
  } catch (e) {
    if (e.name === "TimeoutError") return [...bad, `stuck: ${e.message.split("\n")[0]}`];
    return found(e);
  } finally {
    await ctx.close();
    stand.p.kill();
  }
  return bad;
}

for (const lang of ["en", "ru"])
  test(`a request lost while the page loads is asked again, and a front desk out of reach can be tried again (${lang})`,
       { skip }, async () => assert.deepEqual(await life({}, lang, true), []));

// [what, text in app.js (exactly once), replacement]
const MUTANTS = [
  ["a lost GET never asked again", "const PAUSES_MS = [300, 900, 2000];", "const PAUSES_MS = [];"],
  ["the chain asked for once", 'await getOnLoad("/v1/approvers")', 'await api("GET", "/v1/approvers")'],
  ["the nonce asked for once", 'await getOnLoad("/v1/nonce")', 'await api("GET", "/v1/nonce")'],
  ["any bad answer asked for again", "    if (r.status !== 0) break;", "    if (r.status !== 0 && r.status < 500) break;"],
  ["no way to try again", '      $("again").hidden = false;\n      retryLater();', "      retryLater();"],
  ["Try again left up", '"signin", "again", "other"', '"signin", "other"'],
  ["Try again pressed while it tries", "  b.disabled = true;\n", ""],
  ["Try again starts over with nothing reached", "  if (status !== 0 && status < 500) await start();", "  $(\"again\").hidden = true;\n  await start();"],
  ["Try again reloads the page", "  if (status !== 0 && status < 500) await start();", "  location.reload();"],
];

test("each mutant of the page's handling of a lost request is caught", { skip }, async () => {
  const dir = mkdtempSync(join(tmpdir(), "asker-net-mut-"));
  try {
    await eachMutant(MUTANTS, 3, async ([what, text, repl], i) => {
      const bad = await life({ ASKER_PAGE_DIR: mutantPage(join(dir, String(i)), what, text, repl) });
      assert.ok(bad.length > 0, `no check caught the mutant: ${what}`);
      console.log(`mutant caught: ${what}: ${bad.join("; ")}`);
    });
  } finally {
    rmSync(dir, { recursive: true, force: true });
  }
});
