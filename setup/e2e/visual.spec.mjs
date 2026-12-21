// SPDX-License-Identifier: AGPL-3.0-only
// The page's pixels at 360, 768, 1280 and 1920 px wide. Every state is screenshotted screen by screen, as a
// person scrolling sees it (normal and contrast-stretched 8x around the floor colour; <state>-<width>-s01.png, -s02, ...,
// or <state>-<width>.png for a page of one screen) into test-results/visual/ for a person to look at, and checked for what a person would otherwise have to catch: banding in the background,
// clipped glyphs, a card built by hand, and long strings that run off a phone screen.
// The background runs with motion and WebGL (software GL in headless Chromium), as users see it.
import { mkdirSync, writeFileSync } from 'node:fs';
import { join } from 'node:path';
import { expect, test } from '@playwright/test';
import { doneStatus, mockAll, mockKeyChecks, status } from './mock/providers.mjs';
import { bareBlocks, decodePng, edgeSharpness, encodePng, meanFlatRun, medianFlatRun, stairs, stretch } from './lib/pixels.mjs';
import { nextScreenTop, screenName, tallViewportProblem, unpaintedControls } from './lib/screens.mjs';

const PAGE = 'suslik-setup.html';
// SETUP_VISUAL_WIDTHS: other widths for a person's look (e.g. "375 768 1280 1920"); CI takes these.
const WIDTHS = process.env.SETUP_VISUAL_WIDTHS ? process.env.SETUP_VISUAL_WIDTHS.trim().split(/\s+/).map(Number) : [360, 768, 1280, 1920];
const viewport = (width) => ({ width, height: width < 400 ? 780 : 900 });
const OUT = join(import.meta.dirname, 'test-results', 'visual');

// The longest strings the page shows: a server address and a log line far wider than a phone.
const IP = '198.51.100.255';
const SERVER_URL = 'https://198-51-100-255.sslip.io';
const LONG_LOG_LINE = 'E: ' + 'dpkg: error processing package example-very-long-package-name-0001 (--configure): '.repeat(4).slice(0, 297);
const FAILED = status(['done', 'done', 'done', 'done', 'failed'], {
  failed: { step: 'install', message: 'The installer stopped.', log_tail: 'Setting up example (1.0) ...\n' + LONG_LOG_LINE + '\nexample: exit status 1' },
});

const REFUSED = { step: 'install', message: 'Anthropic did not accept this API key. Copy it again, all of it, or make a new one, and enter it again.', log_tail: 'checking the Anthropic API key: HTTP 401', retry: 'answers' };

test.use({
  // Motion on where the pixels are checked (Chromium); Firefox only checks layout here, and its
  // software GL makes every step seconds slow with the background moving (see playwright.config).
  contextOptions: async ({ browserName }, use) => {
    await use({ reducedMotion: browserName === 'chromium' ? 'no-preference' : 'reduce' });
  },
  // WebGL on a machine without a GPU: SwiftShader, as on CI.
  launchOptions: [async ({ browserName }, use) => {
    await use(browserName === 'chromium' ? { args: ['--use-gl=angle', '--use-angle=swiftshader', '--enable-unsafe-swiftshader', '--ignore-gpu-blocklist'] } : {});
  }, { scope: 'worker' }],
});

// With mocks, the page is served from the origin the mocked server accepts (contract §3), as a
// release is; without, from the test server.
async function ready(page, mocks) {
  // without the other mocks, the key checks still answer here: nothing reaches a real service
  if (!mocks) await mockKeyChecks(page);
  await (mocks ? mocks.open() : page.goto(PAGE));
  await expect(page.locator('html')).toHaveAttribute('data-gate', 'ready');
}

// The live background holds still while a test drives the page to a state, and moves again for
// the pictures. At 1920 px software GL draws ~5 Mpx 30 times a second; under CI load a click then
// sat 20 s in the renderer, the page's 15 s request timeout fired on the mocked token check ("The
// provider answered 0."), and the test waited out its 2 minutes for a form that never came
// (main, 2026-12-01). Held, the page runs as in a background tab, which it supports (flow.spec);
// the pictures still show the background moving, as users see it.
async function holdMotion(page) {
  await page.addInitScript(() => {
    const raf = window.requestAnimationFrame.bind(window);
    let held = [];
    window.requestAnimationFrame = (cb) => {
      if (held === null) return raf(cb);
      held.push(cb);
      return 0;
    };
    // endless CSS animations (look.css's drift under the glass) are held with the frames, and played again on release
    const paused = new Set();
    // the page's timers, held for shoot()'s pictures only: the install's progress ticks on (a counter, a new step
    // and its spinner every few seconds), and every screen must show the same moment of the page
    const timeout = window.setTimeout.bind(window), interval = window.setInterval.bind(window);
    let timersHeld = false;
    const late = [];
    window.setTimeout = (cb, ms, ...args) => (typeof cb !== 'function' ? timeout(cb, ms, ...args)
      : timeout(() => (timersHeld ? late.push(() => cb(...args)) : cb(...args)), ms));
    window.setInterval = (cb, ms, ...args) => (typeof cb !== 'function' ? interval(cb, ms, ...args)
      : interval(() => { if (!timersHeld) cb(...args); }, ms));
    window.__releaseMotion = () => new Promise((resolve) => {
      const queued = held ?? [];
      held = null;
      timersHeld = false;
      for (const cb of late.splice(0)) timeout(cb, 0);
      for (const a of paused) a.play();
      paused.clear();
      for (const cb of queued) raf(cb);
      raf(() => raf(() => resolve()));
    });
    // still again after the background moved (shoot(): every screen shows the same live frame, at no GPU cost)
    window.__holdMotionAgain = (timers = false) => new Promise((resolve) => {
      held = held ?? [];
      timersHeld ||= timers;
      for (const a of document.getAnimations()) {
        if (a.effect?.getComputedTiming().iterations === Infinity && a.playState === 'running') { a.pause(); paused.add(a); }
      }
      raf(() => raf(() => resolve()));
    });
  });
}

async function releaseMotion(page) {
  await page.evaluate(() => window.__releaseMotion?.());
}

// A few frames of motion, then still again: the state's pictures show a live frame of the background, and neither the
// checks nor the pictures wait behind frames of software GL piled up while it ran free (at 1920 px the first two
// pictures waited 33 s for them, 14 Dec 2026).
async function stepMotion(page) {
  await page.evaluate(async () => {
    await window.__releaseMotion?.();
    await window.__holdMotionAgain?.();
  });
}

// Step 1 with an Anthropic key, then step 2 with a name (steps.js). fillAi stops on step 2;
// answered goes on with step 2's button.
async function think(page) {
  await page.getByTestId('ai-choice-anthropic-key').click();
  await page.getByTestId('ai-anthropic-key').fill('sk-ant-api03-' + 'A1b2C3d4'.repeat(5));
}
async function fillAi(page) {
  await think(page);
  await page.getByTestId('step-next').click();
  await page.getByTestId('owner-name').fill('Ada Example');
}
async function answered(page, next = 'step-next') {
  await fillAi(page);
  await page.getByTestId(next).click();
  // the Linux path's Backups step: its default, Later in the app
  if (next === 'linux-continue') await page.getByTestId('linux-backups-continue').click();
}

const BACKUP_KEY = 'K7M2 QX9P A1B2 C3D4 E5F6 G7H8 J9K2 L3M4';
const GOOGLE_LINK = SERVER_URL + '/api/v1/connect/google/from-setup?t=' + 'A'.repeat(43);

// Check token: the page checks a typed token by itself once typing stops (20 characters or more), and the button goes
// with that check; a button already gone is no failure (the region showing is what the callers wait for). The click is
// the button's own, in the page, with no time limit: it runs as soon as the page's main thread takes it, on the button if
// it is there and on nothing if it is not. A limit on a busy box is a race: WebKit took 3 to 7 s for a pointer click
// (CI, 13 Dec), and the 1 s then allowed for this click ran out before the page took it, the click was dropped with its
// error, and a short token (DigitalOcean's) was never checked (#127, 14 Dec: no region after 20 s). Nothing is left
// waiting that could click the button later, when a test comes back to this step.
async function checkToken(page) {
  await page.evaluate(() => document.querySelector('[data-testid="cloud-check"]')?.click());
}

