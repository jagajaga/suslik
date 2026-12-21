// SPDX-License-Identifier: AGPL-3.0-only
import { expect, test } from '@playwright/test';
import { mockAll } from './mock/providers.mjs';

for (const width of [390, 1440]) {
  for (const [provider, token, plan, smaller, other, endpoint, key] of [
    ['hetzner', 'hz-example-token-0001', 'xl16', 'l8', 'hel9', '/v1/servers', 'server_type'],
    ['digitalocean', 'dop_v1_example0001', 's-8vcpu-16gb', 's-2vcpu-4gb', 'ex2', '/v2/droplets', 'size'],
  ]) test(provider + ' recommends 16 GB and respects manual size at ' + width + 'px', async ({ page }, info) => {
    await page.setViewportSize({ width, height: 900 });
    const m = await mockAll(page);
    const id = (name) => page.getByTestId(name);
    await m.open();
    await id('path-cloud').click();
    await id('ai-choice-anthropic-key').click();
    await id('ai-anthropic-key').fill('sk-ant-api03-' + 'A1b2C3d4'.repeat(5));
    await id('step-next').click();
    await id('owner-name').fill('Ada Example');
    await id('step-next').click();
    await id('provider-' + provider).click();
    await id('cloud-token').fill(token);
    await page.evaluate(() => document.querySelector('[data-testid="cloud-check"]')?.click());
    const size = id('cloud-size');
    await expect(size).toHaveValue(plan);
    await expect(page.getByText('We recommend 16 GB', { exact: false })).toBeVisible();
    await size.evaluate((el) => el.scrollIntoView({ block: 'center', behavior: 'instant' }));
    expect(await size.evaluate((el) => {
      const b = el.getBoundingClientRect();
      return b.left >= 0 && b.right <= innerWidth && document.elementFromPoint(b.x + b.width / 2, b.y + b.height / 2) === el;
    })).toBe(true);
    await page.screenshot({ path: info.outputPath('size.png') });
    if (width === 390) {
      await size.selectOption(smaller);
      await id('cloud-region').selectOption(other);
      await expect(size).toHaveValue(smaller);
    }
    await id('backup-choice-none').click();
    await id('cloud-create').click();
    await expect.poll(() => m.requests('POST', endpoint).length).toBe(1);
    expect(JSON.parse(m.requests('POST', endpoint)[0].body)[key]).toBe(width === 390 ? smaller : plan);
  });
}
