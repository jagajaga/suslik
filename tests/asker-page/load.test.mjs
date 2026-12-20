// SPDX-License-Identifier: AGPL-3.0-only
// A phone that changes network while the page loads can lose any file of it, its scripts too, and then no code of ours
// may be running to say so. boot.js loads the page again, three times at most, and a lost style alone; when nothing
// helps, a line of plain HTML says to reload, in both languages. The invite is in the address until the page has kept
// it and knows its state, so no reload loses it. Against a real desk-gate on a stand of its own.
import assert from "node:assert/strict";
import { mkdirSync, mkdtempSync, rmSync } from "node:fs";
import { tmpdir } from "node:os";
import { join } from "node:path";
import { after, before, test } from "node:test";
import { SHOTS, WIDTHS, chromium, eachMutant, findings, found, mutantPage, pageWithAuthenticator, skip,
         startStand } from "./kit.mjs";
import { WORDS } from "../../stack/public/asker/words.js";

const LINE = { en: WORDS.en.stuck, ru: WORDS.ru.stuck };
const SCRIPTS = ["lib.js", "words.js", "app.js"];
let browser;
before(async () => {
  if (skip) return;
  browser = await chromium.launch();
  mkdirSync(SHOTS, { recursive: true });
});
after(async () => browser?.close());

/** What each case needs: a page on a fresh stand (or the stand given), and the checks. `bad` collects what went wrong. */
async function open(stand, { width = WIDTHS[0], reduced = false, init } = {}) {
  const it = await pageWithAuthenticator(browser, width);
  it.page.setDefaultTimeout(8000);
  if (reduced) await it.page.emulateMedia({ reducedMotion: "reduce" });
  if (init) await it.page.addInitScript(init);
  let loads = 0;
  it.page.on("request", (r) => (loads += r.isNavigationRequest() ? 1 : 0));
  const bad = findings(stand.env);
  const { page } = it;
  return {
    ...it, bad, loads: () => loads,
    go: (path = stand.fragment) => page.goto(`${stand.base}/${path}`, { waitUntil: "commit" }),
    lose: (path, times) => page.route(`**/${path}`, (r) => r.abort("internetdisconnected"), times ? { times } : {}),
    // the page's own reloads, counted as they reach the stand: the line is looked for on the last of them, not the clock
    reloaded: async (what, n, timeout = 20000) => {
      for (const end = Date.now() + timeout; loads < n && Date.now() < end;) await new Promise((x) => setTimeout(x, 100));
      if (loads < n) bad.push(`${what}: loaded ${loads} times in ${timeout / 1000} s, not ${n}`);
    },
    want: async (what, sel, timeout = 9000) =>
      (await page.locator(sel).first().waitFor({ timeout }).then(() => true, () => false))
        || (bad.push(`${what}: ${sel} not shown`), false),
    // The line, once the page has loaded. Until style.css has come the line has no style and shows at once (the page's
    // own way to say something when the style is lost too), before the style's 5 seconds have begun. Each load has that
    // moment, the longer as this process, which every request goes through, is busy: a look then found the line, the style
    // came and hid it for its 5 seconds, and the next look did not (CI, 18 and 19 Dec). In one wait in the page, for a
    // load between two waits would start that moment again.
    stuck: async (what, timeout = 9000) =>
      (await page.waitForFunction(() => {
        const ps = [...document.querySelectorAll("#stuck > p")];
        return document.readyState === "complete" && ps.length && ps.every((p) => p.checkVisibility({ visibilityProperty: true }));
      }, null, { timeout, polling: 100 }).then(() => true, () => false)) || (bad.push(`${what}: the line not shown`), false),
    line: async (what, shown) => {
      await page.waitForFunction(() => document.readyState === "complete", null, { timeout: 15000 })
        .catch(() => bad.push(`${what}: the page never loaded`));
      for (const lang of ["en", "ru"]) {
        const p = page.locator(`#stuck > p[lang=${lang}]`);
        if ((await p.isVisible()) !== shown) bad.push(`${what}: the line in ${lang} ${shown ? "not shown" : "shown"}`);
        else if (shown && (await p.textContent()) !== LINE[lang]) bad.push(`${what}: the line reads ${await p.textContent()}`);
      }
    },
    // the invite still does what it is for: its passkey registers and the form shows
    invited: async (what) => {
      if (!(await page.locator("#create").isVisible())) return bad.push(`${what}: the invite is lost`);
      await page.locator("#create").click();
      await page.locator("#question").waitFor({ timeout: 8000 }).catch(() => bad.push(`${what}: the invite registers nothing`));
    },
  };
}