async function cloudCard(page) {
  await ready(page, await mockAll(page, { ip: IP }));
  await page.getByTestId('path-cloud').click();
  await answered(page);
  await page.getByTestId('provider-hetzner').click();
  await page.getByTestId('cloud-token').fill('hz-example-token-0001');
  await checkToken(page);
  await expect(page.getByTestId('cloud-region')).toBeVisible();
}

const BACKUP_ON = { state: 'on', where: 'a Hetzner Storage Box', first: 'ok', message: null,
  media: 'Photos and files from your chats are kept in the same Storage Box, encrypted.' };

// Connect or Skip on a service row, pressed in the page, and the row saying so. A pointer click waits for the page to
// hold still: WebKit on a busy CI box took 5 to 7 s to get there, the install card above had grown meanwhile, the
// press landed beside the button and nothing was decided (CI, 13 Dec). These states picture the rows, not the pointer
// (flow.spec.mjs and services.spec.mjs click them for real).
async function decideService(page, testid) {
  const b = page.getByTestId(testid);
  await b.evaluate((el) => { el.closest('details').open = true; });
  await b.evaluate((el) => el.click());
  await expect(b).toHaveAttribute('aria-pressed', 'true');
}

async function created(page, statuses) {
  await ready(page, await mockAll(page, { ip: IP, statuses }));
  await page.getByTestId('path-cloud').click();
  await answered(page);
  await page.getByTestId('provider-hetzner').click();
  await page.getByTestId('cloud-token').fill('hz-example-token-0001');
  await checkToken(page);
  await page.getByTestId('cloud-create').click();
  await expect(page.getByTestId('server-address')).toHaveText(IP);
}

