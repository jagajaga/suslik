// SPDX-License-Identifier: AGPL-3.0-only
// Run with Playwright available. A real URL only checks the page, never submits a switch.
import assert from 'node:assert/strict';
import { createRequire } from 'node:module';
import Fastify from 'fastify';
import { registerAiControl } from '../../src/ai-control.js';
const { chromium } = createRequire(import.meta.url)('playwright');
const live = process.env.AI_PAGE;
const app = Fastify();
process.env.SUSLIK_AI_CONTROL_SOCKET = '/test-only';
registerAiControl(app, {});
const tickets = live ? (await import('node:fs')).readFileSync(0, 'utf8').trim().split(/\s+/) : [];
const base = live || (await app.listen({ port: 0 })) + '/api/v1/connect/ai';
const browser = await chromium.launch({ executablePath: process.env.CHROME });
try {
  for (const width of [360, 412, 900]) {
    const page = await browser.newPage({ viewport: { width, height: 1000 }, colorScheme: width === 412 ? 'dark' : 'light' });
    const actions = [];
    let pairing = false;
    let selected = 'claude-key';
    let target;
    let rule = { order: [], enabled: false, limits: true, outages: false, paid: false };
    if (!live) await page.route('**/api/v1/connect/ai', async route => {
      if (route.request().method() === 'GET') return route.continue();
      const { action } = route.request().postDataJSON();
      actions.push(action);
      if (action === 'circle') rule = route.request().postDataJSON().circle;
      if (action === 'connect') pairing = true;
      if (action === 'use') target = route.request().postDataJSON().mode;
      const json = action === 'open' ? { ticket: 'y'.repeat(43) } :
        pairing ? { busy: 'connect', code: 'TEST-CODE' } :
          { ready: ['claude', 'claude-key', 'codex-key'], chat: 'claude-key', selected, circle: rule, ...(target ? { target, busy: 'use' } : {}) };
      await route.fulfill({ json });
    });
    const ticket = live ? tickets[[360, 412, 900].indexOf(width)] : 'x'.repeat(43);
    await page.goto(base + '#' + ticket);
    await page.waitForSelector('[data-testid=ai-choice-codex]', { timeout: 8000 });
    assert.equal(page.url(), base);
    const metrics = await page.evaluate(() => {
      const css = getComputedStyle(document.documentElement);
      return [css.zoom, css.transform, devicePixelRatio, document.body.scrollWidth];
    });
    assert.deepEqual(metrics, ['1', 'none', 1, width]);
    for (const el of await page.locator('[role=radio]').all()) {
      assert(await el.evaluate(e => {
        const r = e.getBoundingClientRect();
        return r.height >= 44 && e.scrollWidth <= e.clientWidth &&
          e.contains(document.elementFromPoint(r.x + r.width / 2, r.y + r.height / 2));
      }));
    }
    await page.screenshot({ path: 'ai-' + width + '.png', fullPage: true });
    await page.click('#edit-circle');
    await page.waitForSelector('#circle');
    await page.screenshot({ path: 'circle-' + width + '.png', fullPage: true });
    if (live) {
      await page.click('#close-circle');
    } else {
      const current = page.locator('#choices [aria-current] .option-tag');
      const pending = page.locator('#choices [aria-busy] .option-tag');
      assert.equal(await current.textContent(), 'In use');
      await page.check('#enabled');
      assert(await page.isDisabled('#save-circle'));
      await page.getByLabel('Add Claude', { exact: true }).click();
      await page.getByLabel('Move Claude up').click();
      assert(await page.isDisabled('#save-circle'));
      await page.check('#paid');
      await page.click('#save-circle');
      await page.waitForSelector('#options');
      assert.deepEqual(rule.order, ['claude', 'claude-key']);
      assert(rule.enabled && rule.paid);
      await page.click('[data-testid=ai-choice-claude]');
      await page.click('#continue');
      assert(await page.isVisible('#confirm'));
      selected = null;
      await page.click('#cancel');
      await page.waitForSelector('#options');
      assert.equal(await current.textContent(), 'Used for chats');
      await page.click('[data-testid=ai-choice-claude]');
      await page.click('#continue');
      await page.click('#switch');
      await page.waitForSelector('#options');
      assert.equal(await current.textContent(), 'Used for chats');
      assert.equal(await pending.textContent(), 'Switching…');
      assert.match(await page.textContent('#status'), /Switching to Claude.*close this page/);
      assert.equal(await page.locator('#options [role=radio]:disabled').count(), 4);
      assert(await page.isHidden('#edit-circle'));
      assert(await page.isHidden('#continue'));
      assert(await pending.evaluate(e => {
        const r = e.getBoundingClientRect();
        return r.left >= 0 && r.right <= innerWidth && r.bottom <= innerHeight &&
          e.contains(document.elementFromPoint(r.x + r.width / 2, r.y + r.height / 2));
      }));
      await page.locator('[data-testid=ai-choice-codex]').hover();
      assert.equal(await page.locator('[data-testid=ai-choice-codex]').evaluate(e => getComputedStyle(e).borderColor),
        await page.locator('[data-testid=ai-choice-codex-key]').evaluate(e => getComputedStyle(e).borderColor));
      await page.screenshot({ path: 'switching-' + width + '.png', fullPage: true });
      selected = 'claude';
      target = null;
      await page.waitForSelector('[data-testid=ai-choice-claude][aria-current]');
      assert.equal(await current.textContent(), 'In use');
      assert.equal(await page.locator('[aria-busy]').count(), 0);
      assert(await page.isVisible('#edit-circle'));
      assert(await page.isHidden('#continue'));
      await page.click('[data-testid=ai-choice-codex]');
      await page.click('#continue');
      await page.waitForSelector('#pair');
      assert.deepEqual(actions, ['open', 'status', 'circle', 'status', 'use', 'status', 'connect']);
      await page.context().grantPermissions(['clipboard-write', 'clipboard-read']);
      const copy = page.locator('#copy-code');
      assert(await copy.evaluate(e => {
        const r = e.getBoundingClientRect();
        return r.height >= 44 && e.contains(document.elementFromPoint(r.x + r.width / 2, r.y + r.height / 2));
      }));
      await page.screenshot({ path: 'copy-' + width + '.png', fullPage: true });
      await copy.click();
      await page.getByRole('button', { name: 'Copied' }).waitFor({ timeout: 2500 });
      assert.equal(await page.evaluate(() => navigator.clipboard.readText()), 'TEST-CODE');
      await page.waitForResponse(r => r.request().postDataJSON()?.action === 'status');
      assert.equal(await copy.innerText(), 'Copied');
    }
    console.log(width, 'ok');
    await page.close();
  }
} finally {
  await browser.close();
  await app.close();
}
