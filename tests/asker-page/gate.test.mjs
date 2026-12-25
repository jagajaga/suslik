// SPDX-License-Identifier: AGPL-3.0-only
// A compromised desk-gate against the asker page in Chromium (tests/asker-page/stand.py, control gate_forge). The gate
// holds its own keys and serves what it likes, but cannot sign as the owner, desk-core or the day signer. For each
// thing it can change about an answer (an automatic answer's text, its ask, its ask's hash, its asker, the id it is
// served under; the owner's answer to another ask, to an earlier ask in the same words, and to another asker under a
// session that says it is hers) the page shows the answer as one it could not check, never its text; an automatic
// answer served under an id this browser never sent reads as asked on another device, where it is never shown. At two
// widths, with a screenshot of each.
//
// Then the same run against mutants of app.js (and one of lib.js), each re-pinned in its own copy of the page
// (ASKER_PAGE_DIR): every mutant must show some forged text, so each check the page makes for itself is one this test
// sees fail.
import assert from "node:assert/strict";
import { mkdirSync, mkdtempSync, rmSync } from "node:fs";
import { tmpdir } from "node:os";
import { join } from "node:path";
import { after, before, test } from "node:test";
import { SHOTS, WIDTHS, chromium, mutantPage, pageWithAuthenticator, shot, skip, startStand } from "./kit.mjs";

// the start of the line, which names the owner only when the signed name is verified
const UNCHECKED = "An answer came, but this page couldn't check it came from";
// an automatic answer under an id this browser never sent reads as one asked on another device: checked only where it
// was asked, so never shown here
const ELSEWHERE_AUTO = "An automatic answer may have come. Check the device you asked from.";
const CASES = ["auto_text", "auto_ask", "auto_ask_sha256", "auto_asker", "auto_id", "owner_ask", "owner_asker",
               "owner_again"];

// [what, the case that must show its text, text in app.js (exactly once), replacement, the file when not app.js]
const MUTANTS = [
  ["answers matched by the gate's ask hash too", "auto_id", "(x) => x.id === item.id)",
   "(x) => x.id === item.id || x.h === item.ask_sha256)"],
  ["the gate's ask hash checked against itself", "auto_ask_sha256", "askSha256: mine?.h,", "askSha256: item.ask_sha256,"],
  ["the session's asker taken over the invite's", "auto_asker", '  $("ask").hidden = false;\n',
   '  if (store.asker && session.asker !== store.asker) store.asker = session.asker;\n' +
   '  $("ask").hidden = false;\n'],
  ["the owner's answer matched by its ask hash alone (lib.js)", "owner_again",
   "  if (l.ask !== askId || l.ask_sha256 !== askSha256)",
   "  if (l.ask_sha256 !== askSha256)", "lib.js"],
];

let browser;
before(async () => {
  if (skip) return;
  browser = await chromium.launch();
  mkdirSync(SHOTS, { recursive: true });
});
after(async () => browser?.close());

/** Enrol one browser on a fresh stand, then each of `cases` on its own new ask: {case: forged text it showed, or ""}.
 *  `strict`: also check that each case adds one refused answer, in its own card, and take the screenshots. */
async function run(env = {}, strict = false, cases = CASES) {
  const stand = await startStand(env);
  const { base, fragment, control } = stand;
  const { ctx, page } = await pageWithAuthenticator(browser, WIDTHS[0]);
  const shown = {};
  try {
    await page.goto(`${base}/${fragment}`);
    await page.getByRole("button", { name: "Create a passkey" }).click();
    await page.getByText("Waiting for Alex to start the check").waitFor();
    await control("pending");
    await control("confirm");
    await page.reload();
    await page.locator("#question").waitFor();
    for (const [i, c] of cases.entries()) {
      const q = `Question ${i + 1}: are you free on Friday?`;
      await page.locator("#question").fill(q);
      await page.getByRole("button", { name: "Send", exact: true }).click();
      await page.locator("#asks .card", { hasText: q }).first().waitFor();
      await page.reload();
      await page.locator("#asks .card", { hasText: q }).first().waitFor();
      const before = await page.getByText(UNCHECKED).count();
      const beforeAuto = await page.getByText(ELSEWHERE_AUTO).count();
      const { forged } = await control("gate_forge", { case: c });
      await page.reload();
      // a case that serves the answer under another id leaves this ask's own card waiting, so wait for either
      await page.locator("#asks .card", { hasText: q }).first().waitFor();
      const refused = c === "auto_id" ? page.getByText(ELSEWHERE_AUTO).nth(beforeAuto)
        : page.getByText(UNCHECKED).nth(before);
      await refused.or(page.getByText(forged)).first().waitFor();
      shown[c] = (await page.getByText(forged).count()) ? forged : "";
      if (strict && !shown[c] && c === "auto_id") {
        assert.equal(await page.getByText(UNCHECKED).count(), before, `${c}: no false alarm`);
        assert.equal(await page.locator("#asks .card", { hasText: "Asked on another device" }).getByText(ELSEWHERE_AUTO)
          .count(), beforeAuto + 1, `${c}: one more, under "Asked on another device"`);
      } else if (strict && !shown[c]) {
        assert.equal(await page.getByText(UNCHECKED).count(), before + 1, `${c}: one more answer refused`);
        await page.locator("#asks .card", { hasText: q }).getByText(UNCHECKED).waitFor();
      }
      if (strict) {
        for (const width of WIDTHS) {
          await page.setViewportSize({ width, height: 900 });
          await shot(page, `gate-${c}`);
        }
        await page.setViewportSize({ width: WIDTHS[0], height: 900 });
      }
      await control("gate_forge", { case: "off" });
    }
  } finally {
    await ctx.close();
    stand.p.kill();
  }
  return shown;
}

test("a compromised gate gets no changed answer shown as the owner's", { skip }, async () => {
  const shown = await run({}, true);
  assert.deepEqual(shown, Object.fromEntries(CASES.map((c) => [c, ""])));
});

test("each check the page makes for itself is one a case sees fail", { skip }, async () => {
  const dir = mkdtempSync(join(tmpdir(), "asker-page-mut-"));
  try {
    for (const [i, [what, want, text, repl, file]] of MUTANTS.entries()) {
      const shown = await run({ ASKER_PAGE_DIR: mutantPage(join(dir, String(i)), what, text, repl, file) }, false, [want]);
      assert.ok(shown[want], `${want} did not catch the mutant: ${what}`);
      console.log(`mutant caught: ${what}: ${want}`);
    }
  } finally {
    rmSync(dir, { recursive: true, force: true });
  }
});