// Each state, reached the way a user reaches it.
const STATES = {
  hero: ready,
  // Step 1 with a key pasted: where to get it, click by click, and the check of what was pasted.
  'step-key': async (page) => {
    await ready(page);
    await page.getByTestId('path-cloud').click();
    await think(page);
    await expect(page.getByText('Looks like an Anthropic key.')).toBeVisible();
  },
  'step-you': async (page) => {
    await ready(page);
    await page.getByTestId('path-cloud').click();
    await fillAi(page);
    await expect(page.getByTestId('step-next')).toBeEnabled();
  },
  'step-server': async (page) => {
    await ready(page);
    await page.getByTestId('path-cloud').click();
    await answered(page);
    await expect(page.getByTestId('provider-hetzner')).toBeVisible();
  },
  cloud: async (page) => {
    await cloudCard(page);
  },
  // Step 1 as it opens: the subscription picked, its caveat under the choices.
  ai: async (page) => {
    await ready(page);
    await page.getByTestId('path-linux').click();
    await expect(page.getByText('Subscription sign-in is not an officially supported way')).toBeVisible();
  },
  // The memory import's cap: dollars on an API key (with a monthly limit), a share of the week on a subscription.
  importkey: async (page) => {
    await ready(page);
    await page.getByTestId('path-linux').click();
    await think(page);
    await page.getByTestId('ai-monthly-limit').fill('50');
    await page.getByTestId('step-next').click();
    await page.getByTestId('owner-name').fill('Ada Example');
    await page.getByTestId('ai-import-box').locator('summary').click();
    await page.getByTestId('ai-import-period').selectOption('month');
    await page.getByTestId('ai-import-usd').fill('40');
    await expect(page.getByTestId('ai-import-note')).toContainText('$40 a month');
  },
  importsub: async (page) => {
    await ready(page);
    await page.getByTestId('path-linux').click();
    await page.getByTestId('ai-choice-claude-subscription').click();
    await page.getByTestId('step-next').click();
    await page.getByTestId('ai-import-box').locator('summary').click();
    await page.getByTestId('ai-import-share-20').waitFor();
    await expect(page.getByTestId('ai-import-share-20')).toHaveAttribute('aria-pressed', 'true');
  },
  progress: async (page) => {
    await created(page, [FAILED]);
    await expect(page.getByTestId('failure-log')).toBeVisible({ timeout: 30_000 });
  },
  // A server that never answered, 20 minutes on: the panel names the wait and shows the page's log.
  silent: async (page) => {
    // a faked clock drives the live background too: one still frame keeps this state as light as
    // the others (CI runs two visual pages at a time)
    await page.emulateMedia({ reducedMotion: 'reduce' });
    await page.clock.install();
    await created(page, ['abort']);
    await expect(page.getByTestId('progress-step-waiting')).toBeVisible();
    // the installed clock runs on: a poll or two go unanswered, then the rest of the 20 minutes
    await page.waitForTimeout(6000);
    await page.clock.fastForward('21:00');
    await expect(page.getByTestId('failure-log')).toBeVisible({ timeout: 30_000 });
  },
  // A server whose setup stopped before it could answer: the provider says it is off.
  'switched-off': async (page) => {
    // one still frame of the background, as for silent: the provider polls keep the page busy until it stops
    await page.emulateMedia({ reducedMotion: 'reduce' });
    await ready(page, await mockAll(page, { ip: IP, statuses: ['abort'], offAfter: 0 }));
    await page.getByTestId('path-cloud').click();
    await answered(page);
    await page.getByTestId('provider-hetzner').click();
    await page.getByTestId('cloud-token').fill('hz-example-token-0001');
    await checkToken(page);
    await page.getByTestId('cloud-create').click();
    await expect(page.getByTestId('failure')).toHaveAttribute('data-kind', 'stopped', { timeout: 30_000 });
  },
  // No answer yet after 5 minutes: the likely causes, before any failure.
  late: async (page) => {
    await page.emulateMedia({ reducedMotion: 'reduce' });
    await page.clock.install();
    await created(page, ['abort']);
    await expect(page.getByTestId('progress-step-waiting')).toBeVisible();
    await page.waitForTimeout(6000);
    await page.clock.fastForward('05:10');
    await expect(page.getByTestId('progress-late')).toBeVisible({ timeout: 30_000 });
  },
  // Backups chosen off: the "First backup" row is skipped (a dash), not ticked; the last step still runs.
  'progress-no-backups': async (page) => {
    await created(page, [status(['done', 'done', 'done', 'done', 'done', 'done', 'done', 'done', 'running'], { backup: { state: 'off' } })]);
    await expect(page.getByTestId('progress-step-backups')).toHaveAttribute('data-state', 'skipped', { timeout: 30_000 });
  },
  // The server never reached the AI's provider to check the key: the done screen says so, with what to do.
  'done-unchecked': async (page) => {
    await created(page, [status(['running']), doneStatus(SERVER_URL, {}, { key_unchecked: 'OpenAI', features_off: ['ELEVENLABS_API_KEY', 'WHATSAPP_DECRYPTION_KEY'] })]);
    await expect(page.getByTestId('done-key-unchecked')).toBeVisible({ timeout: 60_000 });
  },
  done: async (page) => {
    await created(page, [status(['running']), doneStatus(SERVER_URL)]);
    await expect(page.getByTestId('done')).toBeVisible({ timeout: 60_000 });
  },
  // Claude's subscription: step 1 with its optional OpenAI key open, and the done screen of that path.
  'step-sub': async (page) => {
    await ready(page);
    await page.getByTestId('path-cloud').click();
    await page.getByTestId('ai-openai-optional').locator('summary').click();
    await expect(page.getByTestId('ai-openai-key')).toBeVisible();
  },
  'done-sub': async (page) => {
    await ready(page, await mockAll(page, { ip: IP, statuses: [status(['running']), doneStatus(SERVER_URL)] }));
    await page.getByTestId('path-cloud').click();
    await page.getByTestId('step-next').click();
    await page.getByTestId('owner-name').fill('Ada Example');
    await page.getByTestId('step-next').click();
    await page.getByTestId('provider-hetzner').click();
    await page.getByTestId('cloud-token').fill('hz-example-token-0001');
    await checkToken(page);
    await expect(page.getByTestId('signin-early')).toHaveCount(0);
    await page.getByTestId('cloud-create').click();
    await expect(page.getByTestId('done')).toBeVisible({ timeout: 60_000 });
  },
  // A key the provider refused on a cloud server: the failure, then the key asked for again above the progress.
  refused: async (page) => {
    await created(page, [status(['done', 'done', 'done', 'done', 'failed'], { failed: REFUSED })]);
    await expect(page.getByTestId('failure-change')).toBeVisible({ timeout: 30_000 });
  },
  'refused-again': async (page) => {
    await created(page, [status(['done', 'done', 'done', 'done', 'failed'], { failed: REFUSED })]);
    await page.getByTestId('failure-change').click({ timeout: 30_000 });
    await expect(page.getByTestId('answers-again')).toBeVisible();
  },
  // A server deleted from the failure panel: nothing spins, Start again.
  deleted: async (page) => {
    await created(page, [FAILED]);
    await page.getByTestId('failure-delete-server').click({ timeout: 30_000 });
    await page.getByRole('button', { name: /^Delete suslik-/ }).click();
    await expect(page.getByTestId('progress-start-again')).toBeVisible();
  },
  // Connect your services, under the install: as it opens, and part way (a key checked, Google's client typed, a
  // WhatsApp key with a mistake, some skipped); then the server waiting on it.
  services: async (page) => {
    await created(page, [status(['done', 'done', 'done', 'done', 'done', 'done', 'done', 'done', 'running'], { action: { kind: 'keys', late: true } })]);
    await expect(page.getByTestId('services-card')).toBeVisible();
  },
  'services-open': async (page) => {
    await created(page, [status(['done', 'done', 'done', 'done', 'done', 'done', 'done', 'done', 'running'], { action: { kind: 'keys', late: true } })]);
    await decideService(page, 'service-gmail-connect');
    await page.getByTestId('more-key-google-oauth-client-id').fill('123-example.apps.googleusercontent.com');
    await decideService(page, 'service-whatsapp-connect');
    await page.getByTestId('more-key-whatsapp-decryption-key').fill('1234 5678');
    await decideService(page, 'service-elevenlabs-connect');
    await page.getByTestId('more-key-elevenlabs-api-key').fill('sk_' + 'e1e7'.repeat(10));
    await decideService(page, 'service-oura-skip');
    await decideService(page, 'service-garmin-skip');
    await expect(page.getByTestId('service-elevenlabs-state')).toHaveText(/connected/i, { timeout: 15_000 });
    await expect(page.getByText('That is not a 64-character key (0-9, a-f).')).toBeVisible();
  },
  'services-late': async (page) => {
    await created(page, [status(['done', 'done', 'done', 'done', 'done', 'done', 'done', 'done', 'running'], { action: { kind: 'keys', late: true } })]);
    await expect(page.getByTestId('services-continue')).toBeVisible({ timeout: 30_000 });
  },
  // a module the apps cannot add yet (its guide), and Fireflies with its key, connected
  'services-guide': async (page) => {
    await created(page, [status(['done', 'done', 'done', 'done', 'done', 'done', 'done', 'done', 'running'], { action: { kind: 'keys', late: true } })]);
    await decideService(page, 'service-obsidian-connect');
    await decideService(page, 'service-fireflies-connect');
    await page.getByTestId('more-key-fireflies-api-key').fill('ff-' + 'a1b2'.repeat(8));
    await expect(page.getByTestId('service-obsidian').getByRole('link', { name: 'Open its guide' })).toBeVisible();
    await expect(page.getByTestId('service-fireflies-state')).toHaveText(/finish in the app/i, { timeout: 15_000 });
    await page.getByTestId('service-obsidian').scrollIntoViewIfNeeded();
  },
  // the server stopped waiting for the services step: what did not reach it, and how to finish each
  'done-services': async (page) => {
    await created(page, [status(['running']), doneStatus(SERVER_URL, {}, { late_keys: 'missed' })]);
    await expect(page.getByTestId('done-services-left')).toBeVisible({ timeout: 60_000 });
  },
  'done-off': async (page) => {
    await ready(page, await mockAll(page, { ip: IP, statuses: [status(['running']), doneStatus(SERVER_URL, {}, {
      features_off: ['ELEVENLABS_API_KEY', 'GOOGLE_OAUTH_CLIENT_ID', 'GOOGLE_OAUTH_CLIENT_SECRET', 'SERPAPI_KEY',
        'TRAVELPAYOUTS_TOKEN', 'WHATSAPP_DECRYPTION_KEY', 'TG_API_ID', 'TG_API_HASH'] })] }));
    await page.getByTestId('path-cloud').click();
    await answered(page);
    await page.getByTestId('provider-hetzner').click();
    await page.getByTestId('cloud-token').fill('hz-example-token-0001');
    await checkToken(page);
    await page.getByTestId('backup-choice-none').click();
    await page.getByTestId('cloud-create').click();
    await expect(page.getByTestId('done-features-off')).toBeVisible({ timeout: 60_000 });
  },
  // Where backups go: the Hetzner card's Storage Box, the Linux step's choices with another S3 service and a mistake,
  // and the done screen's line (three states: the job runs near its time limit on the shared CI machine).
  'backups-hetzner': async (page) => {
    await cloudCard(page);
    await expect(page.getByTestId('backup-choice-storagebox')).toHaveAttribute('aria-pressed', 'true');
    await expect(page.getByTestId('cloud-create')).toBeEnabled();
  },
  'backups-other': async (page) => {
    await ready(page);
    await page.getByTestId('path-linux').click();
    await fillAi(page);
    await page.getByTestId('linux-continue').click();
    await page.getByTestId('backup-choice-s3').click();
    await page.getByTestId('backup-endpoint').fill('http://s3.example.net');
    await page.getByTestId('backup-access-key').click();
    await expect(page.getByText('That is not an S3 address')).toBeVisible();
  },
  // The done screen in full: the backup key to save, and Google to sign in to.
  'done-key': async (page) => {
    await created(page, [status(['running']), doneStatus(SERVER_URL, { backup: BACKUP_ON }, { backup: BACKUP_ON, backup_key: BACKUP_KEY })]);
    await expect(page.getByTestId('done-saved')).toBeVisible({ timeout: 60_000 });
  },
  'done-google': async (page) => {
    // the server finishes once Gmail is chosen and its client typed: a slow browser still at it when a fixed next poll
    // said done found the services step gone (CI, 13 Dec)
    let typed = false;
    await created(page, () => (typed ? doneStatus(SERVER_URL, {}, { connect_links: { google: GOOGLE_LINK } }) : status(['done', 'done', 'done', 'done', 'done', 'done', 'done', 'done', 'running'], { action: { kind: 'keys', late: true } })));
    await decideService(page, 'service-gmail-connect');
    await page.getByTestId('more-key-google-oauth-client-id').fill('123-example.apps.googleusercontent.com');
    await page.getByTestId('more-key-google-oauth-client-secret').fill('GOCSPX-' + 'x'.repeat(28));
    await page.getByTestId('services-continue').click();
    typed = true;
    await expect(page.getByTestId('done-google-link')).toBeVisible({ timeout: 60_000 });
  },
  'done-backup': async (page) => {
    await created(page, [status(['running']), doneStatus(SERVER_URL, { backup: BACKUP_ON }, { backup: BACKUP_ON })]);
    await expect(page.getByTestId('done-backup')).toBeVisible({ timeout: 60_000 });
  },
  // Every other screen, so the whole page is looked at, not five pictures of it.
  token: async (page) => {
    await ready(page);
    await page.getByTestId('path-cloud').click();
    await answered(page);
    await page.getByTestId('provider-hetzner').click();
    await expect(page.getByTestId('cloud-token')).toBeVisible();
  },
  other: async (page) => {
    await ready(page);
    await page.getByTestId('path-cloud').click();
    await answered(page);
    await page.getByTestId('provider-other').click();
    await page.getByTestId('backup-choice-none').click();
    await page.getByTestId('cloud-init-show').click();
    await expect(page.getByTestId('cloud-init')).toBeVisible();
  },
  linux: async (page) => {
    await ready(page);
    await page.getByTestId('path-linux').click();
    await answered(page, 'linux-continue');
    await expect(page.getByTestId('linux-command')).toBeVisible();
  },
  // The Linux path's own Backups step, and the command with the NAT flag and the paste fallback open.
  'linux-backups': async (page) => {
    await ready(page);
    await page.getByTestId('path-linux').click();
    await fillAi(page);
    await page.getByTestId('linux-continue').click();
    await expect(page.getByTestId('linux-backups-continue')).toBeVisible();
  },
  'linux-nat': async (page) => {
    await ready(page);
    await page.getByTestId('path-linux').click();
    await answered(page, 'linux-continue');
    await page.getByTestId('linux-nat').locator('summary').click();
    await page.getByTestId('linux-public-ip').fill('203.0.113.50');
    await page.getByTestId('linux-paste').locator('summary').click();
    await expect(page.getByTestId('linux-command')).toContainText('--public-ip 203.0.113.50');
  },
  // A subscription goes straight to the Linux command or cloud Create.
  'linux-signin': async (page) => {
    await ready(page);
    await page.getByTestId('path-linux').click();
    await page.getByTestId('ai-choice-claude-subscription').click();
    await page.getByTestId('step-next').click();
    await page.getByTestId('owner-name').fill('Ada Example');
    await page.getByTestId('linux-continue').click();
    await page.getByTestId('linux-backups-continue').click();
    await expect(page.getByTestId('linux-command')).toBeVisible();
    await expect(page.getByTestId('signin-early')).toHaveCount(0);
  },
  'cloud-signin': async (page) => {
    await ready(page, await mockAll(page, { ip: IP }));
    await page.getByTestId('path-cloud').click();
    await page.getByTestId('step-next').click();
    await page.getByTestId('owner-name').fill('Ada Example');
    await page.getByTestId('step-next').click();
    await page.getByTestId('provider-hetzner').click();
    await page.getByTestId('cloud-token').fill('hz-example-token-0001');
    await checkToken(page);
    await expect(page.getByTestId('signin-early')).toHaveCount(0);
    await expect(page.getByTestId('cloud-create')).toBeEnabled();
  },
  // The keyboard focus ring on a quiet button.
  focus: async (page) => {
    await ready(page);
    await page.mouse.click(2, 2);
    await page.keyboard.press('Tab');
    await page.keyboard.press('Tab');
    await expect(page.getByTestId('path-linux')).toBeFocused();
  },
  mac: async (page) => {
    await ready(page);
    await page.getByTestId('path-mac').click();
    await expect(page.getByText('Run it on your Mac')).toBeVisible();
  },
  signin: async (page) => {
    const signIn = { kind: 'sign-in', provider: 'claude-subscription', url: 'https://claude.com/cai/oauth/authorize?code=true&state=0123456789abcdef', user_code: null, needs_code: true, expires: 1795001800 };
    await ready(page, await mockAll(page, { ip: IP, statuses: [status(['done', 'done', 'done', 'done', 'done', 'done', 'running'], { action: signIn })] }));
    await page.getByTestId('path-linux').click();
    await page.getByTestId('ai-choice-claude-subscription').click();
    await page.getByTestId('step-next').click();
    await page.getByTestId('owner-name').fill('Ada Example');
    await page.getByTestId('linux-continue').click();
    await page.getByTestId('linux-backups-continue').click();
    await expect(page.getByTestId('linux-command')).toBeVisible();
    await page.getByTestId('linux-paste').locator('summary').click();
    await page.getByTestId('linux-server').fill(`https://k7m2qx-${IP.replaceAll('.', '-')}.sslip.io`);
    await expect(page.getByTestId('signin-url')).toBeVisible({ timeout: 60_000 });
  },
};

