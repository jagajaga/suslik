// SPDX-License-Identifier: AGPL-3.0-only
// Drives the setup page headless through its contract 8 test ids. Against a local build (`dir`)
// the page is served at its real origin, so it runs under its real CSP and CORS rules; against
// the live page (`liveUrl`) nothing is routed. Typed secrets are registered with `Secrets` first.
import {readFile} from 'node:fs/promises';
import path from 'node:path';

// The official setup page: the owner's server serves the release's own suslik-setup.html there, one
// file with everything inline.
export const PAGE_URL = 'https://jagajaga.me/suslik/setup';
export const PAGE_ORIGIN = new URL(PAGE_URL).origin;
const PAGE_PATH = new URL(PAGE_URL).pathname;

// The page's own requests, exempt from the destinations check: https, the page's host, and only its
// own path (/suslik/setup, and below it: the harness's fake page keeps its script there) or the
// browser's own /favicon.ico. Anything else on the page's host (the landing page, the rest of that
// site) is a destination like any other.
export function isOwnRequest(url) {
  let u;
  try {
    u = new URL(url);
  } catch {
    return false;
  }
  return u.origin === PAGE_ORIGIN && (u.pathname === PAGE_PATH || u.pathname.startsWith(PAGE_PATH + '/') || u.pathname === '/favicon.ico');
}

const TYPES = {'.html': 'text/html; charset=utf-8', '.js': 'text/javascript', '.css': 'text/css', '.svg': 'image/svg+xml', '.json': 'application/json'};

// `reroute` keys are hosts (`api.hetzner.cloud`) or `*.suffix`; values are fake base URLs.
// The fakes answer CORS themselves (preflight included), so a dry run proves the headers they send.
function hostMatcher(reroute) {
  const entries = Object.entries(reroute);
  return (host) => entries.find(([k]) => (k.startsWith('*.') ? host.endsWith(k.slice(1)) : host === k))?.[1];
}

// A route that settles after the context closed throws; that is not a result.
const settle = (fn) => fn().catch(() => {});

const STUB_TYPES = {document: 'text/html', stylesheet: 'text/css', script: 'text/javascript'};

// Everything is recorded and routed on the BrowserContext, attached before the first navigation:
// popups, iframes and every redirect hop are requests of the context; websockets are caught by the
// context's routeWebSocket in a dry run (never connected) and, in any run, by each page's own
// 'websocket' event. Plain http/ws is recorded with its scheme, so it never matches an allowed host.
//
// Channels this recording cannot see into fail closed instead, as a `forbidden:<channel>` entry no
// allowed set contains: a dedicated or service worker (its sockets are not the page's), and,
// through stubs installed before any page script, SharedWorker, RTCPeerConnection (STUN/TURN are
// not governed by connect-src) and WebTransport. The stubs reach every same-origin child document
// too (about:blank and srcdoc frames, nested ones, popups opened without a URL), so a script cannot
// fetch an unstubbed RTCPeerConnection from a fresh frame; and any child frame at all is forbidden,
// since the page has none (setup/check-network.mjs refuses frame tags). The real page needs none of
// these channels (contract 6). The real page then locks the same names down itself.
export const FORBIDDEN = ['RTCPeerConnection', 'webkitRTCPeerConnection', 'WebTransport', 'SharedWorker'];

