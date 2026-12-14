// SPDX-License-Identifier: AGPL-3.0-only
// The asker page in Chromium with a virtual authenticator (CDP WebAuthn), against a real desk-gate on a stand
// (tests/asker-page/stand.py): invite, passkey, commit-then-reveal code, an ask, the holding reply, a verified answer,
// and the refusals (an answer a gate stand-in reworded, a link with another fingerprint, a browser that never saw the
// invite, HTML under /v1/). Screenshots at two widths go to ASKER_SHOTS (default tests/asker-page/shots).
//
// Uses the setup harness's Playwright (tests/setup-e2e: npm ci there first). In CI it runs in the pinned Playwright
// image (.github/workflows/test.yml, job harness). Locally: node --test tests/asker-page/page.test.mjs
import assert from "node:assert/strict";
import { spawn } from "node:child_process";
import { mkdirSync } from "node:fs";
import { createRequire } from "node:module";
import { dirname, join } from "node:path";
import { after, before, test } from "node:test";
import { fileURLToPath } from "node:url";

const HERE = dirname(fileURLToPath(import.meta.url));
const ROOT = join(HERE, "..", "..");
let chromium;
try {
  ({ chromium } = createRequire(join(ROOT, "tests", "setup-e2e", "package.json"))("@playwright/test"));
} catch {
  chromium = null;
}
const REQUIRE = process.env.E2E_REQUIRE_BROWSER === "1";
const SHOTS = process.env.ASKER_SHOTS || join(HERE, "shots");
const PY = process.env.ASKER_PYTHON || "python3";
const WIDTHS = [390, 1280];

let browser, stand, base, fragment;

async function startStand() {
  const p = spawn(PY, [join(HERE, "stand.py"), "--port", "0"], { stdio: ["ignore", "pipe", "pipe"] });
  let err = "";
  p.stderr.on("data", (d) => (err += d));
  const line = await new Promise((resolve, reject) => {
    let buf = "";
    p.stdout.on("data", (d) => {
      buf += d;
      if (buf.includes("\n")) resolve(buf.split("\n")[0]);
    });
    p.on("exit", (c) => reject(new Error(`stand exited ${c}: ${err.slice(-2000)}`)));
  });
  return { p, ...JSON.parse(line) };
}

async function control(what, body = {}) {
  const r = await fetch(`${base}/__stand/${what}`, { method: "POST", body: JSON.stringify(body) });
  assert.equal(r.status, 200, what);
  return r.json();
}

async function pageWithAuthenticator(width) {
  const ctx = await browser.newContext({ viewport: { width, height: 900 }, deviceScaleFactor: 2,
                                          locale: "en-GB", timezoneId: "Europe/Lisbon" });
  const page = await ctx.newPage();
  const cdp = await ctx.newCDPSession(page);
  await cdp.send("WebAuthn.enable");
  const { authenticatorId } = await cdp.send("WebAuthn.addVirtualAuthenticator", { options: {
    protocol: "ctap2", transport: "internal", hasResidentKey: true, hasUserVerification: true,
    isUserVerified: true, automaticPresenceSimulation: true } });
  return { ctx, page, cdp, authenticatorId };
}

const skip = !chromium && !REQUIRE ? "Playwright is not installed (npm ci in tests/setup-e2e)" : false;

before(async () => {
  if (skip) return;
  stand = await startStand();
  base = `http://localhost:${stand.port}`;
  fragment = stand.fragment;
  browser = await chromium.launch();
  mkdirSync(SHOTS, { recursive: true });
});

after(async () => {
  await browser?.close();
  stand?.p.kill();
});

async function shot(page, name) {
  await page.screenshot({ path: join(SHOTS, `${name}-${page.viewportSize().width}.png`), fullPage: true });
}

