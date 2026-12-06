// SPDX-License-Identifier: AGPL-3.0-only
// The page driver against the fake page and the fakes, in headless Chromium. Skipped when the
// browser is not installed (the lint job), unless E2E_REQUIRE_BROWSER=1.
import test, {before, after} from 'node:test';
import assert from 'node:assert/strict';
import {existsSync} from 'node:fs';
import http from 'node:http';
import {fileURLToPath} from 'node:url';
import {startFakeServer, startFakeHetzner} from '../fixtures/fakes.mjs';
import {Secrets} from '../lib/redact.mjs';
import {PAGE_ORIGIN, PAGE_URL, isOwnRequest, openPage, drawBackground, driveCloud, driveLinux, awaitOutcome, readDone} from '../lib/page.mjs';

const DIR = fileURLToPath(new URL('../fixtures/fake-page/', import.meta.url));
const required = process.env.E2E_REQUIRE_BROWSER === '1';
const pw = await import('@playwright/test').catch(() => null);
const chromium = pw?.chromium;
let exe = null;
try {
  exe = chromium?.executablePath();
} catch { /* not installed */ }
const haveBrowser = !!exe && existsSync(exe);
const skip = haveBrowser ? false : 'Chromium is not installed (npm ci and npx playwright install chromium in tests/setup-e2e); set E2E_REQUIRE_BROWSER=1 to fail instead';

if (!haveBrowser && required) {
  test('Chromium is installed (E2E_REQUIRE_BROWSER=1)', () => assert.fail('Chromium is not installed'));
}

const SERVER_URL = 'https://203-0-113-7.sslip.io';
const answers = {hcloudToken: 'hcloud-token-abcdef123456', anthropicKey: 'sk-ant-test-abcdef123456', monthlyLimit: '5', ownerName: 'Ada Example', ownerTz: 'Europe/Berlin'};

let browser;
before(async () => {
  if (haveBrowser) browser = await chromium.launch();
});
after(async () => {
  await browser?.close();
});

async function withRun(opts, fn) {
  const server = await startFakeServer({setupCode: 'x', result: {server_url: SERVER_URL}});
  const hetzner = await startFakeHetzner();
  const reroute = {'api.hetzner.cloud': hetzner.url, '*.sslip.io': server.url, '*.nip.io': server.url, ...(opts.reroute ?? {})};
  const opened = await openPage(browser, {dir: DIR, reroute, relaxCsp: opts.relaxCsp, init: {pollMs: 50, ...(opts.init ?? {})}});
  try {
    server.state.setupCode = await opened.page.evaluate(() => window.__setupCode);
    server.state.failed = opts.failed ?? null;
    return await fn({...opened, server, hetzner});
  } finally {
    await opened.page.context().close();
    await server.close();
    await hetzner.close();
  }
}

test('the page runs at the production origin', {skip}, () => withRun({}, async ({page}) => {
  assert.equal(await page.evaluate(() => location.origin), PAGE_ORIGIN);
  assert.equal(page.url(), PAGE_URL);
}));

test('a cloud run against fakes reaches done and captures the result', {skip}, () => withRun({}, async ({page, statusResult, created, server, hetzner}) => {
  await driveCloud(page, answers, new Secrets());
  assert.equal(await awaitOutcome(page, {timeoutMs: 15000, logEveryMs: 1e9}), 'done');
  const made = await created;
  assert.match(String(made.ipv4), /^203\.0\.113\./);
  assert.equal((await statusResult).done, true);
  const post = hetzner.state.calls.find((c) => c.method === 'POST' && c.path === '/servers');
  assert.match(post.body.name, /^suslik-[a-z0-9]{4}$/);
  assert.equal(post.auth, `Bearer ${answers.hcloudToken}`);
  assert.ok(server.state.calls.every((c) => c.headers['x-setup-code'] === server.state.setupCode));
}));

test('the QR text is the landing link and the Mac link the app link', {skip}, () => withRun({}, async ({page}) => {
  await driveCloud(page, answers, new Secrets());
  await awaitOutcome(page, {timeoutMs: 15000, logEveryMs: 1e9});
  const d = await readDone(page);
  assert.equal(d.serverUrl, SERVER_URL);
  assert.equal(d.qrText, `${SERVER_URL}/pair?code=K7M2QX9P`);
  assert.equal(d.pairLink, `suslik://pair?server=${encodeURIComponent(SERVER_URL)}&code=K7M2QX9P`);
  assert.equal(d.graphOffShown, false);
}));

