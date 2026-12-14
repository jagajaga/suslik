// SPDX-License-Identifier: AGPL-3.0-only
// A compromised desk-gate against the asker page in Chromium (tests/asker-page/stand.py, control gate_forge). The gate
// holds its own keys and serves what it likes, but cannot sign as the owner, desk-core or the day signer. For each
// thing it can change about an answer (an automatic answer's text, its ask, its ask's hash, its asker, the id it is
// served under; the owner's answer to another ask, and to another asker under a session that says it is hers) the
// page shows the answer as one it could not check, never its text. At two widths, with a screenshot of each.
//
// Then the same run against mutants of app.js, each re-pinned in its own copy of the page (ASKER_PAGE_DIR): every
// mutant must show some forged text, so each check the page makes for itself is one this test sees fail.
import assert from "node:assert/strict";
import { cpSync, mkdirSync, mkdtempSync, readFileSync, rmSync, writeFileSync } from "node:fs";
import { createHash } from "node:crypto";
import { tmpdir } from "node:os";
import { dirname, join } from "node:path";
import { fileURLToPath } from "node:url";
import { after, before, test } from "node:test";
import { SHOTS, WIDTHS, chromium, pageWithAuthenticator, shot, skip, startStand } from "./kit.mjs";

const HERE = dirname(fileURLToPath(import.meta.url));
const PAGE = join(HERE, "..", "..", "stack", "public", "asker");
const UNCHECKED = "An answer arrived that this page could not check, so it is not shown.";
const CASES = ["auto_text", "auto_ask", "auto_ask_sha256", "auto_asker", "auto_id", "owner_ask", "owner_asker"];

// [what, text in app.js (exactly once), replacement]
const MUTANTS = [
  ["answers matched by the gate's ask hash too", "(x) => x.id === item.id)",
   "(x) => x.id === item.id || x.h === item.ask_sha256)"],
  ["the gate's ask hash checked against itself", "askSha256: mine?.h,", "askSha256: item.ask_sha256,"],
  ["the session's asker taken over the invite's", '  $("ask").hidden = false;\n  $("question").focus();',
   '  if (store.asker && session.asker !== store.asker) store.asker = session.asker;\n' +
   '  $("ask").hidden = false;\n  $("question").focus();'],
];

let browser;
before(async () => {
  if (skip) return;
  browser = await chromium.launch();
  mkdirSync(SHOTS, { recursive: true });
});
after(async () => browser?.close());

/** Enrol one browser on a fresh stand, then each case on its own new ask: {case: forged text it showed, or ""}.
 *  `strict`: also check that each case adds one refused answer, in its own card, and take the screenshots. */
async function run(env = {}, strict = false) {
  const stand = await startStand(env);
  const { base, fragment, control } = stand;
  const { ctx, page } = await pageWithAuthenticator(browser, WIDTHS[0]);
  const shown = {};
  try {
    await page.goto(`${base}/${fragment}`);
    await page.getByRole("button", { name: "Create a passkey" }).click();
    await page.getByText("Waiting for Alex to confirm this device.").waitFor();
    await control("pending");
    await control("confirm");
    await page.reload();
    await page.locator("#question").waitFor();
    for (const [i, c] of CASES.entries()) {
      const q = `Question ${i + 1}: are you free on Friday?`;
      await page.locator("#question").fill(q);
      await page.getByRole("button", { name: "Send" }).click();
      await page.locator("#holding").getByText("I'll check with Alex.").waitFor();
      await page.reload();
      await page.locator("#asks .card", { hasText: q }).first().waitFor();
      const before = await page.getByText(UNCHECKED).count();
      const { forged } = await control("gate_forge", { case: c });
      await page.reload();
      // a case that serves the answer under another id leaves this ask's own card waiting, so wait for either
      await page.locator("#asks .card", { hasText: q }).first().waitFor();
      await page.getByText(UNCHECKED).nth(before).or(page.getByText(forged)).first().waitFor();
      shown[c] = (await page.getByText(forged).count()) ? forged : "";
      if (strict && !shown[c]) {
        assert.equal(await page.getByText(UNCHECKED).count(), before + 1, `${c}: one more answer refused`);
        if (c !== "auto_id")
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

const sri = (data) => `sha256-${createHash("sha256").update(data).digest("base64")}`;

test("each check the page makes for itself is one a case sees fail", { skip }, async () => {
  const app = readFileSync(join(PAGE, "app.js"), "utf8");
  const html = readFileSync(join(PAGE, "index.html"), "utf8");
  assert.equal(html.split(sri(app)).length, 2, "index.html pins app.js");
  const dir = mkdtempSync(join(tmpdir(), "asker-page-mut-"));
  try {
    for (const [i, [what, text, repl]] of MUTANTS.entries()) {
      assert.equal(app.split(text).length, 2, `the mutant's text is in app.js once: ${what}`);
      const d = join(dir, String(i));
      cpSync(PAGE, d, { recursive: true });
      const mutated = app.replace(text, repl);
      writeFileSync(join(d, "app.js"), mutated);
      writeFileSync(join(d, "index.html"), html.replace(sri(app), sri(mutated)));
      const shown = await run({ ASKER_PAGE_DIR: d });
      assert.ok(Object.values(shown).some(Boolean), `no case caught the mutant: ${what}`);
      console.log(`mutant caught: ${what}: ${Object.keys(shown).filter((c) => shown[c]).join(", ")}`);
    }
  } finally {
    rmSync(dir, { recursive: true, force: true });
  }
});