// `watch`: values whose every carrier is recorded: `carriers.get(value)` is the set of hosts of the
// requests whose URL, headers or body held it, in any of carriedForms (never the value itself).
export async function openPage(browser, {dir, liveUrl, reroute, init, relaxCsp = false, watch = []} = {}) {
  const context = await browser.newContext();
  const destinations = new Set();
  const carriers = new Map(watch.map((v) => [v, new Set()]));
  const forms = watch.map((v) => [v, carriedForms(v)]);
  context.on('request', (req) => {
    if (!forms.length) return;
    let host;
    try {
      host = new URL(req.url()).hostname;
    } catch {
      return;
    }
    const text = [req.url(), ...Object.values(req.headers()), req.postData() ?? ''].join('\n');
    for (const [v, fs] of forms) if (fs.some((f) => text.includes(f))) carriers.get(v).add(host);
  });
  let resolveStatus;
  let resolveCreated;
  const statusResult = new Promise((r) => { resolveStatus = r; });
  const created = new Promise((r) => { resolveCreated = r; });

  const record = (url) => {
    let u;
    try {
      u = new URL(url);
    } catch {
      return;
    }
    if (!/^(https?|wss?):$/.test(u.protocol) || isOwnRequest(url)) return;
    destinations.add(/^(https|wss):$/.test(u.protocol) ? u.hostname : `${u.protocol}//${u.hostname}`);
  };
  const forbid = (channel) => destinations.add(`forbidden:${channel}`);
  context.on('request', (req) => record(req.url()));
  context.on('page', (p) => {
    p.on('websocket', (ws) => record(ws.url()));
    p.on('worker', () => forbid('worker'));
    p.on('frameattached', () => forbid('frame'));
  });
  context.on('serviceworker', (w) => {
    record(w.url());
    forbid('serviceworker');
  });
  await context.exposeBinding('__e2eForbidden', (_source, channel) => forbid(String(channel)));
  await context.addInitScript((names) => {
    const report = (name) => {
      try {
        window.__e2eForbidden(name);
      } catch { /* the binding is gone with the page */ }
    };
    for (const name of names) {
      if (!(name in window)) continue;
      const stub = function () {
        report(name);
        throw new DOMException(`${name} is not allowed on the setup page`, 'SecurityError');
      };
      // Configurable: the real page's own lock-down (setup/src/gate-host.js) replaces each of these
      // with its blocker for good, and refuses to run when it cannot; a fixed stub here made it refuse.
      try {
        Object.defineProperty(window, name, {value: stub, writable: true, configurable: true});
      } catch {
        report(name); // cannot be replaced: fail closed all the same
      }
    }
  }, FORBIDDEN);
  // The provider calls the page made, as method, path and status (or the browser's error): no header,
  // no body, no query. A failing scenario prints them (run 45533359144: a create with "no answer").
  const providerCalls = [];
  const providerCall = (req, outcome) => {
    try {
      const u = new URL(req.url());
      if (!['api.hetzner.cloud', 'api.digitalocean.com'].includes(u.hostname)) return;
      providerCalls.push(`${new Date().toISOString().slice(11, 19)} ${req.method()} ${u.pathname} ${outcome}`);
      if (providerCalls.length > 40) providerCalls.shift();
    } catch { /* not a URL */ }
  };
  context.on('requestfailed', (req) => providerCall(req, `failed: ${req.failure()?.errorText ?? '?'}`));
  context.on('response', async (res) => {
    providerCall(res.request(), String(res.status()));
    try {
      const u = new URL(res.url());
      if (u.pathname.endsWith('/setup/status') && res.ok()) {
        const j = await res.json();
        if (j?.done === true) resolveStatus(j);
      } else if (u.origin === 'https://api.hetzner.cloud' && u.pathname === '/v1/servers' && res.request().method() === 'POST' && res.ok()) {
        const {server} = await res.json();
        resolveCreated({id: server.id, ipv4: server.public_net.ipv4.ip});
      }
    } catch { /* page closed or body gone: not a result */ }
  });

  if (init) await context.addInitScript((o) => { window.__FAKE_OPTS = o; }, init);
  await context.addInitScript(holdBackground);

  if (reroute) {
    const target = hostMatcher(reroute);
    await context.route((u) => !isOwnRequest(u.href) && /^https?:$/.test(u.protocol), (route) => settle(async () => {
      const req = route.request();
      const u = new URL(req.url());
      const base = target(u.hostname);
      if (!base) return route.fulfill({status: 200, body: '', contentType: STUB_TYPES[req.resourceType()] ?? 'text/plain'}); // recorded, never sent
      // redirects are not followed here: the browser follows them, so every hop is its own request
      return route.fulfill({response: await route.fetch({url: base + u.pathname + u.search, maxRedirects: 0})});
    }));
    await context.routeWebSocket(() => true, (ws) => {
      record(ws.url());
      ws.close();
    });
  }

  if (dir) {
    await context.route(`${PAGE_ORIGIN}/favicon.ico`, (route) => settle(() => route.fulfill({status: 404}))); // no network for it
    // the page at PAGE_URL is dir/index.html; PAGE_URL/<file> is dir/<file>
    await context.route((u) => u.origin === PAGE_ORIGIN && (u.pathname === PAGE_PATH || u.pathname.startsWith(PAGE_PATH + '/')), (route) => settle(async () => {
      const rel = decodeURIComponent(new URL(route.request().url()).pathname.slice(PAGE_PATH.length + 1)) || 'index.html';
      const file = path.resolve(dir, rel);
      if (!file.startsWith(path.resolve(dir) + path.sep)) return route.fulfill({status: 403});
      try {
        let body = await readFile(file);
        if (relaxCsp && rel === 'index.html') body = Buffer.from(body.toString('utf8').replace(/<meta http-equiv="Content-Security-Policy"[^>]*>/, ''));
        return route.fulfill({status: 200, body, contentType: TYPES[path.extname(file)] ?? 'application/octet-stream'});
      } catch {
        return route.fulfill({status: 404});
      }
    }));
  }

  const page = await context.newPage();
  await page.goto(liveUrl ?? PAGE_URL);
  return {page, destinations, statusResult, created, providerCalls, carriers};
}

