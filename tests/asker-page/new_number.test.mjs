// SPDX-License-Identifier: AGPL-3.0-only
// The number the owner asks for, against a real desk-gate (stand.py). The owner sends a number, calls or meets the
// person and asks which number they see, then taps it in his app. The page says so: he will call or meet them and ask
// for it, and they must not send it in a message (anyone with the link could). Nothing beside it offers to copy it.
// When the owner sends a new number ("Send a new number"), an open page shows it in place of the old one, with no
// reload: GET /v1/session names which nonce is there (`nonce_id`), never the nonce or the number. At a phone's width
// and a desktop's. Then mutants of app.js, each re-pinned in its own copy of the page: each must make a check fail.
import assert from "node:assert/strict";
import { mkdtempSync, rmSync } from "node:fs";
import { tmpdir } from "node:os";
import { join } from "node:path";
import { after, before, test } from "node:test";
import { WIDTHS, chromium, eachMutant, findings, found, mutantPage, pageWithAuthenticator, shots, skip,
         startStand } from "./kit.mjs";

const ASK = "Alex will call or meet you and ask for this number";
const NOTE = "Say it then. Don't send it in a message: anyone with your link could send one.";

let browser;
before(async () => {
  if (skip) return;
  browser = await chromium.launch();
});
after(async () => browser?.close());

/** The number shown, digits only ("" when none). */
const shown = (page) => page.locator("#code").evaluate((e) => (e.checkVisibility() ? e.textContent : ""))
  .then((t) => t.replace(/\D/g, ""));

/** Waits up to `ms` for the page to show `code` (it asks the gate again every 15 s): whether it came. */
async function comes(page, code, ms = 25000) {
  for (const end = Date.now() + ms; Date.now() < end; await page.waitForTimeout(250))
    if ((await shown(page)) === code) return true;
  return false;
}

/** The whole run at one width on a fresh stand: returns what went wrong, [] when nothing did. */
async function run(width, env = {}, pictures = false) {
  const bad = findings(env);
  const stand = await startStand(env);
  const { control } = stand;
  const { ctx, page } = await pageWithAuthenticator(browser, width);
  try {
    await page.goto(`${stand.base}/${stand.fragment}`);
    await page.getByRole("button", { name: "Create a passkey" }).click();
    await page.getByText("Waiting for Alex to start the check").waitFor();

    // the owner taps "Send the number": the number comes without a reload, with the words of his flow
    const first = (await control("pending")).code;
    if (!(await comes(page, first))) bad.push(`the first number never came: ${await shown(page)}`);
    const step = page.locator("#step-code");
    if ((await step.locator("b").textContent()) !== ASK) bad.push(`the number's title: ${await step.locator("b").textContent()}`);
    if ((await step.locator(":scope > span").textContent()) !== NOTE)
      bad.push(`the number's note: ${await step.locator(":scope > span").textContent()}`);
    const buttons = await page.locator("#device button").evaluateAll((bs) => bs.filter((b) => b.checkVisibility())
      .map((b) => b.textContent));
    if (buttons.length) bad.push(`a button beside the number: ${buttons.join(", ")}`);
    if (pictures) await shots(page, "number-1-first");

    // what the page polls says which nonce is there, never the nonce or the number made from it
    const session = await page.evaluate(() => fetch("/v1/session").then((r) => r.text()));
    const nonce = await page.evaluate(() => fetch("/v1/nonce").then((r) => r.json()).then((d) => d.nonce.leaf.body.nonce));
    if (!/"nonce_id":"[0-9a-f]{16}"/.test(session.replace(/\s/g, ""))) bad.push(`no nonce id: ${session}`);
    for (const secret of [nonce, first]) if (session.includes(secret)) bad.push(`the session carries ${secret}`);

    // "Send a new number": the open page shows the new one in place of the old, still with no reload
    const second = (await control("nonce")).code;
    assert.notEqual(second, first);
    if (!(await comes(page, second))) bad.push(`the new number never came without a reload: ${await shown(page)}`);
    if (pictures) await shots(page, "number-2-new");
  } catch (e) {
    return found(e);
  } finally {
    await ctx.close();
    stand.p.kill();
  }
  return bad;
}

test("the page asks for the number by call, and shows a new number without a reload", { skip, timeout: 180000 },
     async () => {
  for (const width of WIDTHS) assert.deepEqual(await run(width, {}, width === WIDTHS[0]), [], `at ${width}`);
});

// [what, text (exactly once in the file), replacement, file (app.js unless given)]
const MUTANTS = [
  ["a new number only after a reload", " || r.doc.nonce_id !== session.nonce_id) {", ") {"],
  ["the page asks for the number by message", JSON.stringify(NOTE),
   JSON.stringify("The same way you got the link: in a message, or say it."), "words.js"],
];

test("each mutant of the number's step is caught", { skip, timeout: 300000 }, async () => {
  const dir = mkdtempSync(join(tmpdir(), "asker-number-mut-"));
  try {
    await eachMutant(MUTANTS, 2, async ([what, text, repl, file], i) => {
      const bad = await run(WIDTHS[0], { ASKER_PAGE_DIR: mutantPage(join(dir, String(i)), what, text, repl, file) });
      assert.ok(bad.length > 0, `no check caught the mutant: ${what}`);
      console.log(`mutant caught: ${what}: ${bad.join("; ")}`);
    });
  } finally {
    rmSync(dir, { recursive: true, force: true });
  }
});