test('the graph-off notice is reported', {skip}, async () => {
  const server = await startFakeServer({setupCode: 'x', result: {server_url: SERVER_URL, graph: 'off-no-openai-key'}});
  const hetzner = await startFakeHetzner();
  const {page} = await openPage(browser, {dir: DIR, reroute: {'api.hetzner.cloud': hetzner.url, '*.sslip.io': server.url}, init: {pollMs: 50}});
  try {
    server.state.setupCode = await page.evaluate(() => window.__setupCode);
    await driveCloud(page, answers, new Secrets());
    await awaitOutcome(page, {timeoutMs: 15000, logEveryMs: 1e9});
    assert.equal((await readDone(page)).graphOffShown, true);
  } finally {
    await page.context().close();
    await server.close();
    await hetzner.close();
  }
});

test('an extra request to a third host is recorded', {skip}, () => withRun({init: {extraHost: 'https://fonts.example.org/x.css'}}, async ({page, destinations}) => {
  await driveCloud(page, answers, new Secrets());
  await awaitOutcome(page, {timeoutMs: 15000, logEveryMs: 1e9});
  assert.ok(destinations.has('fonts.example.org'), [...destinations].join(','));
  assert.ok(destinations.has('api.hetzner.cloud'));
  assert.ok(destinations.has('203-0-113-7.sslip.io') || [...destinations].some((h) => h.endsWith('.sslip.io')));
  assert.ok(![...destinations].some((h) => h === new URL(PAGE_URL).host));
}));

test('the linux command matches the published form', {skip}, () => withRun({}, async ({page, server}) => {
  const secrets = new Secrets();
  const {command, checksum, setupCode} = await driveLinux(page, answers, secrets, {runCommand: async () => SERVER_URL});
  assert.match(command, /^curl -fsSL https:\/\/github\.com\/jagajaga\/suslik\/releases\/download\/v[^/]+\/setup\.sh \| sudo sh -s -- [A-Z2-7]{52}$/);
  assert.match(checksum, /^[0-9a-f]{64}$/);
  assert.equal(setupCode, server.state.setupCode);
  assert.equal(await awaitOutcome(page, {timeoutMs: 15000, logEveryMs: 1e9}), 'done');
  // the real page shows the IP address it reads from the pasted one
  assert.equal(await page.getByTestId('server-address').textContent(), '203.0.113.7');
}));

test('the linux page answers the answers action', {skip}, () => withRun({}, async ({page, server}) => {
  server.state.action = {kind: 'answers'};
  await driveLinux(page, answers, new Secrets(), {runCommand: async () => SERVER_URL});
  await awaitOutcome(page, {timeoutMs: 15000, logEveryMs: 1e9});
  assert.match(server.state.answers, /OWNER_NAME=Ada Example\n/);
  assert.match(server.state.answers, /AI_MONTHLY_LIMIT_USD=5\n/);
}));

// The real page's "The server has not answered for 20 minutes": a failure panel with no step and no log.
test('a failure without a step (the server stopped answering) is an outcome too, with its message', {skip}, () => withRun({}, async ({page}) => {
  await page.evaluate(() => {
    const f = document.querySelector('[data-testid="failure"]');
    f.querySelector('[data-testid="failure-step"]').remove();
    f.querySelector('[data-testid="failure-log"]').remove();
    document.getElementById('failure-message').textContent = 'The server has not answered for 20 minutes.';
    f.hidden = false;
  });
  const started = Date.now();
  const out = await awaitOutcome(page, {timeoutMs: 15000, logEveryMs: 1e9});
  assert.deepEqual(out, {kind: '', failedStep: '', logTail: '', message: 'The server has not answered for 20 minutes.'});
  assert.ok(Date.now() - started < 5000, 'it waited for a step that is not there');
}));

test('a failure shows the step and log tail', {skip}, () => withRun({failed: {step: 'install', message: 'boom', log_tail: 'line one\nline two'}}, async ({page, server}) => {
  await driveCloud(page, answers, new Secrets());
  const out = await awaitOutcome(page, {timeoutMs: 15000, logEveryMs: 1e9});
  assert.equal(out.failedStep, 'install');
  assert.match(out.logTail, /line one\nline two/);
  assert.equal(await page.getByTestId('progress-step-install').getAttribute('data-state'), 'failed');
  // retry: the server runs the step again and setup completes
  await page.getByTestId('failure-retry').click();
  await page.getByTestId('failure').waitFor({state: 'hidden'});
  assert.equal(await awaitOutcome(page, {timeoutMs: 15000, logEveryMs: 1e9}), 'done');
  assert.equal(server.state.retries, 1);
}));

