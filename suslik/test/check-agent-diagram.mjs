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
const example = {
  field: 'drawing', title: 'Estimated floor plan', note: 'Based on the gallery. Room positions are approximate.',
  blocks: [
    { x: 0, y: 0, w: 60, h: 55, label: 'Living room', detail: 'Three windows face the street.' },
    { x: 60, y: 0, w: 40, h: 55, label: 'Kitchen', detail: 'The kitchen opens onto the living room.' },
    { x: 0, y: 55, w: 50, h: 45, label: 'Bedroom', detail: 'The window faces a courtyard.' },
    { x: 50, y: 55, w: 40, h: 45, label: 'Hall', detail: 'The hall leads to the bedroom.' },
    { x: 90, y: 55, w: 10, h: 10, label: 'Utility closet', detail: 'Possible storage.' },
  ],
};
const browser = await chromium.launch();
try {
  for (const [mode, blocks, ratio] of [
    ['square', example.blocks, 1],
    ['wide', example.blocks.slice(0, 2).map(b => ({ ...b, y: 30, h: 40 })), 2.5],
    ['tall', example.blocks.slice(0, 2).map(b => ({ ...b, x: 25, y: b.x, h: b.w, w: 40 })), 0.4],
    ['offset', [{ ...example.blocks[0], x: 10, y: 10, w: 70, h: 50 }, { ...example.blocks[1], x: 10, y: 60, h: 30 }], 70/80],
  ]) {
    attachDiagram(snapshot, 'item', fields, { ...example, blocks }, { publicOrigin: 'https://example.test' }, [{
      walls: [{ a: [0, 0], b: [2, 1], views: [1, 3] }, { a: [0, 0], b: [0, 1], views: [2, 3] }],
      cameras: [1, 2, 3].map(index => ({ index, x: index / 2, y: 0.6, dx: 0, dy: -1 })),
    }]);
    const { html } = linkedDiagram(agents, id, snapshot.diagrams.item.token);
    for (const width of [360, 600]) {
      const page = await browser.newPage({ viewport: { width, height: 900 }, deviceScaleFactor: width === 360 ? 2 : 1,
        colorScheme: width === 360 ? 'light' : 'dark' });
      await page.route(fields.drawing.url, route => route.fulfill({ contentType: 'text/html', body: html,
        headers: { 'Content-Security-Policy': LINK_CSP } }));
      await page.goto(fields.drawing.url);
      const layout = await page.locator('section').evaluate(s => {
        const r = s.getBoundingClientRect();
        return { w: r.width, h: r.height, zoom: getComputedStyle(s).zoom, transform: getComputedStyle(s).transform, dpr: devicePixelRatio };
      });
      assert.equal(layout.zoom, '1');
      assert.equal(layout.transform, 'none');
      assert.equal(layout.dpr, width === 360 ? 2 : 1);
      assert.ok(Math.abs(layout.w / layout.h - ratio) < 0.001);
      for (const [i, button] of (await page.locator('button').all()).entries()) {
        await button.scrollIntoViewIfNeeded();
        const bounds = await button.boundingBox();
        assert.ok(Math.abs(bounds.width / bounds.height - blocks[i].w / blocks[i].h) < 0.005);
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
      await page.locator('select').selectOption('2');
      assert.equal(await page.locator('path[data-camera]:not(.muted)').count(), 1);
      assert.equal(await page.locator('path[data-views]:not(.muted)').getAttribute('data-views'), '2 3');
      assert.ok(await page.locator('svg').evaluate(svg => {
        const r = svg.getBoundingClientRect();
        return r.left >= 0 && r.right <= innerWidth && r.width > r.height;
      }));
      if (process.env.SCREENSHOTS) await page.screenshot({ path: process.env.SCREENSHOTS + '/' + mode + '-' + width + '.png', fullPage: true });
      await page.close();
    }
  }
} finally { await browser.close(); }
