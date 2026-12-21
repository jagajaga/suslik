// SPDX-License-Identifier: AGPL-3.0-only
// "Connect your services" (src/services-step.js) in a real browser, at a desktop and a phone width: every service row
// has its own Connect and Skip, there is no Skip-all control, Continue stays disabled until each row is decided, a
// skipped row can be undone, and the rows' buttons sit inside their row and the card, none over another.
//
// The step is not on the page's own path yet (main.js wires it), so it is mounted as the page mounts its steps: its
// modules bundled by the page's own bundler (build.mjs bundle(), with gate-host.js first), the page's own look.css and
// style.css, in a card on the page's stage. Only the gate is a stub: a key with "bad" in it is refused.
import { readFileSync, rmSync, writeFileSync } from 'node:fs';
import { join } from 'node:path';
import { expect, test } from '@playwright/test';
import { LOOK, bundle } from '../build.mjs';

const setupDir = join(import.meta.dirname, '..');
const HARNESS = '/services-harness.html';
const SERVICE_IDS = ['gmail', 'calendar', 'contacts', 'drive', 'maps', 'telegram', 'whatsapp', 'bot', 'slack', 'oura', 'garmin',
  'elevenlabs', 'flights', 'fireflies', 'obsidian', 'linkedin', 'logins', 'tailnet'];
const WIDTHS = [1280, 390];

function harnessHtml() {
  const entry = join(setupDir, 'src', `zz-bundle-${process.pid}.js`);
  writeFileSync(entry, [
    "import { renderServicesStep } from './services-step.js';",
    "import { card } from './ui.js';",
    "import { watchPaths } from './paths.js';",
    'watchPaths(document.body);',
    'const harnessView = renderServicesStep({',
    "  checkKey: (name, value) => Promise.resolve(value.includes('bad') ? 'bad' : 'ok'),",
    "  onContinue: () => { document.documentElement.dataset.continued = 'yes'; },",
    '});',
    "document.addEventListener('harness-server', (e) => harnessView.setServer(e.detail));",
    "document.querySelector('main.page').append(card('Connect your services', [harnessView.element]));",
    "document.documentElement.dataset.harness = 'ready';",
    `export const zzHarness${process.pid} = 1;`,
    '',
  ].join('\n'));
  let script;
  try {
    script = bundle(entry);
  } finally {
    rmSync(entry, { force: true });
  }
  const style = readFileSync(join(setupDir, LOOK), 'utf8') + readFileSync(join(setupDir, 'style.css'), 'utf8');
  return `<!doctype html><html lang="en" class="light liquid"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1"><meta name="color-scheme" content="light">
<title>Connect your services</title><style>${style}</style></head>
<body><div class="stage"><main class="page"></main></div><script type="module">${script}</script></body></html>`;
}

let html;
test.beforeAll(() => { html = harnessHtml(); });

async function open(page, width) {
  await page.setViewportSize({ width, height: 900 });
  await page.route('**' + HARNESS, (route) => route.fulfill({ contentType: 'text/html', body: html }));
  await page.goto(HARNESS);
  await expect(page.locator('html')).toHaveAttribute('data-harness', 'ready');
}

const row = (page, id) => page.getByTestId('service-' + id);

