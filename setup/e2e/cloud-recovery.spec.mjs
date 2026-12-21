// SPDX-License-Identifier: AGPL-3.0-only
import { expect, test } from '@playwright/test';
import { mockAll, status } from './mock/providers.mjs';

async function checkButton(button) {
  await button.evaluate((el) => el.scrollIntoView({ block: 'center', behavior: 'instant' }));
  const hit = await button.evaluate((el) => {
    const box = el.getBoundingClientRect();
    const target = document.elementFromPoint(box.x + box.width / 2, box.y + box.height / 2);
    return {
      zoom: getComputedStyle(el).zoom, transform: getComputedStyle(el).transform, dpr: devicePixelRatio,
      inside: box.left >= 0 && box.right <= innerWidth && el.contains(target),
    };
  });
  expect(hit).toEqual({ zoom: '1', transform: 'none', dpr: test.info().project.use.deviceScaleFactor, inside: true });
}

for (const width of [390, 1440]) {
  test('cloud recovery keeps a server after an invalid Delete and a valid Resume at ' + width + 'px', async ({ page }, info) => {
    await page.setViewportSize({ width, height: 900 });
    const m = await mockAll(page, { statuses: [status(['running'])] });
    const id = (name) => page.getByTestId(name);
    const token = 'hz-example-token-0001';
    await m.open();
    await id('path-cloud').click();
    await id('ai-choice-anthropic-key').click();
    await id('ai-anthropic-key').fill('sk-ant-api03-' + 'A1b2C3d4'.repeat(5));
    await id('step-next').click();
    await id('owner-name').fill('Ada Example');
    await id('step-next').click();
    await id('provider-hetzner').click();
    await id('cloud-token').fill(token);
    const bill = id('cloud-billing');
    await expect(bill).toContainText('About €27.00/month (€23.80 server + €3.20 Storage Box)');
    await checkButton(id('cloud-create'));
    await expect(bill).toBeInViewport();
    await page.screenshot({ path: info.outputPath('billing.png') });
    await id('cloud-size').selectOption('m4');
    await expect(bill).toContainText('About €10.69/month');
    await id('cloud-region').selectOption('hel9');
    await expect(bill).toContainText('Samplela, FI · 4 GB');
    await expect(bill).toContainText('About €9.15/month');
    await id('backup-choice-none').click();
    await expect(bill).toContainText('€5.95/month for the server. No backups.');
    await id('cloud-create').click();
    await expect(id('server-address')).toHaveText(m.ip);
    page.on('dialog', (d) => d.accept());
    await page.evaluate(() => sessionStorage.clear());
    await page.reload();
    await id('cloud-delete').click();
    await expect(page.getByText('Paste the token first.')).toBeVisible();
    await id('cloud-token').fill(token);
    await id('cloud-resume').click();
    await expect(id('server-address')).toHaveText(m.ip);
    await page.reload();
    await id('cloud-token').fill(token);
    await id('cloud-delete').click();
    await expect(page.getByRole('heading', { name: 'Delete this server?' })).toBeVisible();
    await expect(id('cloud-delete-confirm')).toHaveText('Delete ' + m.created().name);
    await checkButton(id('cloud-delete-confirm'));
    await checkButton(id('cloud-resume'));
    await page.screenshot({ path: info.outputPath('confirm.png') });
    await id('cloud-resume').click();
    await expect(id('server-address')).toHaveText(m.ip);
    expect(m.requests('DELETE', '/v1/servers/' + m.serverId)).toHaveLength(0);
    expect(m.requests('POST', '/v1/servers')).toHaveLength(1);
  });
}