// The live background (vendor/coaurora, the page's only requestAnimationFrame user) holds still while the run drives
// the page, as in a background tab, which the page supports (setup/e2e flow.spec). Software GL draws the whole page
// 30 times a second, three pages at once here: on a loaded CI runner the renderer had no frame left for anything else,
// so screenshots timed out after 30 s and a button stayed "not stable" for Playwright's click (2026-12-05, main and
// #21). `window.__e2eFrame()` lets the background draw one frame, for a picture: what it looks like, standing still.
function holdBackground() {
  const raf = window.requestAnimationFrame.bind(window);
  let held = [];
  window.requestAnimationFrame = (cb) => { held.push(cb); return 0; };
  window.__e2eFrame = () => new Promise((resolve) => {
    const queued = held;
    held = [];
    for (const cb of queued) raf(cb);
    raf(() => raf(() => resolve()));
  });
}

/** One frame of the held background (see holdBackground), drawn before a picture of [page]. */
export async function drawBackground(page) {
  await page.evaluate(() => window.__e2eFrame?.());
}

const tid = (page, id) => page.getByTestId(id);

// Register the value, then type it (a select is chosen instead).
async function setField(page, id, value, secrets, secretName) {
  if (secretName) secrets.add(secretName, value);
  const el = tid(page, id);
  if ((await el.evaluate((e) => e.tagName)) === 'SELECT') await el.selectOption(value);
  else await el.fill(value);
}

// The page refuses to run until its gate is loaded and its own network lock-down holds
// (setup/src/main.js): `html[data-gate=ready]`.
async function gateReady(page) {
  await page.locator('html[data-gate="ready"]').waitFor({state: 'attached', timeout: 60_000});
}

// The AI step: the run's AI choice (`a.aiChoice`, bin/run.mjs E2E_AI_PROVIDER; the page's own
// default, the Anthropic key, when unset) and that choice's one key field. The pre-release token
// field exists only on the cloud path of a pre-release build (src/prerelease.js; the Linux command
// reads SUSLIK_FETCH_TOKEN from the shell instead).
export const AI_KEY_FIELDS = {
  'anthropic-key': {testid: 'ai-anthropic-key', field: 'anthropicKey', secret: 'anthropic-key'},
  'openai-key': {testid: 'ai-openai-key', field: 'openaiKey', secret: 'openai-key'},
};

async function chooseAi(page, a, secrets) {
  const choice = a.aiChoice ?? 'anthropic-key';
  const key = AI_KEY_FIELDS[choice];
  if (!key) throw new Error(`unknown AI choice: ${choice}`);
  await tid(page, `ai-choice-${choice}`).click();
  await setField(page, key.testid, a[key.field], secrets, key.secret);
}

// Whether the page is a pre-release build, the one kind with a download-token field: what its
// build-info says (setup/build.mjs), or, on a page without one, whether the field is there. A
// release build (what users download) has neither the field nor the token in its answers.
export async function isPrerelease(page) {
  const said = await page.evaluate(() => {
    try {
      return JSON.parse(document.getElementById('build-info')?.textContent ?? 'null')?.prerelease;
    } catch {
      return undefined;
    }
  });
  if (typeof said === 'boolean') return said;
  return (await tid(page, 'prerelease-fetch-token').count()) > 0;
}

// The page asks in steps (setup/src/steps.js): step 1 the AI and its key, "step-next", step 2 the name,
// the time zone and the optional keys.
async function fillYou(page, a, secrets, {cloud, log = () => {}}) {
  await chooseAi(page, a, secrets);
  await setField(page, 'ai-monthly-limit', a.monthlyLimit, secrets);
  await tid(page, 'step-next').click();
  await setField(page, 'owner-name', a.ownerName, secrets);
  await setField(page, 'owner-tz', a.ownerTz, secrets);
  if (cloud && a.fetchToken) {
    if (await isPrerelease(page)) await setField(page, 'prerelease-fetch-token', a.fetchToken, secrets, 'fetch-token');
    else log('a download token was given, but this page is a release build with no token field: not typed');
  }
  await fillExtraKeys(page, a.extraKeys ?? {}, secrets);
}

