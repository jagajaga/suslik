// SPDX-License-Identifier: AGPL-3.0-only
// The page's own defences in each engine: the CSP, the host's lockdown, and that the page still
// works (background drawn, gate started) after the lockdown froze the built-ins.
import { pathToFileURL } from 'node:url';
import { join } from 'node:path';
import { expect, test } from '@playwright/test';

const PAGE = 'suslik-setup.html';

function collectErrors(page) {
  const errors = [];
  page.on('pageerror', (e) => errors.push(String(e)));
  // The browser's own favicon request (not page code) is refused by img-src; that is the policy working.
  page.on('console', (m) => { if (m.type() === 'error' && !m.text().includes('favicon.ico')) errors.push(m.text()); });
  return errors;
}

test('csp blocks a direct request', async ({ page }) => {
  // The page's own fetch is neutered by the host; keep the browser's to test the policy itself.
  await page.addInitScript(() => { globalThis.unlockedRequest = globalThis.fetch.bind(globalThis); });
  await page.goto(PAGE);
  await expect(page.locator('html')).toHaveAttribute('data-gate', 'ready');
  const result = await page.evaluate(async () => {
    const violations = [];
    document.addEventListener('securitypolicyviolation', (e) => violations.push(e.violatedDirective || e.effectiveDirective));
    const outcome = await globalThis.unlockedRequest('https://example.com/').then(() => 'sent', () => 'blocked');
    await new Promise((r) => setTimeout(r, 200));
    return { outcome, violations };
  });
  expect(result.outcome).toBe('blocked');
  expect(result.violations.some((d) => d.startsWith('connect-src'))).toBe(true);
});

test('page code cannot reach the network itself', async ({ page }) => {
  await page.goto(PAGE);
  await expect(page.locator('html')).toHaveAttribute('data-gate', 'ready');
  const tries = await page.evaluate(() => {
    const attempt = (f) => { try { f(); return 'sent'; } catch { return 'blocked'; } };
    return [
      attempt(() => fetch('https://api.hetzner.cloud/v1/locations')),
      attempt(() => new XMLHttpRequest()),
      attempt(() => new WebSocket('wss://203-0-113-7.sslip.io/')),
      attempt(() => navigator.sendBeacon('https://203-0-113-7.sslip.io/', 'x')),
    ];
  });
  expect(tries).toEqual(['blocked', 'blocked', 'blocked', 'blocked']);
  // Nor can it put its own function in fetch's place: assignment and redefinition leave it as it is.
  const kept = await page.evaluate(() => {
    const original = globalThis.fetch;
    try { globalThis.fetch = () => 1; } catch { /* non-writable: strict code throws */ }
    try { Object.defineProperty(globalThis, 'fetch', { value: () => 2 }); } catch { /* non-configurable */ }
    return globalThis.fetch === original;
  });
  expect(kept).toBe(true);
});

test('the lockdown is complete and the page still renders after the freeze', async ({ page }) => {
  const errors = collectErrors(page);
  await page.emulateMedia({ reducedMotion: 'no-preference' });
  await page.goto(PAGE);
  await expect(page.locator('html')).toHaveAttribute('data-gate', 'ready');
  await expect(page.locator('html')).toHaveAttribute('data-lockdown-missed', '');
  await expect(page.getByTestId('path-cloud')).toBeVisible();
  const canvas = page.locator('canvas');
  await expect(canvas).toHaveCount(1);
  const size = await canvas.evaluate((c) => [c.width, c.height]);
  expect(size[0]).toBeGreaterThan(0);
  expect(size[1]).toBeGreaterThan(0);
  expect(errors).toEqual([]);
});

test('opened from disk the page loads and the gate starts', async ({ page }) => {
  const errors = collectErrors(page);
  await page.goto(pathToFileURL(join(import.meta.dirname, '..', 'dist', PAGE)).href);
  await expect(page.getByTestId('path-cloud')).toBeVisible();
  await expect(page.locator('html')).toHaveAttribute('data-gate', 'ready');
  expect(errors).toEqual([]);
});