async function shoot(page, name) {
  mkdirSync(OUT, { recursive: true });
  await page.mouse.move(0, 0); // no hover state in the pictures
  // As a person scrolling sees the page: one picture per screen, at the screen's height, the live background
  // fixed and drawn for that screen (lib/screens.mjs; never a viewport grown to the page's height). The background
  // has been moving since the test reached its state; it holds still for the pictures, so every screen shows the
  // same live frame (as a quick scroll does) and no picture waits behind frames of software GL. The pictures are
  // <name>-s01, -s02, ... from the top; a page of one screen keeps <name>.
  const screen = viewport(page.viewportSize().width);
  const live = await page.evaluate(() => document.querySelector('body > canvas') !== null);
  const shots = [];
  await page.evaluate(() => window.__holdMotionAgain?.(true));
  for (let top = 0; top !== null;) {
    const problem = tallViewportProblem(page.viewportSize().height, screen.height, live);
    if (problem) throw new Error(`${name}: ${problem}`);
    // each screen from its own top, at once (no smooth scroll); a field filled earlier had scrolled the page
    const at = await page.evaluate((y) => {
      window.scrollTo({ top: y, behavior: 'instant' });
      const c = document.querySelector('body > canvas');
      return { y: window.scrollY, bottom: document.documentElement.scrollHeight - window.innerHeight,
               canvas: c ? JSON.stringify(c.getBoundingClientRect()) : null };
    }, top);
    expect(at.y, `${name}: scrolled to ${top}`).toBe(Math.min(top, Math.max(0, at.bottom)));
    const started = Date.now();
    shots.push({ ...at, ...await settledPicture(page, name), seconds: (Date.now() - started) / 1000 });
    top = nextScreenTop(at.y, screen.height, at.bottom);
  }
  await page.evaluate(() => { window.scrollTo({ top: 0, behavior: 'instant' }); return window.__releaseMotion?.(); });
  for (const [i, shot] of shots.entries()) {
    const file = screenName(name, i + 1, shots.length);
    writeFileSync(join(OUT, `${file}.png`), shot.png);
    const img = decodePng(shot.png);
    writeFileSync(join(OUT, `${file}-x8.png`), encodePng({ ...img, rgba: stretch(img.rgba) }));
  }
  // one line per state and width in the log: what each picture took (a slow one is the first sign of a regression)
  console.log(`pictures ${name}: ${shots.length} screen(s) of ${screen.height} px, ${shots.map((x) => x.seconds.toFixed(1)).join(' ')} s`);
  // the fixed background in the same place on every screen
  expect(new Set(shots.map((x) => x.canvas)).size, `${name}: the background moved between screens`).toBe(1);
  // every labelled control in every picture painted (a glass button taken before its label painted is blank glass)
  for (const [i, shot] of shots.entries()) {
    expect(unpaintedControls(decodePng(shot.png), shot.controls), `${screenName(name, i + 1, shots.length)}: unpainted controls`).toEqual([]);
  }
}

// The screen as it settles after a scroll: two frames, then pictures until two in a row are the same. Glass
// (backdrop-filter) paints its backdrop first and its label a frame or more later; a picture taken at once showed the
// Gmail Connect button on services-open at 1920 as blank glass in 7 runs of 8 (14 Dec 2026). Motion and the page's
// timers are held (an animation started since, such as a new step's spinner, is held here), so a settled screen
// gives the same picture twice. With the picture, the labelled controls on top in it, for the check.
async function settledPicture(page, name) {
  let png = null;
  for (let n = 0; n < 5; n++) {
    await page.evaluate(() => window.__holdMotionAgain?.(true));
    const next = await page.screenshot({ animations: 'allow' });
    if (png?.equals(next)) return { png, controls: await page.evaluate(paintedControlBoxes) };
    png = next;
  }
  throw new Error(`${name}: the screen did not settle in 5 pictures`);
}

// The labelled controls whole in the viewport and on top at their middle, in the picture's pixels.
function paintedControlBoxes() {
  const scale = window.devicePixelRatio || 1;
  const boxes = [];
  for (const el of document.querySelectorAll('button, .button, [role="button"]')) {
    const name = el.innerText?.trim();
    const r = el.getBoundingClientRect();
    if (!name || r.width < 12 || r.height < 12) continue;
    if (r.left < 0 || r.top < 0 || r.right > window.innerWidth || r.bottom > window.innerHeight) continue;
    const s = getComputedStyle(el);
    if (s.visibility !== 'visible' || Number(s.opacity) < 0.5) continue;
    const top = document.elementFromPoint(r.left + r.width / 2, r.top + r.height / 2);
    if (!top || !(el === top || el.contains(top))) continue;
    boxes.push({ name, x: r.left * scale, y: r.top * scale, width: r.width * scale, height: r.height * scale });
  }
  return boxes;
}

