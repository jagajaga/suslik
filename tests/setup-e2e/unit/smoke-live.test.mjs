// SPDX-License-Identifier: AGPL-3.0-only
// bin/smoke-live.mjs against a local copy: a server plays the live page, the release downloads and
// the API. The request check runs in headless Chromium, skipped when it is not installed unless
// E2E_REQUIRE_BROWSER=1.
import test, {after} from 'node:test';
import assert from 'node:assert/strict';
import {createHash} from 'node:crypto';
import {existsSync} from 'node:fs';
import http from 'node:http';
import {CONNECT_SRC, smoke, browserRequests} from '../bin/smoke-live.mjs';

const TAG = 'v1.2.3';
const REPO = 'jagajaga/suslik';
const COMMIT = 'c'.repeat(40);
const sha = (s) => createHash('sha256').update(s).digest('hex');

function pageHtml({csp = `default-src 'none'; img-src data:; ${CONNECT_SRC}; base-uri 'none'`, extra = '', info = {}} = {}) {
  const build = {release: TAG, prerelease: false, setupSha256: sha(SETUP),
    setupUrl: `https://github.com/${REPO}/releases/download/${TAG}/setup.sh`, commit: COMMIT, dirty: false, ...info};
  return `<!doctype html><html><head>${csp === null ? '' : `<meta http-equiv="Content-Security-Policy" content="${csp}">`}`
    + `<title>Suslik setup</title></head><body>${extra}<footer class="stamp">Built from <a href="https://github.com/${REPO}/tree/${COMMIT}">`
    + `${COMMIT.slice(0, 12)}</a></footer><script type="application/json" id="build-info">${JSON.stringify(build)}</script></body></html>`;
}

const servers = [];
async function serve(routes) {
  const srv = http.createServer((req, res) => {
    const body = routes[req.url.split('?')[0]];
    if (req.headers.authorization) { res.writeHead(400); res.end('a token was sent'); return; }
    if (body === undefined) { res.writeHead(404); res.end('not found'); return; }
    res.writeHead(200, {'content-type': /(\/|\/setup)$/.test(req.url) ? 'text/html' : 'application/octet-stream'});
    res.end(body);
  });
  await new Promise((r) => srv.listen(0, '127.0.0.1', r));
  servers.push(srv);
  return `http://127.0.0.1:${srv.address().port}`;
}
after(() => servers.forEach((s) => s.close()));

// One server plays the page's host and GitHub for every run: setup.sh names its origin, as a release
// built for that page does (release-draft.yml's SETUP_PAGE_ORIGIN).
const routes = {};
const BASE = await serve(routes);
const setupFor = (origin) => `#!/bin/sh\nVERSION='1.2.3'\nSETUP_PAGE_ORIGIN='${origin}'\necho setup\n`;
const SETUP = setupFor(BASE);

async function run({served, release, sums, setup = SETUP, browser = false} = {}) {
  const page = release ?? pageHtml();
  const dl = `/${REPO}/releases/download/${TAG}`;
  const base = BASE;
  for (const k of Object.keys(routes)) delete routes[k];
  Object.assign(routes, {
    '/suslik/setup': served ?? page,
    [`${dl}/suslik-setup.html`]: page,
    [`${dl}/setup.sh`]: setup,
    [`${dl}/SHA256SUMS`]: sums ?? `${sha(SETUP)}  setup.sh\n${sha(page)}  suslik-setup.html\n`,
    [`/repos/${REPO}/commits/${TAG}`]: JSON.stringify({sha: COMMIT}),
  });
  const results = await smoke({url: `${base}/suslik/setup`, tag: TAG, repo: REPO, downloadBase: base, apiUrl: base,
    loadRequests: browser ? browserRequests : async () => []});
  return {results, failed: results.filter((r) => !r.ok).map((r) => r.name)};
}

test('passes on the release file', async () => {
  const {failed, results} = await run();
  assert.deepEqual(failed, [], JSON.stringify(results));
});

