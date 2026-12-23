// SPDX-License-Identifier: AGPL-3.0-only
// The built landing page in Chromium, at a phone's, a laptop's and a wide screen's width: it loads with no
// script error and no failed request of its own, nothing sticks out sideways, and every picture it shows has
// loaded once scrolled to. A full-page screenshot of each width is kept for a person to look at.
// test.yml's site job runs it in the pinned Playwright image (its Chromium; the library from setup/e2e's lock).
//
//   node site/test/browser.mjs DIST_DIR OUT_DIR
import { createReadStream, existsSync, mkdirSync, statSync } from 'node:fs';
import { createServer } from 'node:http';
import { createRequire } from 'node:module';
import { extname, join, normalize, resolve } from 'node:path';

const [dist, out] = process.argv.slice(2).map((p) => resolve(p));
if (!dist || !out || !existsSync(join(dist, 'index.html'))) {
  console.error('usage: node site/test/browser.mjs DIST_DIR OUT_DIR (DIST_DIR: node site/build.mjs\'s output)');
  process.exit(2);
}
const require = createRequire(resolve(import.meta.dirname, '../../setup/e2e/package.json'));
const { chromium } = require('@playwright/test');

const WIDTHS = [[390, 844], [1280, 800], [1920, 1080]];
const TYPES = { '.html': 'text/html', '.js': 'text/javascript', '.mjs': 'text/javascript', '.css': 'text/css',
  '.svg': 'image/svg+xml', '.png': 'image/png', '.webp': 'image/webp', '.avif': 'image/avif', '.jpg': 'image/jpeg',
  '.ico': 'image/x-icon', '.json': 'application/json', '.woff2': 'font/woff2' };

const server = createServer((req, res) => {
  const path = normalize(decodeURIComponent(new URL(req.url, 'http://x').pathname)).replace(/^(\.\.[/\\])+/, '');
  let file = join(dist, path);
  if (existsSync(file) && statSync(file).isDirectory()) file = join(file, 'index.html');
  if (!file.startsWith(dist) || !existsSync(file)) { res.writeHead(404).end(); return; }
  res.writeHead(200, { 'content-type': TYPES[extname(file)] || 'application/octet-stream' });
  createReadStream(file).pipe(res);
});
await new Promise((ok) => server.listen(0, '127.0.0.1', ok));
const origin = `http://127.0.0.1:${server.address().port}`;
mkdirSync(out, { recursive: true });

const problems = [];
const browser = await chromium.launch();
try {
  for (const [width, height] of WIDTHS) {
    const page = await browser.newPage({ viewport: { width, height } });
    const say = (what) => problems.push(`${width}px: ${what}`);
    page.on('pageerror', (e) => say(`script error: ${e.message}`));
    page.on('console', (m) => { if (m.type() === 'error') say(`console error: ${m.text()}`); });
    page.on('requestfailed', (r) => { if (r.url().startsWith(origin)) say(`failed: ${r.url()} (${r.failure()?.errorText})`); });
    page.on('response', (r) => { if (r.url().startsWith(origin) && r.status() >= 400) say(`HTTP ${r.status()}: ${r.url()}`); });
    await page.goto(`${origin}/`, { waitUntil: 'load' });
    // scroll through, so lazy pictures load and scroll-driven motion runs
    const total = await page.evaluate(() => document.documentElement.scrollHeight);
    for (let y = 0; y < total; y += Math.round(height * 0.8)) {
      await page.evaluate((top) => window.scrollTo(0, top), y);
      await page.waitForTimeout(150);
    }
    await page.waitForLoadState('networkidle');
    const found = await page.evaluate(() => {
      const doc = document.documentElement;
      const wide = doc.scrollWidth > window.innerWidth + 1
        ? [...document.querySelectorAll('body *')]
          .filter((e) => e.getBoundingClientRect().right > window.innerWidth + 1 && getComputedStyle(e).position !== 'fixed')
          .slice(0, 5).map((e) => `${e.tagName.toLowerCase()}${e.id ? '#' + e.id : ''}${e.className && typeof e.className === 'string' ? '.' + e.className.trim().split(/\s+/).join('.') : ''}`)
        : [];
      // (a lazy picture never scrolled to, one of another width's layout, is not complete: not counted)
      const broken = [...document.images].filter((i) => (i.currentSrc || i.src) && i.complete && i.naturalWidth === 0)
        .map((i) => i.currentSrc || i.src);
      return { scrollWidth: doc.scrollWidth, innerWidth: window.innerWidth, wide, broken };
    });
    if (found.scrollWidth > found.innerWidth + 1) {
      say(`the page is ${found.scrollWidth}px wide in a ${found.innerWidth}px window (sticking out: ${found.wide.join(', ')})`);
    }
    for (const src of found.broken) say(`picture did not load: ${src}`);
    await page.evaluate(() => window.scrollTo(0, 0));
    // the checks are done: this picture is for a person. Drawn on two cores of a busy runner, a full page can take
    // longer than Playwright's 30 s
    await page.screenshot({ path: join(out, `site-${width}.png`), fullPage: true, animations: 'disabled', timeout: 80_000 });
    console.log(`${width}x${height}: checked, ${join(out, `site-${width}.png`)}`);
    await page.close();
  }
} finally {
  await browser.close();
  server.close();
}
if (problems.length) {
  for (const p of problems) console.error(`::error::site: ${p}`);
  process.exit(1);
}
console.log(`the landing page loads cleanly at ${WIDTHS.map(([w]) => `${w}px`).join(', ')}`);