test('awaitOutcome logs only step ids and states', {skip}, () => withRun({failed: null}, async ({page, server}) => {
  server.state.action = {kind: 'answers'};
  server.state.answers = 'x'; // stays on "answers", never done
  await driveCloud(page, answers, new Secrets());
  const lines = [];
  await assert.rejects(awaitOutcome(page, {timeoutMs: 1200, logEveryMs: 300, log: (l) => lines.push(l)}), /did not finish/);
  assert.ok(lines.length >= 2);
  for (const l of lines) assert.match(l, /^progress: (\w+=(done|running|pending|failed) ?)+$/);
}));

test('every typed secret is registered before it is typed', {skip}, () => withRun({}, async ({page}) => {
  const events = [];
  const secrets = new Secrets();
  const add = secrets.add.bind(secrets);
  secrets.add = (name, value) => { events.push(['add', value]); return add(name, value); };
  const getByTestId = page.getByTestId.bind(page);
  page.getByTestId = (id) => {
    const l = getByTestId(id);
    const fill = l.fill.bind(l);
    l.fill = (v, o) => { events.push(['fill', v]); return fill(v, o); };
    return l;
  };
  await driveCloud(page, {...answers, fetchToken: 'ghp_testtoken1234567890'}, secrets);
  for (const v of [answers.hcloudToken, answers.anthropicKey, 'ghp_testtoken1234567890']) {
    const a = events.findIndex((e) => e[0] === 'add' && e[1] === v);
    const f = events.findIndex((e) => e[0] === 'fill' && e[1] === v);
    assert.ok(a >= 0 && f >= 0 && a < f, `secret not registered before typing: ${a} ${f}`);
  }
  assert.equal(secrets.redact(`x ${answers.hcloudToken} y`), 'x ***hcloud-token*** y');
}));

// One test per channel: a request to a third host by any route must land in `destinations`.
async function channel(opts, expected, ready = () => true) {
  await withRun(opts, async ({page, destinations}) => {
    const deadline = Date.now() + 10000;
    while (!ready(destinations) && Date.now() < deadline) await new Promise((r) => setTimeout(r, 100));
    assert.ok(destinations.has(expected), `${expected} missing from ${[...destinations].join(',')}`);
  });
}

test('a websocket to a third host is recorded', {skip}, () =>
  channel({relaxCsp: true, init: {wsHost: 'wss://ws.example.org/socket'}}, 'ws.example.org', (d) => d.has('ws.example.org')));

test('an iframe to a third host is recorded', {skip}, () =>
  channel({init: {iframeHost: 'https://frame.example.org/'}}, 'frame.example.org', (d) => d.has('frame.example.org')));

test('a popup to a third host is recorded', {skip}, () =>
  channel({init: {popupHost: 'https://popup.example.org/'}}, 'popup.example.org', (d) => d.has('popup.example.org')));

test('a service worker fetch to a third host is recorded', {skip}, () =>
  channel({init: {serviceWorker: 'setup/sw.js'}}, 'sw-fetch.example.org', (d) => d.has('sw-fetch.example.org')));

// Channels the recording cannot see into fail closed: each one leaves a `forbidden:` entry that no
// allowed set holds.
test('a service worker is forbidden', {skip}, () =>
  channel({init: {serviceWorker: 'setup/sw.js'}}, 'forbidden:serviceworker', (d) => d.has('forbidden:serviceworker')));

test('a dedicated worker is forbidden', {skip}, () =>
  channel({init: {worker: 'setup/sw.js'}}, 'forbidden:worker', (d) => d.has('forbidden:worker')));

test('a shared worker is forbidden', {skip}, () =>
  channel({init: {sharedWorker: 'setup/sw.js'}}, 'forbidden:SharedWorker', (d) => d.has('forbidden:SharedWorker')));

test('an RTCPeerConnection is forbidden and never made', {skip}, () => withRun({init: {rtc: true}}, async ({page, destinations}) => {
  const deadline = Date.now() + 10000;
  while (!destinations.has('forbidden:RTCPeerConnection') && Date.now() < deadline) await new Promise((r) => setTimeout(r, 100));
  assert.ok(destinations.has('forbidden:RTCPeerConnection'), [...destinations].join(','));
  assert.equal(await page.evaluate(() => { try { new RTCPeerConnection(); return 'made'; } catch (e) { return e.name; } }), 'SecurityError');
}));

test('a WebTransport session is forbidden', {skip}, () =>
  channel({init: {webTransport: 'https://wt.example.org/'}}, 'forbidden:WebTransport', (d) => d.has('forbidden:WebTransport')));

