// SPDX-License-Identifier: AGPL-3.0-only
// Drives the setup page headless through its contract 8 test ids. Against a local build (`dir`)
// the page is served at its real origin, so it runs under its real CSP and CORS rules; against
// the live page (`liveUrl`) nothing is routed. Typed secrets are registered with `Secrets` first.
import {readFile} from 'node:fs/promises';
import path from 'node:path';

export const PAGE_ORIGIN = 'https://jagajaga.github.io';
export const PAGE_URL = 'https://jagajaga.github.io/suslik/';

// The page's own requests, exempt from the destinations check: https, the page's host, and only its
// own path (/suslik/) or the browser's own /favicon.ico. Anything else on jagajaga.github.io (another
// project's pages) is a destination like any other.
export function isOwnRequest(url) {
  let u;
  try {
    u = new URL(url);
  } catch {
    return false;
  }
  return u.origin === PAGE_ORIGIN && (u.pathname.startsWith('/suslik/') || u.pathname === '/favicon.ico');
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
// these channels (contract 6).
export const FORBIDDEN = ['RTCPeerConnection', 'webkitRTCPeerConnection', 'WebTransport', 'SharedWorker'];

export async function openPage(browser, {dir, liveUrl, reroute, init, relaxCsp = false} = {}) {
  const context = await browser.newContext();
  const destinations = new Set();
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
      try {
        Object.defineProperty(window, name, {value: stub, writable: false, configurable: false});
      } catch {
        report(name); // cannot be replaced: fail closed all the same
      }
    }
  }, FORBIDDEN);
  context.on('response', async (res) => {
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
    await context.route(PAGE_URL + '**', (route) => settle(async () => {
      const rel = decodeURIComponent(new URL(route.request().url()).pathname.slice('/suslik/'.length)) || 'index.html';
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
  return {page, destinations, statusResult, created};
}

const tid = (page, id) => page.getByTestId(id);

// Register the value, then type it (a select is chosen instead).
async function setField(page, id, value, secrets, secretName) {
  if (secretName) secrets.add(secretName, value);
  const el = tid(page, id);
  if ((await el.evaluate((e) => e.tagName)) === 'SELECT') await el.selectOption(value);
  else await el.fill(value);
}

async function fillYou(page, a, secrets) {
  await setField(page, 'ai-anthropic-key', a.anthropicKey, secrets, 'anthropic-key');
  if (a.openaiKey) await setField(page, 'ai-openai-key', a.openaiKey, secrets, 'openai-key');
  await setField(page, 'ai-monthly-limit', a.monthlyLimit, secrets);
  await setField(page, 'owner-name', a.ownerName, secrets);
  await setField(page, 'owner-tz', a.ownerTz, secrets);
  if (a.fetchToken) await setField(page, 'prerelease-fetch-token', a.fetchToken, secrets, 'fetch-token');
}

export async function driveCloud(page, a, secrets) {
  await tid(page, 'path-cloud').click();
  await tid(page, 'provider-hetzner').click();
  await setField(page, 'cloud-token', a.hcloudToken, secrets, 'hcloud-token');
  await fillYou(page, a, secrets);
  await tid(page, 'cloud-create').click();
  await tid(page, 'server-address').waitFor({state: 'visible'});
}

// `runCommand(command)` runs the shown command on the VM and returns the address setup.sh printed.
export async function driveLinux(page, a, secrets, {runCommand} = {}) {
  await tid(page, 'path-linux').click();
  await fillYou(page, a, secrets);
  const command = ((await tid(page, 'linux-command').textContent()) ?? '').trim();
  const checksum = ((await tid(page, 'linux-checksum').textContent()) ?? '').trim();
  const setupCode = command.split(/\s+/).at(-1);
  secrets.add('setup-code', setupCode);
  if (runCommand) {
    const address = await runCommand(command);
    await tid(page, 'linux-server').fill(address);
    await tid(page, 'server-address').waitFor({state: 'visible'});
  }
  return {command, checksum, setupCode};
}

async function stepStates(page) {
  return page.locator('[data-testid^="progress-step-"]').evaluateAll((els) =>
    els.map((e) => `${e.getAttribute('data-testid').slice('progress-step-'.length)}=${e.getAttribute('data-state') ?? 'pending'}`));
}

export async function awaitOutcome(page, {timeoutMs, logEveryMs = 60_000, pollMs = 250, log = console.log} = {}) {
  const start = Date.now();
  let lastLog = 0;
  for (;;) {
    if (await tid(page, 'done').isVisible()) return 'done';
    if (await tid(page, 'failure').isVisible()) {
      return {
        failedStep: ((await tid(page, 'failure-step').textContent()) ?? '').trim(),
        logTail: (await tid(page, 'failure-log').textContent()) ?? '',
      };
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
