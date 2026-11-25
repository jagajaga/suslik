// SPDX-License-Identifier: AGPL-3.0-only
// lib/shots.mjs: what gets blacked out, and that a screenshot that would show a secret is never
// written. The planning is pure; the rest runs in headless Chromium (skipped without it, unless
// E2E_REQUIRE_BROWSER=1).
import test, {before, after} from 'node:test';
import assert from 'node:assert/strict';
import {existsSync, readFileSync, readdirSync} from 'node:fs';
import {mkdtemp, readdir, rm} from 'node:fs/promises';
import os from 'node:os';
import path from 'node:path';
import {fileURLToPath} from 'node:url';
import {PNG} from 'pngjs';
import {Secrets} from '../lib/redact.mjs';
import {SECRET_TESTIDS, KNOWN_SELECTOR, MASK_SELECTOR, createShots, plan, ShotLeak} from '../lib/shots.mjs';

const SETUP_SRC = fileURLToPath(new URL('../../../setup/src/', import.meta.url));

// ---------------------------------------------------------------- the plan (pure)

// a tiny DOM: [tag, parent, parts, covered]; text is derived like snapshotInPage does
function snap(rows) {
  const out = rows.map(([tag, parent, parts, covered = false]) => ({tag, parent, parts, covered, text: ''}));
  for (let i = out.length - 1; i >= 0; i--) out[i].text = out[i].parts.map((p) => (typeof p === 'number' ? out[p].text : p)).join('');
  return out;
}
const SECRET = 'S3CR3T-VALUE-123456';
const hidden = (t) => t.includes(SECRET);

test('a secret in an uncovered leaf is marked, and is a leak until covered', () => {
  const s = snap([['DIV', -1, ['hello ', 1]], ['P', 0, [`the key ${SECRET}`]]]);
  assert.deepEqual(plan(s, hidden).mark, [1]);
  assert.deepEqual(plan(s, hidden).leaks, [1]);
  s[1].covered = true;
  assert.deepEqual(plan(s, hidden).leaks, []);
});

test('a secret split over several children marks their parent', () => {
  const s = snap([['P', -1, [1, 2]], ['SPAN', 0, ['S3CR3T-VAL']], ['SPAN', 0, ['UE-123456']]]);
  assert.deepEqual(plan(s, hidden).mark, [0]);
});

test('only the deepest element is marked, not every ancestor of a marked one', () => {
  // section > div > code(secret); the section and div hold the secret only through the code
  const s = snap([['SECTION', -1, ['Your sign-in', 1]], ['DIV', 0, ['Password ', 2]], ['CODE', 1, [SECRET]]]);
  assert.deepEqual(plan(s, hidden).mark, [2]);
});

test('an element covered by an ancestor mask is no leak, and its text is not shown', () => {
  const s = snap([['DIV', -1, ['visible ', 1], true], ['CODE', 0, [SECRET]]]);
  const p = plan(s, hidden);
  assert.deepEqual(p.leaks, []);
  assert.ok(!p.shown.includes(SECRET) && !p.shown.includes('visible'));
});

test('the loose form of a secret (grouped, other case) counts too', () => {
  const secrets = new Secrets();
  secrets.add('pair-code', 'K7M2QX9P');
  assert.ok(secrets.appearsIn('code: k7m2-qx9p'));
  assert.ok(!secrets.appearsIn('K7M2 nothing else'));
});

// ---------------------------------------------------------------- the known secret elements

test('every element that holds a secret, a key or the address is masked by its test id', () => {
  for (const id of ['cloud-token', 'ai-anthropic-key', 'ai-openai-key', 'prerelease-fetch-token', 'linux-command', 'linux-server',
    'server-address', 'signin-user-code', 'done-server-url', 'done-qr', 'done-owner-password', 'done-totp-qr', 'done-totp-text']) {
    assert.ok(SECRET_TESTIDS.includes(id), `${id} is not masked`);
    assert.ok(KNOWN_SELECTOR.includes(`[data-testid="${id}"]`) && MASK_SELECTOR.includes(`[data-testid="${id}"]`), id);
  }
  assert.ok(KNOWN_SELECTOR.includes('input[type="password"]'));
});

// A renamed test id would silently unmask an element: each one must exist in the page's source.
test('every masked test id exists in the setup page', () => {
  const src = readdirSync(SETUP_SRC).filter((f) => f.endsWith('.js')).map((f) => readFileSync(path.join(SETUP_SRC, f), 'utf8')).join('\n');
  for (const id of SECRET_TESTIDS) assert.ok(src.includes(`'${id}'`) || src.includes(`"${id}"`), `${id} is not in setup/src`);
});

// ---------------------------------------------------------------- in the browser

