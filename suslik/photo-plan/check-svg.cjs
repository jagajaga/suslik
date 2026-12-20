// SPDX-License-Identifier: AGPL-3.0-only
// node check-svg.cjs path/to/plan.svg with Playwright available on NODE_PATH.
const assert = require('node:assert/strict')
const { pathToFileURL } = require('node:url')
const { chromium } = require('playwright')

async function check () {
  const browser = await chromium.launch()
  try {
    for (const width of [360, 600]) {
      const page = await browser.newPage({ viewport: { width, height: 1100 } })
      await page.goto(pathToFileURL(process.argv[2]).href)
      const metrics = await page.evaluate(() => {
        const root = document.documentElement
        const rect = root.getBoundingClientRect()
        const style = getComputedStyle(root)
        const texts = [...document.querySelectorAll('text')].map(e => e.getBoundingClientRect())
        const clipped = texts.some(b => b.right > rect.right || b.left < 0 || b.top < 0 || b.bottom > rect.bottom)
        return [devicePixelRatio, style.zoom, style.transform, root.scrollWidth, clipped, texts.length]
      })
      assert.ok(metrics.pop() >= 4)
      assert.deepEqual(metrics, [1, '1', 'none', width, false])
      await page.close()
    }
  } finally {
    await browser.close()
  }
}
check().catch(error => { console.error(error); process.exitCode = 1 })