// The "More features" keys (setup/src/keys.js): each field is in a closed group; open it, type the
// key. Registered first, under `more-key-<name>`. A page without the step (the fake page of a dry
// run) has no such field: then nothing is typed, and the run's key checks say so.
export async function fillExtraKeys(page, keys, secrets) {
  for (const [name, value] of Object.entries(keys)) {
    secrets.add(`more-key-${name}`, value);
    const id = extraKeyTestId(name);
    const group = page.locator(`[data-testid^="more-group-"]:has([data-testid="${id}"])`);
    if (await group.count() === 0) continue;
    if (!(await group.evaluate((d) => d.open))) await group.locator('summary').click();
    await setField(page, id, value, secrets);
  }
}

// The "Connect your services" step (setup/src/services-step.js), under the install on a newer page: every service has
// its own Connect and Skip, and the server's late keys round waits until each is decided. A service whose key the run
// gives is connected and its key typed (Gmail, Calendar and Contacts share the Google client); every other one is
// skipped, the ones finished in the app too. A page without the step (an older release, the fake page) is left alone.
const pendingServices = new WeakMap();
const GOOGLE_ROWS = ['service-gmail', 'service-calendar', 'service-contacts'];
export async function decideServices(page, keys, secrets) {
  if (await tid(page, 'services').count() === 0) return;
  const guided = await tid(page, 'services-continue').count() !== 0;
  if (guided && !await tid(page, 'services').isVisible()) {
    pendingServices.set(page, {keys, secrets});
    return;
  }
  for (const [name, value] of Object.entries(keys)) secrets.add(`more-key-${name}`, value);
  const rows = await page.locator('[data-testid^="service-"][data-testid$="-skip"]').evaluateAll((els) =>
    els.map((e) => e.getAttribute('data-testid').slice(0, -'-skip'.length)));
  const typed = new Set();
  for (const row of rows) {
    const own = [];
    for (const name of Object.keys(keys)) {
      if (await tid(page, row).locator(`[data-testid="${extraKeyTestId(name)}"]`).count()) own.push(name);
    }
    const google = GOOGLE_ROWS.includes(row) && keys.GOOGLE_OAUTH_CLIENT_ID && keys.GOOGLE_OAUTH_CLIENT_SECRET;
    if (own.length === 0 && !google) {
      if (!guided) await tid(page, `${row}-skip`).click();
      continue;
    }
    if (guided) {
      const group = page.locator('details[data-testid^="service-group-"]').filter({has: tid(page, row)});
      if (!await group.evaluate((d) => d.open)) await group.locator('summary').first().click();
    }
    await tid(page, `${row}-connect`).click();
    const names = google ? [...own, 'GOOGLE_OAUTH_CLIENT_ID', 'GOOGLE_OAUTH_CLIENT_SECRET'] : own;
    for (const name of names) {
      if (typed.has(name)) continue;
      typed.add(name);
      await setField(page, extraKeyTestId(name), keys[name], secrets);
    }
  }
  if (guided) await tid(page, 'services-continue').click();
}

// Check token: the page checks a typed token by itself once typing stops, and the button goes with the check; a
// button already gone is no failure (the region showing is what counts). The click is the button's own, in the page,
// with no time limit (setup/e2e/flow.spec.mjs checkToken): a pointer click given 3 s, its error dropped, left a short
// token unchecked whenever a busy box took longer.
async function checkToken(page) {
  await page.evaluate(() => document.querySelector('[data-testid="cloud-check"]')?.click());
}

// keys.js keyTestId
export const extraKeyTestId = (name) => 'more-key-' + name.toLowerCase().replaceAll('_', '-');

// The forms a value takes in a request: as it is, and base64 at each of the three alignments (the
// cloud-init carries files base64-encoded), less the characters the neighbours change.
export function carriedForms(value) {
  const forms = [value];
  for (let k = 0; k < 3; k++) {
    const b = Buffer.from('\0'.repeat(k) + value).toString('base64').replace(/=+$/, '');
    const head = Math.ceil((k * 4) / 3), tail = b.length - 1;
    if (tail - head >= 8) forms.push(b.slice(head + 1, tail));
  }
  return forms;
}

// The address the progress card shows, read the moment it appears: the card goes once setup is
// done, which against the fakes can be at once.
async function shownAddress(page) {
  const el = tid(page, 'server-address');
  await el.waitFor({state: 'visible', timeout: 120_000});
  return ((await el.textContent()) ?? '').trim();
}