const required = process.env.E2E_REQUIRE_BROWSER === '1';
const pw = await import('@playwright/test').catch(() => null);
let exe = null;
try {
  exe = pw?.chromium.executablePath();
} catch { /* not installed */ }
const haveBrowser = !!exe && existsSync(exe);
const skip = haveBrowser ? false : 'Chromium is not installed (npm ci and npx playwright install chromium in tests/setup-e2e); set E2E_REQUIRE_BROWSER=1 to fail instead';
if (!haveBrowser && required) test('Chromium is installed (E2E_REQUIRE_BROWSER=1)', () => assert.fail('Chromium is not installed'));

let browser;
before(async () => {
  if (haveBrowser) browser = await pw.chromium.launch();
});
after(async () => {
  await browser?.close();
});

const PASSWORD = 'owner-password-unregistered-0001';
const PAGE = `<!doctype html><body style="margin:0;background:#fff;font:16px sans-serif">
<p id="free" style="width:600px">The key is ${SECRET} here</p>
<p>Password <code data-testid="done-owner-password" id="pw" style="display:inline-block;width:300px;background:#fff">${PASSWORD}</code></p>
<p id="ip">Server 203.0.113.7</p>
<p id="plain">Nothing secret</p>
</body>`;

async function withPage(html, fn) {
  const context = await browser.newContext({viewport: {width: 800, height: 400}});
  const page = await context.newPage();
  await page.setContent(html);
  const dir = await mkdtemp(path.join(os.tmpdir(), 'shots-test-'));
  try {
    return await fn(page, dir);
  } finally {
    await context.close();
    await rm(dir, {recursive: true, force: true});
  }
}

const centre = async (page, sel) => page.locator(sel).evaluate((e) => {
  const r = e.getBoundingClientRect();
  return {x: Math.round(r.x + r.width / 2), y: Math.round(r.y + r.height / 2)};
});
const pixel = (png, {x, y}) => {
  const i = (png.width * y + x) * 4;
  return [png.data[i], png.data[i + 1], png.data[i + 2]];
};

test('a registered value, the hidden address and a known secret element are blacked out; the rest is not', {skip}, () => withPage(PAGE, async (page, dir) => {
  const secrets = new Secrets();
  secrets.add('anthropic-key', SECRET);
  const shots = createShots({dir, secrets});
  shots.hide('203.0.113.7');
  const file = await shots.take(page, 'unit', 'done');
  assert.equal(path.basename(file), '01-done.png');
  const png = PNG.sync.read(readFileSync(file));
  for (const sel of ['#free', '#pw', '#ip']) assert.deepEqual(pixel(png, await centre(page, sel)), [0, 0, 0], `${sel} is not blacked out`);
  assert.notDeepEqual(pixel(png, await centre(page, '#plain')), [0, 0, 0]);
  const [rec] = shots.record;
  // what the screenshot shows as text holds no secret, registered or known by its element
  for (const v of [SECRET, PASSWORD, '203.0.113.7']) assert.ok(!rec.shown.includes(v), `${v} shows`);
  assert.ok(rec.shown.includes('Nothing secret'));
  assert.ok(rec.known.includes('done-owner-password'));
}));

test('a page that re-renders a secret faster than it can be masked gets no screenshot', {skip}, () => withPage(`<!doctype html><body><div id="box"></div>
<script>setInterval(() => { const p = document.createElement('p'); p.textContent = '${SECRET}'; document.getElementById('box').replaceChildren(p); }, 1);</script></body>`, async (page, dir) => {
  const secrets = new Secrets();
  secrets.add('anthropic-key', SECRET);
  const shots = createShots({dir, secrets});
  await assert.rejects(shots.take(page, 'unit', 'racy'), ShotLeak);
  assert.deepEqual(await readdir(dir).catch(() => []), []);
  assert.equal(shots.record.length, 0);
}));

test('without a directory nothing is taken', {skip}, () => withPage(PAGE, async (page) => {
  const shots = createShots({dir: null, secrets: new Secrets()});
  assert.equal(await shots.take(page, 'unit', 'x'), null);
}));

test('a password field is masked even when its value is unknown', {skip}, () => withPage(
  '<!doctype html><body style="margin:0;background:#fff"><input id="k" type="password" style="width:400px;height:40px;background:#fff;border:0"></body>',
  async (page, dir) => {
    await page.locator('#k').fill('typed-but-never-registered');
    const shots = createShots({dir, secrets: new Secrets()});
    const png = PNG.sync.read(readFileSync(await shots.take(page, 'unit', 'field')));
    assert.deepEqual(pixel(png, await centre(page, '#k')), [0, 0, 0]);
  }));
