// SPDX-License-Identifier: AGPL-3.0-only
// Run with Playwright available. Starts an isolated gateway with a fake worker.
// Set PROTON_PICKER_URL to also check the public shell of a deployed build.
import assert from 'node:assert/strict';
import Fastify from 'fastify';
import { chromium } from 'playwright';
import { registerProtonVault } from '../src/proton-vault.js';

const app = Fastify();
const ticket = 'x'.repeat(43);
let chosen;
const names = ['Travel', 'Personal & family', 'A very long vault name for work and professional accounts'];
const vaults = names.map((name, i) => ({ key: String(i).repeat(16), name }));
registerProtonVault(app, {
  enabled: true, limiter: { take: () => false },
  client: { call: async (method, path, body) => {
    assert.equal(method, 'POST');
    assert.equal(path, '/v1/connectors/proton-pass/vault');
    assert.equal(body.ticket, ticket);
    if (body.choice === 'cancel') return { state: 'cancelled' };
    if (body.choice) {
      chosen = body.choice;
      return { state: 'checking' };
    }
    return chosen ? { state: 'connected' } : { state: 'choose', vaults };
  } }
});

const url = await app.listen({ host: '127.0.0.1', port: 0 }) + '/api/v1/connect/proton/vault#' + ticket;
const browser = await chromium.launch();
try {
  for (const [width, height, colorScheme] of [[320, 568, 'light'], [390, 844, 'dark'], [1024, 800, 'light']]) {
    const page = await browser.newPage({ viewport: { width, height }, colorScheme, deviceScaleFactor: 2 });
    page.setDefaultTimeout(7500);
    const errors = [];
    page.on('pageerror', e => errors.push(e.message));
    const measure = async (target, view) => {
      await page.locator(target).scrollIntoViewIfNeeded();
      const m = await page.locator(target).evaluate(el => {
        const { x, y, width, height } = el.getBoundingClientRect();
        const hit = document.elementFromPoint(x + width / 2, y + height / 2);
        return { zoom: getComputedStyle(document.body).zoom, transform: getComputedStyle(el).transform,
          dpr: devicePixelRatio, hit: el.contains(hit), overflow: document.body.scrollWidth > innerWidth,
          clipped: [...document.querySelectorAll('h1, p, label, button, a')].some(n => n.scrollWidth > n.clientWidth + 1) };
      });
      console.log(width, view, m);
      assert.deepEqual(m, { zoom: '1', transform: 'none', dpr: 2, hit: true, overflow: false, clipped: false });
      if (process.env.SHOTS) await page.screenshot({path: process.env.SHOTS + '/' + view + width + '.png', fullPage: true});
    };
    chosen = null;
    await page.goto(url);
    await page.getByText('Choose a vault').waitFor();
    assert.equal(new URL(page.url()).hash, '');
    assert.equal(await page.locator('#confirm').isDisabled(), true);
    await page.getByText(names[1]).click();
    await measure('#confirm', 'choose');
    await page.locator('#confirm').click();
    await page.getByText('Vault connected').waitFor();
    assert.equal(chosen, vaults[1].key);
    await measure('#back', 'success');
    chosen = null;
    await page.goto('about:blank');
    await page.goto(url);
    await page.locator('#cancel').click();
    await page.getByText('Selection cancelled').waitFor();
    assert.equal(chosen, null);
    if (process.env.PROTON_PICKER_URL) {
      await page.goto(process.env.PROTON_PICKER_URL);
      await page.getByText('Selection expired').waitFor();
      await measure('#back', 'live');
    }
    assert.deepEqual(errors, []);
    await page.close();
  }
} finally {
  await browser.close();
  await app.close();
}