// Where backups go: `a.backups` names the page's choice (storagebox, spaces, s3, none). A run says none unless it asks
// for one: the Hetzner default makes a Storage Box, which Hetzner bills by the month. A page without the choice (an
// older release, the fake page) is left as it is.
async function chooseBackups(page, a) {
  const choice = tid(page, `backup-choice-${a.backups ?? 'none'}`);
  if (await choice.count()) await choice.click();
}

// `shot(label)` (lib/shots.mjs) is called at each form, once it is filled in.
const noShot = async () => {};

// Hetzner: the answers first (steps 1 and 2), then the token is checked, and only then the region
// and size appear.
export async function driveCloud(page, a, secrets, {shot = noShot, log} = {}) {
  await gateReady(page);
  await tid(page, 'path-cloud').click();
  await fillYou(page, a, secrets, {cloud: true, log});
  await tid(page, 'step-next').click();
  await tid(page, 'provider-hetzner').click();
  await setField(page, 'cloud-token', a.hcloudToken, secrets, 'hcloud-token');
  await shot('cloud-token');
  await checkToken(page);
  await tid(page, 'cloud-region').waitFor({state: 'visible', timeout: 60_000});
  // the run's location (its servers rotate between locations, see bin/run.mjs ROTATION)
  if (a.region) await setField(page, 'cloud-region', a.region, secrets);
  await chooseBackups(page, a);
  await shot('cloud-ready');
  await tid(page, 'cloud-create').click();
  const shown = await shownAddress(page);
  await shot('server-created');
  await decideServices(page, a.extraKeys ?? {}, secrets);
  return {shownAddress: shown};
}

// `runCommand(command)` runs the shown command on the VM and returns the address setup.sh printed.
// The command appears once the AI step is filled in and "Continue" is pressed.
export async function driveLinux(page, a, secrets, {runCommand, shot = noShot} = {}) {
  await gateReady(page);
  await tid(page, 'path-linux').click();
  await fillYou(page, a, secrets, {cloud: false});
  await chooseBackups(page, a);
  await shot('ai-and-you');
  await tid(page, 'linux-continue').click();
  // a newer page asks where backups go on a step of its own
  await page.locator('[data-testid="linux-command"], [data-testid="linux-backups-continue"]').first().waitFor({state: 'visible'});
  if (await tid(page, 'linux-backups-continue').count()) {
    await chooseBackups(page, a);
    await tid(page, 'linux-backups-continue').click();
  }
  await tid(page, 'linux-command').waitFor({state: 'visible'});
  const command = ((await tid(page, 'linux-command').innerText()) ?? '').trim();
  const checksum = ((await tid(page, 'linux-checksum').textContent()) ?? '').trim();
  const setupCode = command.split(/\s+/).at(-1);
  secrets.add('setup-code', setupCode);
  await shot('linux-command');
  let shown = null;
  if (runCommand) {
    const address = await runCommand(command);
    // a newer page finds the machine itself (the relay); the paste field is folded away, and pasting still works
    const paste = tid(page, 'linux-paste');
    if (await paste.count() && !(await paste.evaluate((d) => d.open))) await paste.locator('summary').click();
    await tid(page, 'linux-server').fill(address);
    shown = await shownAddress(page);
    await shot('linux-server');
    await decideServices(page, a.extraKeys ?? {}, secrets);
  }
  return {command, checksum, setupCode, shownAddress: shown};
}

// The failure panel's "Delete server" asks first; the confirmation is a button "Delete <name>".
export async function deleteFromFailure(page) {
  await tid(page, 'failure-delete-server').click();
  await page.getByRole('button', {name: /^Delete suslik-[a-z0-9]{4}$/}).click();
}

// After the delete: "Start again" leads back to the first step, the AI choice (setup/src/main.js
// onStartAgain), and the failure panel is gone.
export async function startAgain(page, {timeoutMs = 30_000} = {}) {
  await tid(page, 'progress-start-again').click({timeout: timeoutMs});
  await tid(page, 'ai-choice-anthropic-key').waitFor({state: 'visible', timeout: timeoutMs});
  await tid(page, 'failure').waitFor({state: 'hidden', timeout: timeoutMs});
}

