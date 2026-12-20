// SPDX-License-Identifier: AGPL-3.0-only
// Run with Playwright available on NODE_PATH. Use the same sandbox headers as a real link.
import assert from 'node:assert/strict';
import { createRequire } from 'node:module';
import { linkedDiagram, attachDiagram } from '../src/agent-diagram.js';
import { LINK_CSP } from '../src/widgets.js';

const { chromium } = createRequire(import.meta.url)('playwright');
const id = 'ag_00000000-0000-0000-0000-000000000000';
const fields = {};
const snapshot = { bundle: { agent: { id, fields: [{ key: 'drawing', type: 'link' }] }, items: [{ id: 'item', fields }] } };
const agents = { get: () => snapshot, bridge: { store: { chatById: () => ({ user_id: 1 }) } } };
attachDiagram(snapshot, 'item', fields, {
  field: 'drawing', title: 'Estimated floor plan', note: 'Based on the gallery. Room positions are approximate.',
  blocks: [
    { x: 0, y: 0, w: 60, h: 55, label: 'Living room', detail: 'Three windows face the street.' },
    { x: 60, y: 0, w: 40, h: 55, label: 'Kitchen', detail: 'The kitchen opens onto the living room.' },
    { x: 0, y: 55, w: 50, h: 45, label: 'Bedroom', detail: 'The window faces a courtyard.' },
    { x: 50, y: 55, w: 40, h: 45, label: 'Hall', detail: 'The hall leads to the bedroom.' },
    { x: 90, y: 55, w: 10, h: 10, label: 'Utility closet', detail: 'Possible storage.' },
  ],
}, { publicOrigin: 'https://example.test' });
const { html } = linkedDiagram(agents, id, snapshot.diagrams.item.token);
const browser = await chromium.launch();
try {
  for (const width of [360, 600]) {
    const page = await browser.newPage({ viewport: { width, height: 900 }, deviceScaleFactor: width === 360 ? 2 : 1,
      colorScheme: width === 360 ? 'light' : 'dark' });
    await page.route(fields.drawing.url, route => route.fulfill({ contentType: 'text/html', body: html,
      headers: { 'Content-Security-Policy': LINK_CSP } }));
    await page.goto(fields.drawing.url);
    for (const button of await page.locator('button').all()) {
      assert.ok(await button.evaluate(b => {
        const r = b.getBoundingClientRect();
        return b.contains(document.elementFromPoint(r.x + r.width / 2, r.y + r.height / 2)) &&
          b.scrollWidth <= b.clientWidth && b.scrollHeight <= b.clientHeight && document.body.scrollWidth <= innerWidth;
      }));
      await button.click();
      assert.equal(await button.getAttribute('aria-pressed'), 'true');
      assert.equal(await page.locator('article.active strong').textContent(), await button.getAttribute('aria-label'));
    }
    await page.locator('button').first().click();
    if (process.env.SCREENSHOTS) await page.screenshot({ path: process.env.SCREENSHOTS + '/' + width + '.png', fullPage: true });
    await page.close();
  }
} finally { await browser.close(); }