test('fails when setup.sh lets another origin read the status', async () => {
  for (const other of ['https://jagajaga.github.io', 'https://example.org']) {
    const setup = setupFor(other);
    const page = pageHtml({info: {setupSha256: sha(setup)}});
    const {failed, results} = await run({release: page, setup, sums: `${sha(setup)}  setup.sh\n${sha(page)}  suslik-setup.html\n`});
    assert.deepEqual(failed, ['page origin'], JSON.stringify(results));
  }
  const {failed} = await run({setup: '#!/bin/sh\necho no origin\n'});
  assert.ok(failed.includes('page origin'), failed);
});

test('fails on a changed file', async () => {
  const {failed} = await run({served: pageHtml().replace('Suslik setup', 'Suslik setup!')});
  assert.ok(failed.includes('served page is the release page'), failed);
});

test('fails on a missing CSP meta', async () => {
  const page = pageHtml({csp: null});
  assert.ok((await run({release: page})).failed.includes('csp'));
});

test('fails on an extra connect-src host', async () => {
  const page = pageHtml({csp: `default-src 'none'; ${CONNECT_SRC} https://collector.example.org`});
  assert.ok((await run({release: page})).failed.includes('csp'));
});

test('fails on a second CSP meta', async () => {
  const page = pageHtml().replace('<title>', `<meta http-equiv="content-security-policy" content="connect-src *"><title>`);
  assert.ok((await run({release: page})).failed.includes('csp'));
});

test('fails when SHA256SUMS does not match setup.sh', async () => {
  const {failed} = await run({sums: `${'0'.repeat(64)}  setup.sh\n`});
  assert.ok(failed.includes('SHA256SUMS'), failed);
});

test('fails when the page shows another setup.sh hash or URL', async () => {
  assert.ok((await run({release: pageHtml({info: {setupSha256: '1'.repeat(64)}})})).failed.includes('setup.sh'));
  assert.ok((await run({release: pageHtml({info: {setupUrl: 'https://example.org/setup.sh'}})})).failed.includes('setup.sh'));
});

test('fails on a pre-release or dirty build, or another commit', async () => {
  assert.ok((await run({release: pageHtml({info: {prerelease: true}})})).failed.includes('release build'));
  assert.ok((await run({release: pageHtml({info: {dirty: true}})})).failed.includes('release build'));
  assert.ok((await run({release: pageHtml({info: {commit: 'd'.repeat(40)}})})).failed.includes('commit'));
});

test('fails when a download needs a token', async () => {
  const base = await serve({'/suslik/': pageHtml()});
  const results = await smoke({url: `${base}/suslik/setup`, tag: TAG, repo: REPO, downloadBase: base, apiUrl: base, loadRequests: null});
  assert.deepEqual(results.map((r) => [r.name, r.ok]), [['download', false]]);
});

let exe = null;
try {
  exe = (await import('@playwright/test')).chromium.executablePath();
} catch { /* not installed */ }
const skip = exe && existsSync(exe) ? false : 'Chromium is not installed; set E2E_REQUIRE_BROWSER=1 to fail instead';
if (skip && process.env.E2E_REQUIRE_BROWSER === '1') test('Chromium is installed (E2E_REQUIRE_BROWSER=1)', () => assert.fail(skip));

test('a page that loads nothing passes in the browser', {skip}, async () => {
  const {failed} = await run({browser: true});
  assert.deepEqual(failed, []);
});

test('fails on a request to a third host', {skip}, async () => {
  const third = await serve({'/x.png': 'not really a png'});
  const host = third.replace('127.0.0.1', 'localhost');
  const page = pageHtml({csp: `default-src 'none'; img-src ${host}; ${CONNECT_SRC}`, extra: `<img src="${host}/x.png">`});
  const {failed, results} = await run({release: page, browser: true});
  assert.deepEqual(failed, ['requests'], JSON.stringify(results));
  assert.match(results.find((r) => r.name === 'requests').detail, /localhost/);
});