// Problems with text in the page as it is now: clipped by its own box, by an overflow: hidden
// ancestor (glyph boxes grown by any text-shadow), or by the viewport's sides.
function textProblems() {
  const problems = [];
  const vw = document.documentElement.clientWidth;
  const shadowReach = (style) => {
    if (style.textShadow === 'none') return { l: 0, r: 0, t: 0, b: 0 };
    let l = 0, r = 0, t = 0, b = 0;
    for (const part of style.textShadow.split(new RegExp(',(?![^(]*\\))'))) {
      const n = (part.replace(new RegExp('(rgba?|hsla?|oklch|color)\\([^)]*\\)'), '').match(new RegExp('-?[\\d.]+px', 'g')) || []).map(parseFloat);
      const [x = 0, y = 0, blur = 0] = n;
      l = Math.max(l, blur - x); r = Math.max(r, blur + x); t = Math.max(t, blur - y); b = Math.max(b, blur + y);
    }
    return { l, r, t, b };
  };
  const clipper = (el) => {
    for (let a = el.parentElement; a; a = a.parentElement) {
      const s = getComputedStyle(a);
      if (['hidden', 'clip'].includes(s.overflowX) || ['hidden', 'clip'].includes(s.overflowY)) return a;
    }
    return null;
  };
  const name = (el) => el.tagName.toLowerCase() + (el.dataset.testid ? `[${el.dataset.testid}]` : '') + ` "${(el.textContent || el.value || '').trim().slice(0, 40)}"`;
  const walker = document.createTreeWalker(document.body, NodeFilter.SHOW_TEXT);
  const seen = new Set();
  for (let node = walker.nextNode(); node; node = walker.nextNode()) {
    const el = node.parentElement;
    if (!node.textContent.trim() || !el || el.closest('script, style, [hidden]')) continue;
    const style = getComputedStyle(el);
    if (style.display === 'none' || style.visibility === 'hidden') continue;
    const range = document.createRange();
    range.selectNodeContents(node);
    // Text inside a scroll box (the log tail, code blocks) is meant to scroll: measure the box.
    let scroller = null;
    for (let a = el; a && a !== document.body; a = a.parentElement) {
      const s = getComputedStyle(a);
      if (['auto', 'scroll'].includes(s.overflowX) || ['auto', 'scroll'].includes(s.overflowY)) { scroller = a; break; }
    }
    const reach = shadowReach(style);
    const r = range.getBoundingClientRect();
    if (r.width === 0 && r.height === 0) continue;
    const box = scroller ? scroller.getBoundingClientRect() : { left: r.left - reach.l, right: r.right + reach.r, top: r.top - reach.t, bottom: r.bottom + reach.b };
    if (!seen.has(el) && !scroller) {
      seen.add(el);
      if (style.display !== 'inline' && (el.scrollWidth > el.clientWidth + 1 || el.scrollHeight > el.clientHeight + 1)) {
        problems.push(`${name(el)} overflows its own box (${el.scrollWidth}x${el.scrollHeight} in ${el.clientWidth}x${el.clientHeight})`);
      }
    }
    if (box.left < -0.5 || box.right > vw + 0.5) problems.push(`${name(el)} leaves the viewport (${Math.round(box.left)}..${Math.round(box.right)} of ${vw})`);
    const c = clipper(scroller || el);
    if (c) {
      const cr = c.getBoundingClientRect();
      if (box.left < cr.left - 0.5 || box.right > cr.right + 0.5 || box.top < cr.top - 0.5 || box.bottom > cr.bottom + 0.5) {
        problems.push(`${name(el)} is clipped by ${name(c)}`);
      }
    }
  }
  // Controls draw their text themselves: an input or button narrower than its text clips it.
  for (const el of document.querySelectorAll('button, input, select')) {
    if (el.closest('[hidden]') || el.getClientRects().length === 0) continue;
    if (el.scrollWidth > el.clientWidth + 1 && el.tagName !== 'INPUT') problems.push(`${name(el)} clips its label`);
    const r = el.getBoundingClientRect();
    if (r.left < -0.5 || r.right > vw + 0.5) problems.push(`${name(el)} leaves the viewport`);
  }
  if (document.documentElement.scrollWidth > vw) problems.push(`the page scrolls sideways (${document.documentElement.scrollWidth} > ${vw})`);
  return problems;
}

// Elements that look like a card (frosted glass, or the card's fill) but are not the card component.
function handmadeCards() {
  const probe = document.createElement('div');
  probe.style.background = 'var(--card-fill)';
  document.body.append(probe);
  const cardFill = getComputedStyle(probe).backgroundColor;
  probe.remove();
  const out = [];
  for (const el of document.body.querySelectorAll('*')) {
    const s = getComputedStyle(el);
    const glass = s.backdropFilter && s.backdropFilter !== 'none';
    // THE card, and THE button (look.css makes a quiet button a glass pill on a liquid page): any
    // other box of glass or of the card's fill is a card built by hand.
    if ((glass || s.backgroundColor === cardFill) && !el.classList.contains('card') && !el.classList.contains('button')) {
      out.push(`${el.tagName.toLowerCase()}.${el.className || '(no class)'}`);
    }
  }
  return out;
}

// Text a person can read against what is behind it: WCAG AA, 4.5:1 (3:1 for large text: 24 px, or
// 18.66 px bold), for every element with text of its own. What is behind it: the background colours of
// the element and its ancestors (a glass card's fill, a field's, a button's), laid over the page's floor
// (--backdrop) from the outside in. A control that is switched off is exempt, as WCAG has it.
function contrastProblems() {
  const parse = (c) => {
    const m = /rgba?\(([\d.]+),? ([\d.]+),? ([\d.]+)(?:,? \/? ?([\d.]+))?\)/.exec(c);
    return m ? [Number(m[1]), Number(m[2]), Number(m[3]), m[4] === undefined ? 1 : Number(m[4])] : [0, 0, 0, 0];
  };
  const over = (top, under) => [0, 1, 2].map((i) => top[i] * top[3] + under[i] * (1 - top[3])).concat(1);
  const lum = (c) => {
    const ch = c.slice(0, 3).map((v) => { v /= 255; return v <= 0.03928 ? v / 12.92 : ((v + 0.055) / 1.055) ** 2.4; });
    return 0.2126 * ch[0] + 0.7152 * ch[1] + 0.0722 * ch[2];
  };
  const probe = document.createElement('div');
  probe.style.background = 'var(--backdrop)';
  document.body.append(probe);
  const floor = parse(getComputedStyle(probe).backgroundColor);
  probe.remove();
  const out = [];
  for (const el of document.body.querySelectorAll('*')) {
    if (![...el.childNodes].some((n) => n.nodeType === 3 && n.textContent.trim() !== '')) continue;
    if (el.closest('[hidden], [aria-hidden="true"], :disabled, script, style') || el.getClientRects().length === 0) continue;
    const s = getComputedStyle(el);
    if (s.visibility === 'hidden') continue;
    const layers = [];
    for (let a = el; a && a !== document.documentElement; a = a.parentElement) layers.push(parse(getComputedStyle(a).backgroundColor));
    let bg = floor;
    for (const layer of layers.reverse()) bg = over(layer, bg);
    const fg = over(parse(s.color), bg);
    const [hi, lo] = [lum(fg), lum(bg)].sort((x, y) => y - x);
    const ratio = (hi + 0.05) / (lo + 0.05);
    const size = parseFloat(s.fontSize), bold = Number(s.fontWeight) >= 700;
    const need = size >= 24 || (size >= 18.66 && bold) ? 3 : 4.5;
    if (ratio < need) out.push(`${el.tagName.toLowerCase()}.${el.className || ''} "${el.textContent.trim().slice(0, 30)}" ${ratio.toFixed(2)}:1 < ${need}`);
  }
  return out;
}