test('plain http to a third host is recorded with its scheme', {skip}, () =>
  channel({init: {popupHost: 'http://plain.example.org/'}}, 'http://plain.example.org', (d) => d.has('http://plain.example.org')));

test('every hop of a redirect chain ending on a third host is recorded', {skip}, async () => {
  const redirector = http.createServer((req, res) => {
    res.writeHead(302, {location: 'https://landing.example.net/final.png'});
    res.end();
  });
  await new Promise((r) => redirector.listen(0, '127.0.0.1', r));
  try {
    const url = `http://127.0.0.1:${redirector.address().port}`;
    await channel({reroute: {'redir.example.org': url}, init: {redirectHost: 'https://redir.example.org/start.png'}}, 'landing.example.net', (d) => d.has('landing.example.net'));
    await channel({reroute: {'redir.example.org': url}, init: {redirectHost: 'https://redir.example.org/start.png'}}, 'redir.example.org', (d) => d.has('landing.example.net'));
  } finally {
    redirector.closeAllConnections();
    await new Promise((r) => redirector.close(r));
  }
});

// Fresh same-origin documents get the stubs too: a script cannot take an unstubbed
// RTCPeerConnection from a new about:blank or srcdoc frame, a frame inside one, or an empty popup.
for (const kind of ['blank', 'srcdoc', 'nested', 'popup']) {
  test(`an RTCPeerConnection taken from a ${kind} child document is forbidden and never made`, {skip}, () => withRun({init: {frameRtc: kind}}, async ({page, destinations}) => {
    const deadline = Date.now() + 10000;
    while (!destinations.has('forbidden:RTCPeerConnection') && Date.now() < deadline) await new Promise((r) => setTimeout(r, 100));
    assert.ok(destinations.has('forbidden:RTCPeerConnection'), [...destinations].join(','));
    assert.equal(await page.evaluate(() => window.__frameRtc), 'refused');
  }));
}

test('any child frame is forbidden, even an empty one', {skip}, () =>
  channel({init: {frameRtc: 'blank'}}, 'forbidden:frame', (d) => d.has('forbidden:frame')));

test('only the page\'s own path on its host is exempt', () => {
  assert.equal(PAGE_URL, 'https://jagajaga.me/suslik/setup');
  const host = new URL(PAGE_URL).host;
  assert.ok(isOwnRequest(PAGE_URL));
  assert.ok(isOwnRequest(`${PAGE_URL}?x=1`));
  assert.ok(isOwnRequest(`${PAGE_URL}/fake.js`));
  assert.ok(isOwnRequest(`${PAGE_ORIGIN}/favicon.ico`));
  for (const u of [`${PAGE_ORIGIN}/`, `${PAGE_ORIGIN}/suslik/`, `${PAGE_ORIGIN}/suslik/x.css`, `${PAGE_URL}x`, `${PAGE_ORIGIN}/other/x.css`,
    PAGE_URL.replace('https:', 'http:'), PAGE_URL.replace('https:', 'wss:'), PAGE_URL.replace(host, `${host}.evil.test`),
    'https://jagajaga.github.io/suslik/', 'not a url']) {
    assert.ok(!isOwnRequest(u), u);
  }
});

test('another path on the page\'s host is recorded; its favicon is not', {skip}, async () => {
  const host = new URL(PAGE_URL).host;
  await channel({init: {extraHost: `${PAGE_ORIGIN}/suslik/`}}, host, (d) => d.has(host));
  await withRun({init: {extraHost: `${PAGE_ORIGIN}/favicon.ico`}}, async ({page, destinations}) => {
    await page.waitForLoadState('networkidle');
    assert.ok(!destinations.has(host), [...destinations].join(','));
  });
});

// The live background is the page's only requestAnimationFrame user: held while the run drives the page (a loaded
// runner's software GL otherwise left no frame for screenshots and clicks), drawn one frame per picture.
test('the background holds still while the run drives the page and draws one frame for a picture', {skip, timeout: 60_000}, async () => {
  await withRun({}, async ({page}) => {
    await page.evaluate(() => {
      window.__frames = 0;
      const tick = () => { window.__frames++; requestAnimationFrame(tick); };
      requestAnimationFrame(tick);
    });
    await page.waitForTimeout(300);
    assert.equal(await page.evaluate(() => window.__frames), 0, 'no frame while held');
    await drawBackground(page);
    assert.equal(await page.evaluate(() => window.__frames), 1, 'one frame for the picture');
    await page.waitForTimeout(300);
    assert.equal(await page.evaluate(() => window.__frames), 1, 'and held again after it');
  });
});
