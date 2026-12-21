// SPDX-License-Identifier: AGPL-3.0-only
// A compromised desk-gate against the asker page, on the real day signer's co-signature (tests/asker-page/stand.py,
// control cosig; cosig_world.py): the automatic answer carries the cosig frontdesk/daysign.py `cosign` wrote after the
// senders' `cosign_check`, not one a test signed. A genuine one shows, labelled automatic. A gate that forges the cosig
// with a key of its own, drops it, swaps it with desk-core's signature, or serves another ask's bind and cosig (over
// the same words) in its place gets the answer shown as one the page could not check, never its text. At two widths, with a
// screenshot of each.
//
// Then mutants of lib.js's verifyAuto, each re-pinned in its own copy of the page: each must show the text of the case
// written against it, so each check is one this leg sees fail.
//
// The co-signing service is #147's (feat/circles-auto-cosign at 5784b2a7). On a branch without it the stand answers
// 501 and this test fails with that reason; it never skips. Checked against #147's daysign.py, sender.py and
// release_world.py merged three-way over this branch (merge base 17769019), which keeps #140's committed forms.
import assert from "node:assert/strict";
import { mkdirSync, mkdtempSync, rmSync } from "node:fs";
import { tmpdir } from "node:os";
import { join } from "node:path";
import { after, before, test } from "node:test";
import { SHOTS, WIDTHS, chromium, mutantPage, pageWithAuthenticator, shots, skip, startStand } from "./kit.mjs";

// the start of the line, which names the owner only when the signed name is verified
const UNCHECKED = "An answer came, but this page couldn't check it came from";
const AUTO = "Automatic answer, as Alex set up";
const CASES = ["genuine", "cosig_forged", "cosig_dropped", "cosig_reordered", "bind_swapped"];

// [what, the case it must show, text in lib.js (exactly once), replacement]
const MUTANTS = [
  ["the cosig's signature unchecked", "cosig_forged",
   '  if (!o || !(await verifyComponent({ obj: b.obj, sig: c.sig, by: c.by }, AUTO_COSIGNER, "bind", chain)))',
   "  if (!o)"],
  ["an answer with no cosig taken on desk-core's bind alone", "cosig_dropped",
   '      !c || typeof c !== "object" || Object.keys(c).sort().join() !== "by,sig") return "bind";\n' +
   "  const o = await verifyComponent(b, BIND_SIGNER, \"bind\", chain);\n" +
   '  if (!o || !(await verifyComponent({ obj: b.obj, sig: c.sig, by: c.by }, AUTO_COSIGNER, "bind", chain)))',
   '      (c && (typeof c !== "object" || Object.keys(c).sort().join() !== "by,sig"))) return "bind";\n' +
   "  const o = await verifyComponent(b, BIND_SIGNER, \"bind\", chain);\n" +
   '  if (!o || (c && !(await verifyComponent({ obj: b.obj, sig: c.sig, by: c.by }, AUTO_COSIGNER, "bind", chain))))'],
  ["each signature checked under the signer its `by` names", "cosig_reordered",
   "  const o = await verifyComponent(b, BIND_SIGNER, \"bind\", chain);\n" +
   '  if (!o || !(await verifyComponent({ obj: b.obj, sig: c.sig, by: c.by }, AUTO_COSIGNER, "bind", chain)))',
   "  const o = await verifyComponent(b, b.by, \"bind\", chain);\n" +
   '  if (!o || !(await verifyComponent({ obj: b.obj, sig: c.sig, by: c.by }, c.by, "bind", chain)))'],
  ["the bound ask not matched to the page's own", "bind_swapped",
   '  if (o.ask !== askId || o.ask_sha256 !== askSha256) return "another ask";\n', ""],
];

let browser;
before(async () => {
  if (skip) return;
  browser = await chromium.launch();
  mkdirSync(SHOTS, { recursive: true });
});
after(async () => browser?.close());

/** Enrol one browser on a fresh stand, then each of `cases` on its own new ask: {case: the text it showed, or ""}.
 *  `strict`: also check that each tampered case adds one refused answer in its own card, and take the screenshots. */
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
      const q = `Question ${i + 1}: are you free that day?`;
      await page.locator("#question").fill(q);
      await page.getByRole("button", { name: "Send", exact: true }).click();
      await page.locator("#asks .card", { hasText: q }).first().waitFor();
      await page.reload();
      const card = page.locator("#asks .card", { hasText: q }).first();
      await card.waitFor();
      const before = await page.getByText(UNCHECKED).count();
      const r = await fetch(`${base}/__stand/cosig`, { method: "POST", body: JSON.stringify({ case: c }) });
      const out = await r.json();
      assert.equal(r.status, 200, `the stand's real day signer: ${out.error || r.status}`);
      await page.reload();
      await card.waitFor();
      await card.getByText(UNCHECKED).or(page.getByText(out.text)).first().waitFor();
      shown[c] = (await page.getByText(out.text).count()) ? out.text : "";
      if (strict && c === "genuine") {
        assert.ok(shown[c], "the real day signer's answer is shown");
        await card.getByText(AUTO).waitFor();
        assert.equal(await page.getByText(UNCHECKED).count(), before, "genuine: nothing refused");
      } else if (strict && !shown[c]) {
        assert.equal(await page.getByText(UNCHECKED).count(), before + 1, `${c}: one more answer refused`);
        await card.getByText(UNCHECKED).waitFor();
      }
      if (strict) await shots(page, `cosig-${c}`);
      await control("cosig", { case: "off" });
    }
  } finally {
    await ctx.close();
    stand.p.kill();
  }
  return shown;
}

test("a compromised gate cannot pass off the day signer's co-signature", { skip }, async () => {
  const shown = await run({}, true);
  assert.deepEqual(Object.keys(shown).filter((c) => shown[c]), ["genuine"]);
});

test("each check of the co-signature is one a case sees fail", { skip }, async () => {
  const dir = mkdtempSync(join(tmpdir(), "asker-page-cosig-"));
  try {
    for (const [i, [what, want, text, repl]] of MUTANTS.entries()) {
      const shown = await run({ ASKER_PAGE_DIR: mutantPage(join(dir, String(i)), what, text, repl, "lib.js") },
                              false, [want]);
      assert.ok(shown[want], `${want} did not catch the mutant: ${what}`);
      console.log(`mutant caught: ${what}: ${want}`);
    }
  } finally {
    rmSync(dir, { recursive: true, force: true });
  }
});