// The mascot as the user sees it: drawn (decoded, inside the viewport) and clear of everything
// they read or press: above the card and centred on it, at every width. Boxes measured in the page.
function mascotProblems() {
  const problems = [];
  const img = document.querySelector('img.mascot');
  if (!img) return ['no mascot'];
  if (!img.complete || img.naturalWidth === 0) problems.push('the mascot image did not decode');
  const m = img.getBoundingClientRect();
  const vw = document.documentElement.clientWidth;
  if (m.width < 100 || m.height < 50) problems.push(`the mascot is too small to see (${Math.round(m.width)}x${Math.round(m.height)})`);
  if (m.left < -0.5 || m.right > vw + 0.5) problems.push(`the mascot leaves the viewport (${Math.round(m.left)}..${Math.round(m.right)} of ${vw})`);
  if (getComputedStyle(img).pointerEvents !== 'none') problems.push('the mascot takes pointer events');
  const card = document.querySelector('main.page > .card');
  const c = card.getBoundingClientRect();
  // At every width above the card, centred on it: nothing of it behind the card's glass, where the
  // card's edge cut its shoulder on a wide screen (owner).
  if (m.bottom > c.top + 1) problems.push(`the mascot runs into the card (${Math.round(m.bottom)} > ${Math.round(c.top)})`);
  if (Math.abs((m.left + m.right) / 2 - (c.left + c.right) / 2) > 2) problems.push(`the mascot is not centred on the card (${Math.round((m.left + m.right) / 2)} vs ${Math.round((c.left + c.right) / 2)})`);
  const name = (el) => el.tagName.toLowerCase() + (el.dataset.testid ? `[${el.dataset.testid}]` : '') + ` "${(el.textContent || el.value || '').trim().slice(0, 30)}"`;
  const things = document.querySelectorAll('main button, main input, main select, main textarea, main a, main summary, main label, main h1, main h2, main h3, main p, main li, main pre, main svg, footer p, footer a');
  for (const el of things) {
    if (el.closest('[hidden]') || el.getClientRects().length === 0) continue;
    const r = el.getBoundingClientRect();
    if (r.left < m.right && r.right > m.left && r.top < m.bottom && r.bottom > m.top) problems.push(`the mascot overlaps ${name(el)}`);
  }
  return problems;
}

// A pull request pictures only the screens its changes can move, plus the smoke screens (SETUP_VISUAL, from
// scripts/ci-changes.py: "all" or a list of STATES); the background's banding and edge checks then wait for main,
// which runs everything on every push. Unset (a laptop, main), everything runs.
const SCOPE = (process.env.SETUP_VISUAL ?? 'all').trim();
const PICTURED = SCOPE === 'all' ? null : new Set(SCOPE.split(/\s+/));
if (PICTURED) {
  const unknown = [...PICTURED].filter((s) => !(s in STATES));
  if (unknown.length) throw new Error(`SETUP_VISUAL names screens visual.spec does not have: ${unknown.join(' ')}`);
}
const pictured = (state) => PICTURED === null || PICTURED.has(state);
const whole = (title, body) => (PICTURED === null ? test(title, body) : test.skip(title, body));

for (const [state, reach] of Object.entries(STATES)) {
  if (!pictured(state)) continue;
  for (const width of WIDTHS) {
    test(`${state} at ${width}: screenshots, no clipped text, one card component`, async ({ page, browserName }) => {
      await page.setViewportSize(viewport(width));
      await holdMotion(page);
      await reach(page);
      await stepMotion(page);
      await page.evaluate(() => document.fonts.ready);
      if (browserName === 'chromium') await shoot(page, `${state}-${width}`);
      // Soft: a clipped glyph and a hand-built card are reported together, neither hides the other.
      expect.soft(await page.evaluate(textProblems), 'no clipped text').toEqual([]);
      expect.soft(await page.evaluate(handmadeCards), 'every card-like box is a .card').toEqual([]);
      expect.soft(await page.evaluate(mascotProblems), 'the mascot is shown and clear of the card').toEqual([]);
      expect.soft(await page.evaluate(contrastProblems), 'text meets WCAG AA contrast').toEqual([]);
    });
  }
}

// The step list on a phone: no label or status breaks inside a word, and each status sits on its own line
// under its label (at 360 the card's overflow-wrap: anywhere once cut "Installing" to "Installin / g" beside
// "stopped: needs your answers"). Every state that shows the list, at 320 and 360.
function stepRowProblems() {
  const problems = [];
  const lines = (node, start, end) => {
    const r = document.createRange();
    r.setStart(node, start);
    r.setEnd(node, end);
    return new Set([...r.getClientRects()].filter((q) => q.width > 0).map((q) => Math.round(q.top))).size;
  };
  for (const li of document.querySelectorAll('.progress-steps li')) {
    const label = li.querySelector(':scope > span');
    const status = li.querySelector(':scope > small');
    for (const el of [label, status]) {
      if (!el) continue;
      const walker = document.createTreeWalker(el, NodeFilter.SHOW_TEXT);
      for (let t = walker.nextNode(); t; t = walker.nextNode()) {
        for (const m of t.data.matchAll(/\S+/g)) {
          if (lines(t, m.index, m.index + m[0].length) > 1) problems.push(`"${m[0]}" breaks inside the word in ${li.dataset.testid}`);
        }
      }
    }
    if (label && status) {
      const l = label.getBoundingClientRect(), s = status.getBoundingClientRect();
      if (s.top < l.bottom - 1) problems.push(`${li.dataset.testid}: the status "${status.textContent}" is beside its label, not under it`);
      if (s.left < l.left - 1) problems.push(`${li.dataset.testid}: the status starts left of its label`);
    }
  }
  return problems;
}

for (const state of ['progress', 'refused', 'silent', 'signin', 'deleted']) {
  for (const width of [320, 360]) {
    test(`${state} at ${width}: no step label or status breaks inside a word; the status is under its label`, async ({ page, browserName }) => {
      await page.setViewportSize({ width, height: 780 });
      await holdMotion(page);
      await STATES[state](page);
      await stepMotion(page);
      await page.evaluate(() => document.fonts.ready);
      await expect(page.locator('.progress-steps li').first()).toBeVisible();
      if (browserName === 'chromium') await shoot(page, `${state}-steps-${width}`);
      expect(await page.evaluate(stepRowProblems)).toEqual([]);
    });
  }
}

// Menu paths ("Settings ▸ Secrets", src/paths.js) on a phone: a path that fits on a line is on one line, and
// one wider than its line breaks only right after a ▸, never inside an item ("Settings ▸" / "Secrets" at 360
// on the done screen once). Every ▸ shown belongs to such a path. Returns [problems, paths measured].
function pathProblems() {
  const problems = [];
  const tops = (el) => new Set([...el.getClientRects()].filter((q) => q.width > 0).map((q) => Math.round(q.top)));
  const walker = document.createTreeWalker(document.body, NodeFilter.SHOW_TEXT);
  for (let t = walker.nextNode(); t; t = walker.nextNode()) {
    if (!t.data.includes('▸') || t.parentElement.closest('.ui-path, script, style')) continue;
    const r = document.createRange();
    r.selectNodeContents(t);
    if (r.getClientRects().length) problems.push(`a ▸ outside a kept path: "${t.data.trim().slice(0, 60)}"`);
  }
  let measured = 0;
  for (const path of document.querySelectorAll('.ui-path')) {
    if (!path.getClientRects().length || getComputedStyle(path).visibility === 'hidden') continue;
    measured += 1;
    const text = path.textContent;
    for (const item of path.querySelectorAll('.ui-path-item')) {
      if (tops(item).size > 1) problems.push(`"${item.textContent}" breaks inside, in "${text}"`);
    }
    const lines = new Set([...path.querySelectorAll('.ui-path-item')].map((i) => [...tops(i)][0]));
    if (lines.size > 1) {
      const host = path.parentElement;
      const cs = getComputedStyle(host);
      const room = host.clientWidth - parseFloat(cs.paddingLeft) - parseFloat(cs.paddingRight);
      path.style.whiteSpace = 'nowrap';
      path.style.maxWidth = 'none';
      const natural = path.getBoundingClientRect().width;
      path.style.whiteSpace = '';
      path.style.maxWidth = '';
      if (natural <= room) problems.push(`"${text}" fits on a line (${Math.round(natural)} of ${Math.round(room)} px) but is broken over ${lines.size}`);
    }
  }
  return [problems, measured];
}

for (const width of [320, 360]) {
  for (const state of Object.keys(STATES)) {
    if (!pictured(state)) continue;
    test(`${state} at ${width}: menu paths are not broken inside`, async ({ page, browserName }) => {
      await page.setViewportSize({ width, height: 780 });
      await holdMotion(page);
      await STATES[state](page);
      await stepMotion(page);
      await page.evaluate(() => document.fonts.ready);
      // open every collapsed section, so the paths in it are laid out and measured too
      await page.evaluate(() => { for (const d of document.querySelectorAll('details')) d.open = true; });
      const [problems, measured] = await page.evaluate(pathProblems);
      if (measured && browserName === 'chromium') await shoot(page, `${state}-paths-${width}`);
      expect(problems).toEqual([]);
      // the screens known to show paths show them (else this would pass on a page that dropped them)
      if (['done-unchecked', 'services-open', 'token', 'backups-hetzner', 'step-key'].includes(state)) expect(measured).toBeGreaterThan(0);
    });
  }
}