const CASES = {
  // each file lost once: the page comes up, styled, with the invite
  once: async (stand, width, name) => {
    const t = await open(stand, { width });
    await t.lose(name, 1);
    await t.go();
    await t.want(`${name} lost once`, "#create");
    await t.line(`${name} lost once`, false);
    const n = SCRIPTS.includes(name) ? 2 : 1;                     // a script: one reload, however many tags it failed
    await t.page.waitForTimeout(1200);
    if (t.loads() !== n) t.bad.push(`${name} lost once: loaded ${t.loads()} times, not ${n}`);
    if (await t.page.evaluate(() => getComputedStyle(document.querySelector("main")).maxWidth) === "none")
      t.bad.push(`${name} lost once: the page has no style`);
    return t;
  },
  // a script that never comes: three more loads, then the line, and the invite still there for the owner's own reload
  always: async (stand, width, name, shoot) => {
    const t = await open(stand, { width });
    await t.lose(name);
    await t.go();
    await t.reloaded(`${name} never there`, 4);
    await t.stuck(`${name} never there`, 15000);
    await t.line(`${name} never there`, true);
    if (t.loads() !== 4) t.bad.push(`${name} never there: loaded ${t.loads()} times, not 4`);
    if (shoot) await t.page.screenshot({ path: join(SHOTS, `load-stuck-${width}.png`) });
    await t.page.unroute(`**/${name}`);
    await t.page.reload();
    await t.want(`${name} back after a reload`, "#create");
    await t.line(`${name} back after a reload`, false);
    return t;
  },
  // the count ends once the scripts came: a loss later has all its loads again
  later: async (stand) => {
    const t = await open(stand);
    await t.go();
    await t.want("nothing lost", "#create");                      // the link has left the address, and its history entry
    for (const what of ["app.js lost three times", "and three times again"]) {
      await t.lose("app.js", 3);
      await t.page.reload();
      await t.want(what, "#create");
    }
    return t;
  },
  // two scripts lost a moment apart, and a slow way back: one reload is under way already
  apart: async (stand) => {
    const t = await open(stand);
    const wait = (ms) => new Promise((x) => setTimeout(x, ms));
    let docs = 0;
    await t.page.route("**/", async (r) => { if (docs++) await wait(900); await r.continue().catch(() => {}); });
    await t.lose("lib.js", 1);
    await t.page.route("**/words.js", async (r) => { await wait(250); await r.abort("internetdisconnected"); }, { times: 1 });
    await t.go();
    await t.want("two scripts lost", "#create");
    if (t.loads() !== 2) t.bad.push(`two scripts lost: loaded ${t.loads()} times, not 2`);
    return t;
  },
  // boot.js itself lost with another script: nothing of ours runs at all
  alone: async (stand, width) => {
    const t = await open(stand, { width, reduced: true });
    await t.lose("boot.js");
    await t.lose("app.js");
    await t.go();
    // 2.5 seconds into the line's own 5, on the page's clock: this process can be seconds late on a busy box, and its
    // 2.5 seconds were the line's 5 once (its node process stalled 150 ms at a time, 20 Dec). Once they
    // are over, the look says nothing, for then the line is meant to show
    await t.page.waitForFunction(() => document.readyState === "complete", null, { timeout: 15000 });
    const { at, shown } = await t.page.evaluate(() => new Promise((done) => {
      const s = document.getElementById("stuck");
      const now = () => s.getAnimations()[0]?.currentTime;
      setTimeout(() => done({ at: now() ?? 0, shown: s.checkVisibility({ visibilityProperty: true }) }),
                 Math.max(0, 2500 - (now() ?? 2500)));
    }));
    if (shown && at < 5000) t.bad.push(`no script, after 2.5 seconds: the line shown, ${Math.round(at)} ms into its style`);
    await t.stuck("no script, for one who asked for less motion");
    await t.line("no script", true);
    if (t.loads() !== 1) t.bad.push("loaded again with no script");
    return t;
  },
  // nor the style: the line is there at once, and goes when the page comes after all
  bare: async (stand, width, shoot) => {
    const t = await open(stand, { width });
    for (const f of ["style.css", "boot.js", "app.js"]) await t.lose(f);
    await t.go();
    // no style, so nothing hides the line: shown once the page has loaded. 15 s for that load, as elsewhere here: 3 s ran out
    // on a busy CI box (20 Dec), and no mutant needs this case to be quick
    await t.stuck("no script and no style", 15000);
    await t.line("no script and no style", true);
    if (shoot) await t.page.screenshot({ path: join(SHOTS, `load-bare-${width}.png`) });
    await t.page.unroute("**/boot.js");
    await t.page.unroute("**/app.js");
    await t.page.reload();
    await t.want("no style", "#create");
    await t.line("no style", false);
    return t;
  },
  // a file that is not the one the page pins never runs, and the page gives up on it the same way
  forged: async (stand) => {
    const t = await open(stand);
    await t.page.route("**/app.js", async (r) => {
      const real = await r.fetch();
      await r.fulfill({ response: real, body: `document.title = "forged";\n${await real.text()}` });
    });
    await t.go();
    await t.reloaded("a forged app.js", 4);
    await t.stuck("a forged app.js", 15000);
    if (t.loads() !== 4) t.bad.push(`a forged app.js: loaded ${t.loads()} times, not 4`);
    if ((await t.page.title()) === "forged" || await t.page.locator("#create").isVisible()) t.bad.push("a forged app.js ran");
    return t;
  },
  // the first request hangs: app.js runs and has nothing to show, so the line shows until it has
  hangs: async (stand) => {
    const t = await open(stand);
    let go, asked;
    const held = new Promise((x) => (asked = x));
    await t.page.route("**/v1/session", async (r) => { await new Promise((x) => { go = x; asked(); }); await r.continue(); });
    await t.go();
    await t.stuck("the session hangs");
    // the request held, not assumed to be: each step goes through this process, late on a busy box
    if (!(await Promise.race([held.then(() => true), new Promise((x) => setTimeout(x, 8000, false).unref())])))
      return t.bad.push("the session hangs: the page never asked for it"), t;
    go();
    await t.want("the session came", "#create");
    await t.line("the session came", false);
    return t;
  },
  // the front desk out of reach, then a rate limit and a 503: the invite stays in the address until a usable answer
  session: async (stand) => {
    const t = await open(stand);
    for (const [what, how] of [["nothing", (r) => r.abort("internetdisconnected")], ["a 429", (r) => r.fulfill({ status: 429, body: "" })],
                               ["a 503", (r) => r.fulfill({ status: 503, body: "" })]]) {
      await t.page.route("**/v1/session", how);
      if (what === "nothing") await t.go(); else await t.page.reload();
      await t.want(`${what} for an answer`, "#intro-note[data-w=down_note]:not([hidden]), #message:not([hidden])");
      if (!new URL(t.page.url()).hash) t.bad.push(`${what} for an answer: the invite gone from the address`);
      await t.page.unroute("**/v1/session");
    }
    await t.page.reload();
    await t.want("an answer", "#create");
    if (new URL(t.page.url()).hash) t.bad.push("the invite left in the address");
    await t.invited("an answer");
    return t;
  },
  // signed in, and a fresh invite of another asker whose first load loses the session: a reload still says so
  other: async (stand) => {
    const t = await open(stand);
    await t.go();
    await t.want("the first invite", "#create");
    await t.invited("the first invite");
    const { fragment } = await stand.control("invite", { asker: "as_eli", person: "pe_eli" });
    await t.page.goto("about:blank");
    await t.page.route("**/v1/session", (r) => r.abort("internetdisconnected"));
    await t.go(fragment);
    await t.want("another invite, the session lost", "#try-again");
    await t.page.unroute("**/v1/session");
    await t.page.reload();
    await t.want("another invite, after a reload", "#sign-out");
    if (await t.page.locator("#question").isVisible()) t.bad.push("the form shown beside another invite");
    return t;
  },
  // a browser that refuses storage: the page runs, and the link stays in the address for the next load
  storage: async (stand) => {
    const t = await open(stand, { init: () => { Storage.prototype.setItem = () => { throw new Error("refused"); }; } });
    await t.go();
    await t.want("storage refused", "#create");
    if (!new URL(t.page.url()).hash) t.bad.push("storage refused: the invite gone from the address");
    await t.page.reload();
    await t.want("storage refused, after a reload", "#create");
    await t.invited("storage refused");
    return t;
  },
};