for (const width of WIDTHS) {
  test(`every row has its own Connect and Skip, inside its row and the card; no Skip-all (${width}px)`, async ({ page }) => {
    test.slow(); // every service row: WebKit on the shared box took over 2 minutes
    await open(page, width);
    const rows = page.locator('.service-row');
    await expect(rows).toHaveCount(SERVICE_IDS.length);
    await expect(row(page, 'deepseek')).toHaveCount(0);
    await expect(page.locator('body')).not.toContainText('DeepSeek');
    const cardBox = await page.locator('.card').boundingBox();
    for (const id of SERVICE_IDS) {
      const r = row(page, id);
      const connect = r.getByTestId(`service-${id}-connect`);
      const skip = r.getByTestId(`service-${id}-skip`);
      await expect(connect).toBeVisible();
      await expect(connect).toHaveText('Connect');
      await expect(skip).toBeVisible();
      await expect(skip).toHaveText('Skip');
      const [rb, cb, sb] = [await r.boundingBox(), await connect.boundingBox(), await skip.boundingBox()];
      for (const [what, b] of [['Connect', cb], ['Skip', sb]]) {
        expect(b.x, `${id} ${what} left`).toBeGreaterThanOrEqual(rb.x - 0.5);
        expect(b.x + b.width, `${id} ${what} right`).toBeLessThanOrEqual(rb.x + rb.width + 0.5);
        expect(b.x + b.width, `${id} ${what} inside the card`).toBeLessThanOrEqual(cardBox.x + cardBox.width + 0.5);
      }
      const apart = cb.x + cb.width <= sb.x || sb.x + sb.width <= cb.x || cb.y + cb.height <= sb.y || sb.y + sb.height <= cb.y;
      expect(apart, `${id}: Connect and Skip do not overlap`).toBe(true);
    }
    // one Skip per service, and nothing that skips them all
    await expect(page.getByRole('button', { name: /^Skip/ })).toHaveCount(SERVICE_IDS.length);
    await expect(page.getByText(/skip all|skip everything/i)).toHaveCount(0);
    await expect(page.getByRole('button', { name: /^all$|skip.*all/i })).toHaveCount(0);
    expect(await page.evaluate(() => document.documentElement.scrollWidth <= window.innerWidth), 'no sideways scroll').toBe(true);
    await page.screenshot({ path: test.info().outputPath(`services-${width}.png`), fullPage: true });
  });

  test(`Continue waits for every row; a skipped row can be undone (${width}px)`, async ({ page }) => {
    test.slow(); // every service row: WebKit on the shared box took over 2 minutes
    await open(page, width);
    const next = page.getByTestId('services-continue');
    await expect(next).toBeDisabled();
    await expect(page.getByTestId('services-summary')).toHaveText(`0 of ${SERVICE_IDS.length} decided. ${SERVICE_IDS.length} left.`);
    for (const id of SERVICE_IDS) {
      await expect(next, `disabled before ${id} is decided`).toBeDisabled();
      await row(page, id).getByTestId(`service-${id}-skip`).click();
      await expect(row(page, id).getByTestId(`service-${id}-state`)).toHaveText('Skipped');
      await expect(row(page, id).getByTestId(`service-${id}-skip`)).toHaveAttribute('aria-pressed', 'true');
    }
    await expect(next).toBeEnabled();
    await expect(page.getByTestId('services-hint')).toBeHidden();
    // undo one: it is to decide again, and Continue waits for it
    await row(page, 'slack').getByTestId('service-slack-undo').click();
    await expect(row(page, 'slack').getByTestId('service-slack-state')).toHaveText('To decide');
    await expect(row(page, 'slack').getByTestId('service-slack-connect')).toBeVisible();
    await expect(row(page, 'slack').getByTestId('service-slack-skip')).toBeVisible();
    await expect(next).toBeDisabled();
    await expect(page.getByTestId('services-hint')).toHaveText('Connect or skip each service to go on. Left: Slack.');
    await row(page, 'slack').getByTestId('service-slack-connect').click();
    await expect(row(page, 'slack').getByTestId('service-slack-state')).toHaveText('Finish in the app');
    await expect(row(page, 'slack')).toContainText('Settings ▸ Connections ▸ Slack');
    await expect(next).toBeEnabled();
    await next.click();
    await expect(page.locator('html')).toHaveAttribute('data-continued', 'yes');
  });
}