// One frame of the background, the same every run: a fake clock paused at a fixed time and reduced
// motion, so coaurora draws a single frame (dithered as every frame is) at a known instant.
async function frozenBackground(browser, width, extraHeight = 0) {
  const vp = viewport(width);
  const context = await browser.newContext({ viewport: { ...vp, height: vp.height + extraHeight }, reducedMotion: 'reduce' });
  const page = await context.newPage();
  await page.clock.install({ time: new Date('2026-01-01T00:00:00Z') });
  await page.clock.pauseAt(new Date('2026-01-01T00:00:10Z'));
  await page.goto(PAGE);
  await expect(page.locator('html')).toHaveAttribute('data-gate', 'ready');
  // Jump, so the one animation frame fires once at t = 5 s (coaurora skips a frame stamped before
  // its first 1/30 s, and with reduced motion it would not ask for another).
  await page.clock.fastForward(5000);
  await page.waitForTimeout(300);
  return { context, page };
}

// The strip measured: the bottom 160 px of the viewport, full width, the same place whatever the
// cards above hold. The test checks nothing is drawn there.
const STRIP_HEIGHT = 160;
// Limits on the runs down columns of that frame (deterministic: same scene each run; only the
// dither's phase moves a few pixels by one or two levels), on the light page: the aurora turned light
// (by a CSS filter when these were measured, by coaurora's `light` since) under the liquid look's grain,
// stretched 8x from the pale floor.
// Measured, mean run, as shipped / with coaurora's dither and the grain both off (2026-12-02):
//   360: 1.22 / 2.64   768: 1.35 / 3.43   1280: 1.35 / 4.08   1920: 1.31 / 4.73
// median run: 1 everywhere as shipped, 2 everywhere without. Each mean limit is the geometric
// midpoint (margin x1.47 at 360, x1.59 at 768, x1.74 at 1280, x1.90 at 1920 on either side).
const MEDIAN_LIMIT = 2;
const MEAN_LIMIT = { 360: 1.79, 768: 2.15, 1280: 2.35, 1920: 2.49 };
const TALL = { 360: 320, 768: 120, 1280: 0, 1920: 0 };

whole('background has no banding', async ({ browser, browserName }) => {
  test.skip(browserName !== 'chromium', 'software WebGL is set up for Chromium');
  for (const width of WIDTHS) {
    // The claim is long: at 360 and 768 the footer runs into the bottom 160 px of a phone-height viewport, so the
    // viewport is made tall enough for the strip to be bare background. The first card's line about the
    // API key took the footer to 883 px at 360 (past a 240 px extra's strip at 860) and 778 px at 768.
    // The start card's "You'll need" list and the three ways to run (setup step by step) took it to
    // about 1630 px: the cards and the footer are hidden for this picture instead (the canvas behind
    // them is the same), so the strip keeps the place its limits were measured at.
    const { context, page } = await frozenBackground(browser, width, TALL[width]);
    await page.evaluate(() => { for (const el of document.querySelectorAll('.stage, footer.stamp')) el.style.display = 'none'; });
    // The background is drawn by WebGL, not the canvas-2D fallback.
    expect(await page.locator('canvas').evaluate((c) => c.getContext('2d') === null)).toBe(true);
    const height = viewport(width).height + TALL[width];
    const strip = { x: 0, y: height - STRIP_HEIGHT, width, height: STRIP_HEIGHT };
    const below = await page.locator('footer').evaluate((f) => f.getBoundingClientRect().bottom);
    expect(below, 'nothing drawn over the strip').toBeLessThan(strip.y);
    const img = decodePng(await page.screenshot());
    // A frame was drawn: the strip is not the bare floor.
    expect(meanFlatRun(img.rgba, img.width, img.height, strip, 'columns'), `a drawn frame at ${width}`).toBeLessThan(STRIP_HEIGHT / 4);
    const median = medianFlatRun(img.rgba, img.width, img.height, strip, 'columns');
    const mean = meanFlatRun(img.rgba, img.width, img.height, strip, 'columns');
    if (process.env.SETUP_E2E_PRINT_RUNS) console.log(`flat runs at ${width}: rows median ${medianFlatRun(img.rgba, img.width, img.height, strip)}, columns median ${median}, mean ${mean.toFixed(2)}`);
    expect.soft(medianFlatRun(img.rgba, img.width, img.height, strip), `median flat run along rows at ${width}`).toBeLessThan(6);
    // The curtains run near-vertically (tilted 22 degrees), so a row crosses a band every few
    // pixels whether it is dithered or not; down a column a banded gradient sits on one level.
    expect.soft(median, `median flat run down columns at ${width}`).toBeLessThan(MEDIAN_LIMIT);
    expect.soft(mean, `mean flat run down columns at ${width}`).toBeLessThan(MEAN_LIMIT[width]);
    await context.close();
  }
});

// The light aurora's gradients are smooth: no contour rings at 8x with the grain, which covers them, hidden.
// Three things must hold for that, and each has been missing: the colour is turned light before coaurora's
// dither (look.css's CSS filter did it after, on 8-bit colour); the picture is not rounded to 8 bits before the
// turn, which spreads the levels apart (coaurora's half-float Store); and the dither is on. Measured as stairs(),
// the greater of red and blue (the turn spreads those most), at 360 / 768 / 1280 / 1920 (2026-12-17):
//   as shipped 0.25 / 0.21 / 0.20 / 0.21; an 8-bit Store 0.47 / 0.48 / 0.57 / 0.77; the CSS filter 0.60 / 0.60 / 0.67 / 0.85;
//   the dither off 0.32 / 0.28 / 0.29 / 0.43 (caught at 1920 only)
const STAIRS_LIMIT = 0.34;
whole('the light aurora has no contour rings, the grain hidden', async ({ browser, browserName }) => {
  test.skip(browserName !== 'chromium', 'software WebGL is set up for Chromium');
  for (const width of WIDTHS) {
    const { context, page } = await frozenBackground(browser, width);
    await page.evaluate(() => {
      for (const el of document.querySelectorAll('.stage, footer.stamp')) el.style.display = 'none';
      // The page's CSP refuses an inline <style>; an adopted sheet is the page's own.
      const sheet = new CSSStyleSheet();
      sheet.replaceSync('html, html *, html::before, html::after, body::before, body::after { --grain: none !important; }');
      document.adoptedStyleSheets = [...document.adoptedStyleSheets, sheet];
    });
    await page.waitForTimeout(300);
    // By WebGL, and drawn: coaurora sizes the canvas (300 px wide until then) once its shaders have linked.
    expect(await page.locator('canvas').evaluate((c) => c.getContext('2d') === null && c.width > 300), 'the background is drawn by WebGL').toBe(true);
    const img = decodePng(await page.screenshot());
    mkdirSync(OUT, { recursive: true });
    writeFileSync(join(OUT, `light-aurora-${width}-x8.png`), encodePng({ ...img, rgba: stretch(img.rgba) }));
    const [red, blue] = [0, 2].map((c) => stairs(img.rgba, img.width, img.height, c));
    if (process.env.SETUP_E2E_PRINT_RUNS) console.log(`light aurora at ${width}: stairs red ${red.toFixed(3)}, blue ${blue.toFixed(3)}`);
    expect.soft(Math.max(red, blue), `steps in the light aurora's gradients at ${width}, in levels`).toBeLessThan(STAIRS_LIMIT);
    await context.close();
  }
});