// A failure that asks for new answers (status `failed.retry` "answers", a key the provider refused) on
// the Linux path: "Change answers" brings the AI step back, the new key is typed (the AI choice of `a`
// and its key), "Send the answers" sends them from a fresh gate, and the page posts the retry. Done
// once the failure panel is gone.
export async function changeAnswers(page, a, secrets, {shot = noShot} = {}) {
  await tid(page, 'failure-change').click();
  await tid(page, 'answers-resend').waitFor({state: 'visible', timeout: 30_000});
  await chooseAi(page, a, secrets);
  await shot('answers-again');
  await tid(page, 'answers-resend').click();
  await tid(page, 'failure').waitFor({state: 'hidden', timeout: 120_000});
}

// The failure panel's buttons: "Try again", "Change answers" (a failure that asks for new answers,
// Linux) and "Delete server" (cloud).
export const FAILURE_BUTTONS = ['failure-retry', 'failure-change', 'failure-delete-server'];

async function stepStates(page) {
  return page.locator('[data-testid^="progress-step-"]').evaluateAll((els) =>
    els.map((e) => `${e.getAttribute('data-testid').slice('progress-step-'.length)}=${e.getAttribute('data-state') ?? 'pending'}`));
}

// `onChange(states)` runs whenever a progress step changes state (the progress screenshots).
export async function awaitOutcome(page, {timeoutMs, logEveryMs = 60_000, pollMs = 250, log = console.log, onChange} = {}) {
  const start = Date.now();
  let lastLog = 0;
  let last = null;
  for (;;) {
    if (await tid(page, 'done').isVisible()) return 'done';
    if (pendingServices.has(page) && await tid(page, 'services').isVisible()) {
      const {keys, secrets} = pendingServices.get(page);
      pendingServices.delete(page);
      await decideServices(page, keys, secrets);
    }
    if (await tid(page, 'failure').isVisible()) {
      // A failed step has a step and a log tail. A server that stopped answering has, on the real
      // page, the step it stalled in and the page's own log (kind "unanswered"); an older page shows
      // only the panel's message (run 45533359144 waited 30 s for a failure-step that was never there).
      const text = async (id) => ((await tid(page, id).count()) ? ((await tid(page, id).first().textContent()) ?? '') : '');
      const offers = [];
      for (const id of FAILURE_BUTTONS) if (await tid(page, id).first().isVisible()) offers.push(id);
      return {
        kind: (await tid(page, 'failure').first().getAttribute('data-kind')) ?? '',
        failedStep: (await text('failure-step')).trim(),
        logTail: await text('failure-log'),
        message: (((await tid(page, 'failure').first().locator('p').count()) ? await tid(page, 'failure').first().locator('p').first().textContent() : '') ?? '').trim(),
        // all the panel shows (the hint under the message included), and the buttons it offers
        text: ((await tid(page, 'failure').first().innerText()) ?? '').replace(/\s+/g, ' ').trim(),
        offers,
      };
    }
    if (onChange) {
      const states = (await stepStates(page)).join(' ');
      if (states && states !== last) {
        last = states;
        await onChange(states);
      }
    }
    const now = Date.now();
    if (now - lastLog >= logEveryMs) {
      lastLog = now;
      log(`progress: ${(await stepStates(page)).join(' ') || 'no steps yet'}`);
    }
    if (now - start > timeoutMs) throw new Error(`setup did not finish within ${timeoutMs} ms (${(await stepStates(page)).join(' ')})`);
    await new Promise((r) => setTimeout(r, pollMs));
  }
}

// The QR is screenshotted into memory and decoded here in Node: never on disk, no second page.
// Transparent pixels are laid over white, as the page shows them.
export async function decodeQrPng(png) {
  const [{PNG}, {default: jsQR}] = await Promise.all([import('pngjs'), import('jsqr')]);
  const img = PNG.sync.read(png);
  const rgba = new Uint8ClampedArray(img.data.length);
  for (let i = 0; i < img.data.length; i += 4) {
    const a = img.data[i + 3] / 255;
    for (let c = 0; c < 3; c++) rgba[i + c] = Math.round(img.data[i + c] * a + 255 * (1 - a));
    rgba[i + 3] = 255;
  }
  return jsQR(rgba, img.width, img.height)?.data ?? null;
}

export async function readDone(page) {
  const serverUrl = ((await tid(page, 'done-server-url').textContent()) ?? '').trim();
  const pairLink = await tid(page, 'done-pair-link').getAttribute('href');
  const qrText = await decodeQrPng(await tid(page, 'done-qr').screenshot());
  const graphOffShown = await tid(page, 'done-graph-off').isVisible();
  return {serverUrl, pairLink, qrText, graphOffShown};
}