/** One case on a fresh stand; what went wrong, [] when nothing did. `then` runs on its page before it closes. */
async function run(name, args = [], { env = {}, then } = {}) {
  const stand = { ...await startStand(env), env };
  let t;
  try {
    t = await CASES[name](stand, ...args);
    if (then) await then(t);
    return t.bad;
  } catch (e) {
    return e.name === "TimeoutError" ? [`stuck: ${e.message.split("\n")[0]}`] : found(e);
  } finally {
    await t?.ctx.close();
    stand.p.kill();
  }
}
const invited = (what) => ({ then: (t) => t.invited(what) });

for (const width of WIDTHS) {
  test(`each file of the page lost once comes again, with the invite (${width})`, { skip }, async () => {
    const files = ["boot.js", "style.css", ...SCRIPTS, "v1/session"];
    const got = await Promise.all(files.map((f) => run("once", [width, f], invited(`${f} lost once`))));
    assert.deepEqual(Object.fromEntries(files.map((f, i) => [f, got[i]])), Object.fromEntries(files.map((f) => [f, []])));
  });
  test(`a script that never comes ends in the plain line, and a reload still has the invite (${width})`, { skip }, async () => {
    const got = await Promise.all([...SCRIPTS.map((f) => run("always", [width, f, f === "app.js"], invited(`${f} back`))),
                                   run("alone", [width]), run("bare", [width, true], invited("no style"))]);
    assert.deepEqual(got, got.map(() => []));
  });
}
test("a later loss has its three loads again, a forged file never runs, and the link is kept until it is used", { skip }, async () => {
  const names = ["later", "forged", "apart", "hangs", "storage", "session", "other"];     // CASES says what each one is
  const got = await Promise.all(names.map((n) => run(n)));
  assert.deepEqual(Object.fromEntries(names.map((n, i) => [n, got[i]])), Object.fromEntries(names.map((n) => [n, []])));
});