// No edge in the background, anywhere a person looks at it: the viewport scrolled to the top and to
// the bottom of the longest screens, and a full-page capture (what the setup e2e's pictures are). A
// full-page capture paints the fixed live canvas once, laid out for the viewport, over the whole
// document: before look.css faded the canvas's rim into the still aurora under it, the canvas ended
// there in a hard slanted line over the bare floor (owner's review of the e2e pictures, 2026-11).
// Everything but the background is hidden while it is measured. Limits: edgeSharpness's own (on the
// light page a soft gradient measures at most 2.8: every setup screen, full-page, at 360, 390, 1280 and
// 1920, 2026-12-02; a layer that ends: the live canvas's rim drawn as a line past the fold at 360 and 390
// 5.3 to 6.8, before look.css padded it, and its edge 6.4 to 26, before its rim faded; the grain layer's
// end at the viewport's bottom, a 2.5-level step in one row, only 3.8 to 4.05, so it failed some runs, before
// look.css faded it too), and not one bare 16 px block (the bare floor beyond the canvas: about a thousand
// of them, before).
const EDGE_LIMIT = 4;
async function backgroundShots(page) {
  await page.mouse.move(0, 0);
  await page.evaluate(() => {
    for (const el of document.querySelectorAll('main, footer, .mascot, .banner')) el.style.visibility = 'hidden';
    window.scrollTo(0, 0);
  });
  await page.waitForTimeout(300);
  const top = await page.screenshot({ animations: 'allow' });
  await page.evaluate(() => window.scrollTo(0, document.documentElement.scrollHeight));
  await page.waitForTimeout(300);
  const bottom = await page.screenshot({ animations: 'allow' });
  await page.evaluate(() => window.scrollTo(0, 0));
  const full = await page.screenshot({ fullPage: true, animations: 'disabled' });
  return { top, bottom, 'full page': full };
}

for (const state of ['cloud', 'done']) {
  for (const width of WIDTHS) {
    whole(`${state} at ${width}: the background has no edge, on screen and in a full-page capture`, async ({ page, browserName }) => {
      test.skip(browserName !== 'chromium', 'software WebGL is set up for Chromium');
      await page.setViewportSize(viewport(width));
      await holdMotion(page);
      await STATES[state](page);
      await releaseMotion(page);
      expect(await page.evaluate(() => document.documentElement.scrollHeight), 'a screen longer than the viewport').toBeGreaterThan(viewport(width).height);
      mkdirSync(OUT, { recursive: true });
      for (const [where, png] of Object.entries(await backgroundShots(page))) {
        const img = decodePng(png);
        const name = `background-${state}-${width}-${where.replace(' ', '-')}`;
        writeFileSync(join(OUT, `${name}.png`), png);
        writeFileSync(join(OUT, `${name}-x8.png`), encodePng({ ...img, rgba: stretch(img.rgba) }));
        expect.soft(bareBlocks(img.rgba, img.width, img.height), `${where}: 16 px blocks of bare floor`).toBe(0);
        const edge = edgeSharpness(img.rgba, img.width, img.height);
        expect.soft(edge.sharpness, `${where}: the hardest edge, at ${edge.at}`).toBeLessThan(EDGE_LIMIT);
      }
    });
  }
}

// Every control reached with the keyboard shows where the focus is: on step 1 (the AI's options, the
// site's link, the key and its limit; the most controls of any step) and on the server step.
for (const [state, least] of [['step-key', 8], ['cloud', 5]]) {
  test(`keyboard focus is visible on every control (${state})`, async ({ page }) => {
    await page.setViewportSize(viewport(1280));
    await STATES[state](page);
    await page.mouse.click(2, 2); // start the keyboard walk at the top of the page
    const seen = [];
    for (let i = 0; i < 40; i++) {
      await page.keyboard.press('Tab');
      const f = await page.evaluate(() => {
        const el = document.activeElement;
        if (!el || el === document.body) return null;
        const s = getComputedStyle(el);
        return { what: el.dataset.testid || el.textContent.trim().slice(0, 30) || el.tagName, style: s.outlineStyle, width: parseFloat(s.outlineWidth) };
      });
      if (f === null || seen.some((x) => x.what === f.what)) break;
      seen.push(f);
    }
    expect(seen.length, JSON.stringify(seen)).toBeGreaterThan(least);
    for (const f of seen) expect(f.style !== 'none' && f.width >= 2, `${f.what}: outline ${f.style} ${f.width}px`).toBe(true);
  });
}

// The card's frosted glass blurs the dithered background smooth again and lays a translucent fill
// over it: without its own grain it shows rings at 8x. Measured beside the title, inside the card.
// On the light glass the median run is 1 with or without dither, so the mean is what tells them apart.
// Measured, mean run, as shipped / with the dither and the grain off (2026-12-02):
//   360: 1.44 / 2.27   768: 1.57 / 2.62   1280: 1.59 / 2.86   1920: 1.62 / 2.85
// Each limit is the geometric midpoint (x1.26 to x1.33 on either side).
const CARD_MEAN_LIMIT = { 360: 1.81, 768: 2.03, 1280: 2.13, 1920: 2.15 };
whole('card glass has no banding', async ({ browser, browserName }) => {
  test.skip(browserName !== 'chromium', 'software WebGL is set up for Chromium');
  for (const width of WIDTHS) {
    const { context, page } = await frozenBackground(browser, width);
    const region = await page.locator('.card h1').evaluate((h) => {
      const range = document.createRange();
      range.selectNodeContents(h);
      const text = range.getBoundingClientRect();
      const card = h.closest('.card').getBoundingClientRect();
      const pad = parseFloat(getComputedStyle(h.closest('.card')).paddingRight);
      const x = Math.ceil(text.right + 16);
      return { x, y: Math.ceil(text.top), width: Math.floor(card.right - pad - x), height: Math.floor(text.height) };
    });
    expect(region.width, 'room beside the title').toBeGreaterThan(40);
    const img = decodePng(await page.screenshot({ animations: 'allow' }));
    expect.soft(meanFlatRun(img.rgba, img.width, img.height, region), `mean flat run in the card at ${width}`).toBeLessThan(CARD_MEAN_LIMIT[width]);
    await context.close();
  }
});

test('the claim about the keys is stated verbatim and links the proof', async ({ page }) => {
  const CLAIM = 'Your keys can go only to your cloud provider, your new server and, to be checked, the service each key is for: the one part of this page that sends anything is a gate whose rules are proven in Lean.';
  for (const width of WIDTHS) {
    await page.setViewportSize(viewport(width));
    await ready(page);
    const commit = JSON.parse(await page.locator('#build-info').textContent()).commit;
    const claim = page.getByTestId('claim');
    await expect(claim).toBeVisible();
    await expect(claim).toContainText(CLAIM);
    const link = claim.getByRole('link');
    await expect(link).toHaveAttribute('href', `https://github.com/jagajaga/suslik/tree/${commit}/setup/gate`);
    const box = await claim.boundingBox();
    expect(box.x).toBeGreaterThanOrEqual(0);
    expect(box.x + box.width).toBeLessThanOrEqual(width);
  }
});

test('long server names and log lines wrap or scroll at 360', async ({ page }) => {
  await page.setViewportSize(viewport(360));
  await created(page, [FAILED]);
  const log = page.getByTestId('failure-log');
  await expect(log).toContainText(LONG_LOG_LINE, { timeout: 30_000 });
  // The long line wraps inside the log (or, if it does not, the log scrolls); nothing else moves sideways.
  const box = await log.evaluate((el) => ({ scroll: el.scrollWidth, client: el.clientWidth, overflow: getComputedStyle(el).overflowX, right: el.getBoundingClientRect().right }));
  expect(box.scroll <= box.client || ['auto', 'scroll'].includes(box.overflow), JSON.stringify(box)).toBe(true);
  expect(box.right).toBeLessThanOrEqual(360);
  // A tail is read from its end: the last line is in view.
  expect(await log.evaluate((el) => el.scrollTop + el.clientHeight >= el.scrollHeight - 1)).toBe(true);
  expect(await page.evaluate(textProblems)).toEqual([]);
  // The address fits.
  const address = await page.getByTestId('server-address').evaluate((el) => el.getBoundingClientRect().right);
  expect(address).toBeLessThanOrEqual(360);
});

test('long server url on the done screen wraps at 360', async ({ page }) => {
  await page.setViewportSize(viewport(360));
  await created(page, [status(['running']), doneStatus(SERVER_URL)]);
  await expect(page.getByTestId('done-server-url')).toHaveText(SERVER_URL, { timeout: 60_000 });
  const r = await page.getByTestId('done-server-url').evaluate((el) => el.getBoundingClientRect().right);
  expect(r).toBeLessThanOrEqual(360);
  const qr = await page.getByTestId('done-qr').evaluate((el) => el.getBoundingClientRect().right);
  expect(qr).toBeLessThanOrEqual(360);
  expect(await page.evaluate(textProblems)).toEqual([]);
});