test('a key is checked: refused says so and stays to do; taken is Connected', async ({ page }) => {
  await open(page, 1280);
  const r = row(page, 'elevenlabs');
  await r.getByTestId('service-elevenlabs-connect').click();
  const input = r.getByTestId('more-key-elevenlabs-api-key');
  await input.fill('sk_bad_key');
  await expect(r).toContainText('was not accepted');
  await expect(r.getByTestId('service-elevenlabs-state')).toHaveText('Connecting');
  await input.fill('sk_good_key');
  await expect(r.getByTestId('service-elevenlabs-state')).toHaveText('Connected');
  await expect(r).not.toContainText('was not accepted');
});

test('Google: the client once for the group, the redirect address and "Sign in with Google" once the server gives them', async ({ page }) => {
  await open(page, 1280);
  await row(page, 'gmail').getByTestId('service-gmail-connect').click();
  await row(page, 'calendar').getByTestId('service-calendar-connect').click();
  await expect(page.getByTestId('more-key-google-oauth-client-id')).toHaveCount(1);
  await page.getByTestId('more-key-google-oauth-client-id').fill('1234-abcdef.apps.googleusercontent.com');
  await page.getByTestId('more-key-google-oauth-client-secret').fill('GOCSPX-secret');
  await expect(row(page, 'gmail').getByTestId('service-gmail-state')).toHaveText('Finish in the app');
  await expect(page.getByTestId('service-google-redirect')).toContainText('shows here once it is up');
  await page.evaluate(() => document.dispatchEvent(new CustomEvent('harness-server', { detail: { host: 'k7m2qx-203-0-113-7.sslip.io' } })));
  await expect(page.getByTestId('service-google-redirect-uri')).toHaveText('https://k7m2qx-203-0-113-7.sslip.io/api/v1/connect/google/callback');
  const link = 'https://k7m2qx-203-0-113-7.sslip.io/api/v1/connect/google/from-setup?t=' + 'C'.repeat(43);
  await page.evaluate((google) => document.dispatchEvent(new CustomEvent('harness-server', { detail: { connectLinks: { google } } })), link);
  const signin = page.getByTestId('service-google-signin').getByRole('link', { name: 'Sign in with Google' });
  await expect(signin).toHaveAttribute('href', link + '&parts=gmail,calendar');
  await expect(signin).toHaveAttribute('target', '_blank');
  await page.screenshot({ path: test.info().outputPath('services-google.png'), fullPage: true });
});

for (const width of [390, 1440]) {
  test(`one Google sign-in for all four services at ${width}px`, async ({ page }) => {
    await open(page, width);
    const all = page.getByTestId('service-google-all');
    await all.scrollIntoViewIfNeeded();
    expect(await all.evaluate((el) => {
      const r = el.getBoundingClientRect();
      return r.left >= 0 && r.right <= innerWidth && el.contains(document.elementFromPoint(r.x + r.width / 2, r.y + r.height / 2));
    })).toBe(true);
    await all.click();
    for (const id of ['gmail', 'calendar', 'contacts', 'drive']) {
      await expect(page.getByTestId('service-' + id + '-connect')).toHaveAttribute('aria-pressed', 'true');
    }
    await expect(page.getByTestId('service-maps-connect')).toHaveAttribute('aria-pressed', 'false');
    await page.getByTestId('more-key-google-oauth-client-id').fill('1234-abcdef.apps.googleusercontent.com');
    await page.getByTestId('more-key-google-oauth-client-secret').fill('GOCSPX-test');
    const link = 'https://k7m2qx-203-0-113-7.sslip.io/api/v1/connect/google/from-setup?t=' + 'C'.repeat(43);
    await page.evaluate((google) => document.dispatchEvent(new CustomEvent('harness-server', { detail: { connectLinks: { google } } })), link);
    const signin = page.getByTestId('service-google-signin').getByRole('link');
    await expect(signin).toHaveAttribute('href', link);
    await page.getByTestId('service-drive-skip').click();
    await expect(signin).toHaveAttribute('href', link + '&parts=gmail,calendar,contacts');
  });
}
