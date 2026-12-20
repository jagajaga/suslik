// SPDX-License-Identifier: AGPL-3.0-only
// What the asker page's browser tests share: the stand (tests/asker-page/stand.py) in a process of its own, a
// Chromium context with a CDP virtual authenticator, the stand's control route and screenshots at both widths.
// Uses the setup harness's Playwright (tests/setup-e2e: npm ci there first).
import assert from "node:assert/strict";
import { spawn } from "node:child_process";
import { createHash } from "node:crypto";
import { cpSync, readFileSync, writeFileSync } from "node:fs";
import { createRequire } from "node:module";
import { dirname, join } from "node:path";
import { afterEach } from "node:test";
import { fileURLToPath } from "node:url";

const HERE = dirname(fileURLToPath(import.meta.url));
const ROOT = join(HERE, "..", "..");
export let chromium = null;
try {
  ({ chromium } = createRequire(join(ROOT, "tests", "setup-e2e", "package.json"))("@playwright/test"));
} catch {
  chromium = null;
}
export const PAGE = join(ROOT, "stack", "public", "asker");
export const SHOTS = process.env.ASKER_SHOTS || join(HERE, "shots");
export const WIDTHS = [390, 1280];          // a phone and a desktop
export const skip = !chromium && process.env.E2E_REQUIRE_BROWSER !== "1"
  ? "Playwright is not installed (npm ci in tests/setup-e2e)" : false;

export async function startStand(env = {}) {
  const p = spawn(process.env.ASKER_PYTHON || "python3", [join(HERE, "stand.py"), "--port", "0"],
                  { stdio: ["ignore", "pipe", "pipe"], env: { ...process.env, ...env } });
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
  const { port, fragment } = JSON.parse(line);
  const base = `http://localhost:${port}`;
  const control = async (what, body = {}) => {
    const r = await fetch(`${base}/__stand/${what}`, { method: "POST", body: JSON.stringify(body) });
    assert.equal(r.status, 200, what);
    return r.json();
  };
  // everything the stand (desk-gate's own log among it) wrote to stderr so far
  return { p, port, fragment, base, control, log: () => err };
}

// Requests a page lost (net::ERR_NETWORK_CHANGED where the machine's network interfaces come and go, say) and what it
// threw, printed when its test fails: a screen that never came says nothing by itself.
const lost = [];
const watch = (page) => {
  const note = (what) => lost.push(`${new Date().toISOString()} ${what}`);
  page.on("requestfailed", (r) => note(`${r.method()} ${r.url()}: ${r.failure()?.errorText}`));
  page.on("pageerror", (e) => note(`page error: ${e.message}`));
};
afterEach((t) => {
  const all = lost.splice(0);
  if (!t.passed && all.length) console.log(`lost while "${t.name}" ran:\n  ${all.join("\n  ")}`);
});

export async function pageWithAuthenticator(browser, width, locale = "en-GB") {
  const ctx = await browser.newContext({ viewport: { width, height: 900 }, deviceScaleFactor: 2,
                                          locale, timezoneId: "Europe/Lisbon" });
  const page = await ctx.newPage();
  watch(page);
  const cdp = await ctx.newCDPSession(page);
  await cdp.send("WebAuthn.enable");
  const { authenticatorId } = await cdp.send("WebAuthn.addVirtualAuthenticator", { options: {
    protocol: "ctap2", transport: "internal", hasResidentKey: true, hasUserVerification: true,
    isUserVerified: true, automaticPresenceSimulation: true } });
  return { ctx, page, cdp, authenticatorId };
}

export async function shot(page, name) {
  await evenCards(page, name);
  await page.screenshot({ path: join(SHOTS, `${name}-${page.viewportSize().width}.png`), fullPage: true });
}

// Every card shown has as much room above what it shows as below it: no hidden or empty element's margin left
// standing at its top or bottom. Checked at each width on every screen a test shoots.
export async function evenCards(page, name) {
  const uneven = await page.evaluate(() => [...document.querySelectorAll(".card")].flatMap((card) => {
    if (!card.getClientRects().length) return [];
    const box = card.getBoundingClientRect();
    const cs = getComputedStyle(card);
    // what is painted: a closed <details>'s content has a box but is not shown (checkVisibility)
    const shown = [...card.querySelectorAll("*")].filter((e) => e.checkVisibility())
      .map((e) => e.getBoundingClientRect()).filter((r) => r.width > 0 && r.height > 0);
    if (!shown.length) return [];
    const above = Math.min(...shown.map((r) => r.top)) - box.top - parseFloat(cs.borderTopWidth);
    const below = box.bottom - parseFloat(cs.borderBottomWidth) - Math.max(...shown.map((r) => r.bottom));
    return Math.abs(above - below) > 0.5 ? [`#${card.id || card.className}: ${above.toFixed(1)} above, ` +
                                            `${below.toFixed(1)} below`] : [];
  }));
  assert.deepEqual(uneven, [], `${name} at ${page.viewportSize().width}: a card's padding is uneven`);
}

// The same screen at every width, back to the first afterwards.
export async function shots(page, name) {
  const first = page.viewportSize();
  for (const width of WIDTHS) {
    await page.setViewportSize({ width, height: 900 });
    await shot(page, name);
  }
  await page.setViewportSize(first);
}

// What a run found wrong, in a list. On a mutant's page (`env` names one) the first finding ends the run, for one is
// enough to catch it, and the steps after it would each wait for something that never comes: end such a run with
// `catch (e) { return found(e); }`. Assert a mutant caught with `bad.length > 0`: an empty list must stay deep-equal to
// [] too, so the thrower is a property no comparison sees (an own enumerable `push` made `notDeepEqual(bad, [])` pass
// for every mutant, caught or not).
class Found extends Error {}
export function findings(env) {
  const bad = [];
  if (env.ASKER_PAGE_DIR)
    Object.defineProperty(bad, "push", { value: (what) => { throw new Found(what); }, enumerable: false });
  return bad;
}
export function found(e) {
  if (e instanceof Found) return [e.message];
  throw e;
}

// Every mutant through `run`, `at` of them at a time, each on a stand of its own; what each run found, in order.
export async function eachMutant(mutants, at, run) {
  const got = [];
  let next = 0;
  await Promise.all(Array.from({ length: at }, async () => {
    for (let i = next++; i < mutants.length; i = next++) got[i] = await run(mutants[i], i);
  }));
  return got;
}

// A copy of the page in `dir` with one change to `file` (app.js unless given; its text exactly once), re-pinned in
// index.html so the browser runs it: serve it with startStand({ ASKER_PAGE_DIR: dir }). For the browser tests' mutants.
const sri = (data) => `sha256-${createHash("sha256").update(data).digest("base64")}`;
export function mutantPage(dir, what, text, repl, file = "app.js") {
  const src = readFileSync(join(PAGE, file), "utf8");
  const html = readFileSync(join(PAGE, "index.html"), "utf8");
  assert.equal(html.split(sri(src)).length, 2, `index.html pins ${file}`);
  assert.equal(src.split(text).length, 2, `the mutant's text is in ${file} once: ${what}`);
  cpSync(PAGE, dir, { recursive: true });
  const mutated = src.replace(text, repl);
  writeFileSync(join(dir, file), mutated);
  writeFileSync(join(dir, "index.html"), html.replace(sri(src), sri(mutated)));
  return dir;
}