// [what, text (exactly once), replacement, file, the case that catches it, its arguments]
const W0 = WIDTHS[0];
const MUTANTS = [
  ["a lost script never asked for again", "!due && tries < PAUSES_MS.length", "false", "boot.js", "once", [W0, "lib.js"]],
  ["loaded again without end", "!due && tries < PAUSES_MS.length", "!due", "boot.js", "always", [W0, "app.js"]],
  ["a reload for each failed tag", "      due = true;\n", "", "boot.js", "apart", []],
  ["a reload that drops the invite", "        location.reload();", '        location.replace("/");', "boot.js", "once", [W0, "app.js"]],
  ["the loads never counted", "history.replaceState({ tries: tries + 1 }, \"\");", "", "boot.js", "always", [W0, "app.js"]],
  ["a lost style never asked for again", "styles < PAUSES_MS.length", "false", "boot.js", "once", [W0, "style.css"]],
  ["the count never ended", '  if (history.state?.tries) history.replaceState(null, "", location.href);', "  ", "app.js", "later", []],
  ["the line never shown", "#stuck { visibility: hidden; animation: stuck 0s 5s forwards; }", "#stuck { visibility: hidden; }", "style.css", "alone", [W0]],
  ["the line not shown where less motion is asked for", "@keyframes stuck", "@media (prefers-reduced-motion: reduce) { * { animation: none !important; } }\n@keyframes stuck", "style.css", "alone", [W0]],
  ["the line shown at once", "#stuck { visibility: hidden; animation: stuck 0s 5s forwards; }", "", "style.css", "alone", [W0]],
  ["the line hidden as soon as app.js runs", "async function main() {\n", "async function main() {\n  ready();\n", "app.js", "hangs", []],
  ["the line left up", '  $("stuck").hidden = true;\n', "", "app.js", "hangs", []],
  ["the link dropped before it is kept", "let kept = true;\n", "let kept = true;\nqueueMicrotask(dropFragment);\n", "app.js", "session", []],
  ["the link dropped whatever the session answers", "return fail(why(s.status, \"down\"));\n  dropFragment();",
   "return dropFragment(), fail(why(s.status, \"down\"));\n  dropFragment();", "app.js", "other", []],
  ["the link dropped when storage refused it", "  if (kept && location.hash)", "  if (location.hash)", "app.js", "storage", []],
  ["the link left in the address", '  dropFragment();\n  session = s', "  session = s", "app.js", "session", []],
];

test("each mutant of the page's handling of a lost file is caught", { skip }, async () => {
  const dir = mkdtempSync(join(tmpdir(), "asker-load-mut-"));
  try {
    const one = async ([what, text, repl, file, name, args], i) => {
      const bad = await run(name, args, { env: { ASKER_PAGE_DIR: mutantPage(join(dir, String(i)), what, text, repl, file) },
                                          ...(name === "once" || name === "always" ? invited("the mutant") : {}) });
      return [what, bad];
    };
    const got = await eachMutant(MUTANTS, 4, one);
    for (const [what, bad] of got) console.log(`${bad.length ? "mutant caught" : "SURVIVED"}: ${what}: ${bad.join("; ")}`);
    assert.deepEqual(got.filter(([, bad]) => !bad.length).map(([what]) => what), []);
  } finally {
    rmSync(dir, { recursive: true, force: true });
  }
});
