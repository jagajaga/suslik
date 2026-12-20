// SPDX-License-Identifier: AGPL-3.0-only
// The two rate limits on the asker host show one line (CIRCLES.md §9.1, "the edge's rate limit"): the edge's, per client
// address on every /v1/ path, and desk-gate's own, per session on the passkey option routes. Both answer 429
// {"error":"rate"}; the page shows the same server-written line for either, wherever it lands (an ask, its options, a
// sign-in, the session), never "This link doesn't work any more" or a generic error. Pictured at a phone's and a desktop's
// width; mutants of app.js, each re-pinned in its own copy of the page, are each caught.
import assert from "node:assert/strict";
import { mkdirSync, mkdtempSync, rmSync } from "node:fs";
import { tmpdir } from "node:os";
import { join } from "node:path";
import { after, before, test } from "node:test";
import { SHOTS, WIDTHS, chromium, mutantPage, pageWithAuthenticator, shots, skip, startStand } from "./kit.mjs";

const RATE = "Too many tries. Wait a few minutes, then try again.";

let browser;
before(async () => {
  if (skip) return;
  browser = await chromium.launch();
  mkdirSync(SHOTS, { recursive: true });
});
after(async () => browser?.close());

/** One asker through every place a 429 can land. Returns what went wrong, [] when nothing did. */
async function rateLife(stand, shoot = false) {
  const bad = [];
  const { base, fragment, control } = stand;
  const { ctx, page } = await pageWithAuthenticator(browser, WIDTHS[0]);
  // the line a request ended on: the form's (a question not sent), the message card's, or a dead link's or a lost
  // front desk's heading, which end the page (app.js fail)
  const ENDED = "#form-message:not([hidden]), #message:not([hidden]), #intro-note[data-w=link_dead_note], " +
    "#intro-note[data-w=down_note]";
  const settled = () => page.locator(ENDED).filter({ hasText: /\S/ }).first().waitFor({ timeout: 10000 });
  const line = async () => (await page.locator("#form-message").isVisible()
    ? await page.locator("#form-message").textContent() : await page.locator("#message").isVisible()
      ? await page.locator("#message").textContent() : await page.locator("h1").textContent()).trim();
  const ask = async (text) => {
    await page.locator("#question").fill(text);
    await page.getByRole("button", { name: "Send", exact: true }).click();
    await settled();
  };
  try {
    await page.goto(`${base}/${fragment}`);
    await page.getByRole("button", { name: "Create a passkey" }).click();
    await page.getByText("Waiting for Alex to start the check").waitFor();
    await control("pending");
    await control("confirm");
    await page.reload();
    await page.locator("#question").waitFor();

    await control("gate_rate", { max: 0 });               // desk-gate's own limit, on the ask's options
    try {
      await ask("Are you free on Friday?");
    } finally {
      await control("gate_rate", { max: null });
    }
    const gate = await line();
    if (gate !== RATE) bad.push(`desk-gate's 429: ${gate}`);
    if (shoot) await shots(page, "rate-1-gate");

    await page.reload();
    await page.locator("#question").waitFor();
    await control("edge_rate", { paths: ["/v1/asks"] });  // the edge's, on the ask itself
    try {
      await ask("Are you free on Saturday?");
    } finally {
      await control("edge_rate", { paths: [] });
    }
    const edge = await line();
    if (edge !== gate) bad.push(`the edge's 429 on an ask: ${edge}`);
    if (shoot) await shots(page, "rate-2-edge");

    await ctx.clearCookies();                             // signed out: the edge's limit on the sign-in
    await page.reload();
    await page.getByRole("button", { name: "Sign in with your passkey" }).waitFor();
    await control("edge_rate", { paths: ["/v1/webauthn/login"] });
    try {
      await page.getByRole("button", { name: "Sign in with your passkey" }).click();
      await settled();
    } finally {
      await control("edge_rate", { paths: [] });
    }
    const login = await line();
    if (login !== gate) bad.push(`the edge's 429 on a sign-in: ${login}`);
    if (shoot) await shots(page, "rate-3-sign-in");

    await control("edge_rate", { paths: ["/v1/session"] });   // and on the page's first request
    try {
      await page.reload();
      // the page settles on a line, or (wrongly) on the sign-in as if there were no session
      await page.locator(`${ENDED}, #signin:not([hidden])`).first().waitFor({ timeout: 10000 });
    } finally {
      await control("edge_rate", { paths: [] });
    }
    const session = await line();
    if (session !== gate) bad.push(`the edge's 429 on the session: ${session}`);
  } finally {
    await ctx.close();
  }
  return bad;
}

test("the edge's rate limit and desk-gate's show the same line wherever they land", { skip }, async () => {
  const stand = await startStand();
  try {
    assert.deepEqual(await rateLife(stand, true), []);
  } finally {
    stand.p.kill();
  }
});

// [what, text in app.js (exactly once), replacement]
const MUTANTS = [
  ["a 429 read as any failure", 'status === 429 ? "rate" : otherwise', "otherwise"],
  ["the ask's 429 a generic error", '.includes(error) ? error : why(r.status, "send_error")',
   '.includes(error) ? error : r.status === 0 ? "down" : "send_error"'],
  ["a sign-in's 429 a failed sign-in", '  const r = await api("POST", "/v1/webauthn/login", { nonce: opt.doc.nonce, ...credJSON(c) });\n  if (r.status !== 200) return fail(why(r.status, "signin_failed"));',
   '  const r = await api("POST", "/v1/webauthn/login", { nonce: opt.doc.nonce, ...credJSON(c) });\n  if (r.status !== 200) return fail(r.status === 0 ? "down" : "signin_failed");'],
  ["the session's 429 ignored", "s.status >= 500 || s.status === 429", "s.status >= 500"],
];

test("each mutant of the page's handling of a rate limit is caught", { skip }, async () => {
  const dir = mkdtempSync(join(tmpdir(), "asker-rate-mut-"));
  try {
    for (const [i, [what, text, repl]] of MUTANTS.entries()) {
      const stand = await startStand({ ASKER_PAGE_DIR: mutantPage(join(dir, String(i)), what, text, repl) });
      try {
        const bad = await rateLife(stand);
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