test("invite, passkey, code, ask, holding reply, a verified answer", { skip }, async () => {
  const { ctx, page } = await pageWithAuthenticator(WIDTHS[0]);
  const errors = [];
  page.on("pageerror", (e) => errors.push(String(e)));
  page.on("console", (m) => m.type() === "error" && errors.push(m.text()));
  await page.goto(`${base}/${fragment}`);
  await page.getByRole("button", { name: "Create a passkey" }).waitFor();
  assert.equal(new URL(page.url()).hash, "", "the fragment leaves the address bar");
  await shot(page, "1-invite");
  await page.getByRole("button", { name: "Create a passkey" }).click();
  await page.getByText("Waiting for Alex to confirm this device.").waitFor();
  const cookies = await ctx.cookies();
  const c = cookies.find((x) => x.name === "__Host-desk");
  assert.ok(c && c.httpOnly && c.secure && c.sameSite === "Strict" && c.path === "/");

  // commit before reveal: the owner records the device, then the nonce; the page shows the code it computes
  const { code } = await control("pending");
  await page.reload();
  await page.getByText("Send this code to Alex:").waitFor();
  assert.equal((await page.locator("#code").textContent()).replace(" ", ""), code);
  await shot(page, "2-code");
  await control("confirm");
  await page.reload();
  await page.locator("#question").waitFor();
  assert.ok(await page.locator("#device").isHidden());

  await page.locator("#question").fill("Are you free on Friday evening?");
  const t0 = Date.now();
  await page.getByRole("button", { name: "Send" }).click();
  await page.locator("#holding").getByText("I'll check with Alex.").waitFor();
  assert.ok(Date.now() - t0 >= 2000, "the holding reply comes after two seconds");
  await shot(page, "3-sent");

  await control("advance", { seconds: 300 });
  await page.reload();
  await page.getByText("Waiting for Alex.").waitFor();
  await control("answer", { text: "Mostly free on Friday evening." });
  await page.reload();
  await page.getByText("Mostly free on Friday evening.").waitFor();
  await page.getByText("From Alex").waitFor();
  await shot(page, "4-answered");
  for (const w of WIDTHS.slice(1)) {
    await page.setViewportSize({ width: w, height: 900 });
    await shot(page, "4-answered");
  }

  // a gate stand-in rewords the owner's next answer: the page refuses to show it as his
  await page.setViewportSize({ width: WIDTHS[0], height: 900 });
  await page.locator("#question").fill("And on Saturday?");
  await page.getByRole("button", { name: "Send" }).click();
  await page.locator("#holding").getByText("I'll check with Alex.").waitFor();
  await control("answer", { text: "Busy on Saturday.", forge: "body" });
  await page.reload();
  await page.getByText("An answer arrived that this page could not check, so it is not shown.").waitFor();
  assert.equal(await page.getByText("Free all week, come over.").count(), 0);
  await shot(page, "5-unchecked");
  // the session's 404 before sign-in is the gate's answer to a stranger, not a page error
  assert.deepEqual(errors.filter((e) => !e.includes("404")), []);
  await ctx.close();
});

test("a used invite in another browser gets the dead-link words", { skip }, async () => {
  const { ctx, page } = await pageWithAuthenticator(WIDTHS[1]);
  // a second invite on the stand is not needed: the same passkey's browser state is per context, so sign in again
  await page.goto(`${base}/${fragment}`);
  await page.getByRole("button", { name: "Sign in with your passkey" }).or(
    page.getByRole("button", { name: "Create a passkey" })).first().waitFor();
  // this context has no passkey: the invite is used, so creating one fails with the same words as a dead link
  await page.getByRole("button", { name: "Create a passkey" }).click();
  await page.getByText("This link no longer works; ask for a new one.").waitFor();
  await shot(page, "6-link-dead");
  await ctx.close();
});

test("a link with another fingerprint never replaces the pin silently", { skip }, async () => {
  const { ctx, page } = await pageWithAuthenticator(WIDTHS[0]);
  await page.goto(`${base}/${fragment}`);
  await page.getByRole("button", { name: "Create a passkey" }).waitFor();
  const other = fragment.replace(/f=[0-9a-f]{64}/, `f=${"ab".repeat(32)}`);
  await page.goto(`${base}/${other}`);
  await page.reload();
  await page.getByText("This Suslik was reset; confirm with").waitFor();
  await shot(page, "7-reset");
  await ctx.close();
});

test("a browser that never saw the invite labels nothing as the owner's", { skip }, async () => {
  const { ctx, page } = await pageWithAuthenticator(WIDTHS[1]);
  await page.goto(`${base}/`);
  await page.getByText("Open your invite link on this device to see answers.").waitFor();
  await shot(page, "8-new-device");
  await ctx.close();
});

test("HTML under /v1/ runs nothing on the page's origin", { skip }, async () => {
  const { ctx, page } = await pageWithAuthenticator(WIDTHS[0]);
  await control("evil_v1", { on: true });
  try {
    const r = await page.goto(`${base}/v1/approvers`);
    assert.equal(r.headers()["content-security-policy"], "sandbox; default-src 'none'");
    assert.equal(r.headers()["x-content-type-options"], "nosniff");
    assert.notEqual(await page.title(), "pwned");
  } finally {
    await control("evil_v1", { on: false });
  }
  await ctx.close();
});
