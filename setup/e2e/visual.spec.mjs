// SPDX-License-Identifier: AGPL-3.0-only
// The page's pixels at 360, 768, 1280 and 1920 px wide. Every state is screenshotted (normal and
// contrast-stretched 8x around the floor colour) into test-results/visual/ for a person to look
// at, and checked for what a person would otherwise have to catch: banding in the background,
// clipped glyphs, a card built by hand, and long strings that run off a phone screen.
// The background runs with motion and WebGL (software GL in headless Chromium), as users see it.
import { mkdirSync, writeFileSync } from 'node:fs';
import { join } from 'node:path';
import { expect, test } from '@playwright/test';
import { doneStatus, mockAll, mockKeyChecks, status } from './mock/providers.mjs';
import { bareBlocks, decodePng, edgeSharpness, encodePng, meanFlatRun, medianFlatRun, stretch } from './lib/pixels.mjs';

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

// The live background holds still while a test drives the page to a state, runs a few frames before
// each picture, and holds again. At 1920 px software GL draws ~5 Mpx 30 times a second, and a picture's
// viewport grows to the page's whole height: under CI load a click then sat 20 s in the renderer, the
// page's 15 s request timeout fired on the mocked token check ("The provider answered 0."), and the test
// waited out its 2 minutes for a form that never came (main, 2026-12-01); with the background left
// running for the pictures, page.setViewportSize waited out the 2 minutes behind its frames at 1920
// (18 tests, CI run 49265711988, 2026-12-14). Held, the page runs as in a background tab, which it
// supports (flow.spec), and costs next to nothing: one page at 1920 took 3.4 cores moving, 3.2 with only
// coaurora's frames held, 0.2 with its CSS animations paused too (2026-12-14). The pictures show a
// frame of the moving background, as users see it, drawn by the same code as every other frame.
// Held means both what moves the page for ever: the frames coaurora asks for, and the endless animations
// (look.css drifts a layer under the glass panes, and each of its frames has software GL blur every pane
// again). Only endless ones are paused, through the page's own animations (getAnimations), looked for
// every 100 ms so one that starts later is held too. A finite one (a fade, a slide) runs, and a step
// finishes it, so no picture shows one half way.
async function holdMotion(page) {
  await page.addInitScript(() => {
    const raf = window.requestAnimationFrame.bind(window);
    const endless = (a) => a.effect?.getComputedTiming().iterations === Infinity;
    const ours = new Set();   // the endless animations the hold paused (the page's own pauses are left alone)
    const holdEndless = () => {
      for (const a of document.getAnimations()) if (endless(a) && a.playState === 'running') { a.pause(); ours.add(a); }
    };
    const playEndless = () => { for (const a of ours) a.play(); ours.clear(); };
    const finishFinite = () => {
      for (const a of document.getAnimations()) if (!endless(a) && a.playState === 'running') try { a.finish(); } catch {}
    };
    let held = [];
    setInterval(() => { if (held !== null) holdEndless(); }, 100);
    window.requestAnimationFrame = (cb) => {
      if (held === null) return raf(cb);
      held.push(cb);
      return 0;
    };
    // Run what waits for a frame for `frames` frames, then hold again; resolves once the last frame is on
    // screen. A frame comes when the renderer is done with the one before, so a busy box draws the same
    // number of frames, only later. Counted in frames, never in time: a state that installs Playwright's
    // clock (silent, late) fakes performance.now, which a deadline then waited on for ever.
    window.__stepMotion = (frames) => new Promise((resolve) => {
      const queued = held ?? [];
      held = null;
      playEndless();
      for (const cb of queued) raf(cb);
      let left = frames;
      const tick = () => {
        if (--left > 0) return raf(tick);
        held = [];
        holdEndless();
        finishFinite();
        raf(() => raf(() => resolve()));
      };
      raf(tick);
    });
  });
}

// A frame of the background is the dear part: software GL took about 30 CPU seconds per frame at 1920,
// and the GPU process works them off for seconds after the step returns (2026-12-14: 32 s for one frame,
// 95 s for four, 36 s for the resize to the picture's height). coaurora draws from the clock, so even one
// frame shows the motion at some moment of it. A test steps one frame once it has reached its state, so
// what the page itself waits on runs; shoot() steps two at the picture's size, which a resize cleared.
async function stepMotion(page, frames = 2) {
  await page.evaluate((n) => window.__stepMotion?.(n), frames);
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

// Claude's sign-in before Create or the command: paste what Claude would show for this page's own sign-in.
async function signInEarly(page) {
  const state = new URL(await page.getByTestId('signin-early-open').getAttribute('href')).searchParams.get('state');
  await page.getByTestId('signin-early-code').fill(`Code_123#${state}`);
}

const BACKUP_KEY = 'K7M2 QX9P A1B2 C3D4 E5F6 G7H8 J9K2 L3M4';
const GOOGLE_LINK = SERVER_URL + '/api/v1/connect/google/from-setup?t=' + 'A'.repeat(43);

// Check token: the page checks a typed token by itself once typing stops (20 characters or more), and the button goes
// with that check; a button already gone is no failure (the region showing is what the callers wait for). The click is
// the button's own, at once: WebKit on a busy CI box took 3 to 7 s to perform a pointer click, and the 3 s limit that
// was then ignored left a short token (DigitalOcean's here) never checked (CI, 13 Dec). Nothing is left waiting that
// could click the button later, when a test comes back to this step.
async function checkToken(page) {
  const check = page.getByTestId('cloud-check');
  if (await check.count()) await check.evaluate((b) => b.click(), null, { timeout: 1_000 }).catch(() => {});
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
    await signInEarly(page);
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
    await created(page, [status(['done', 'done', 'done', 'running'])]);
    await expect(page.getByTestId('services-card')).toBeVisible();
  },
  'services-open': async (page) => {
    await created(page, [status(['done', 'done', 'done', 'running'])]);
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
    await expect(page.getByText('Suslik is installed. Finish Connect your services below', { exact: false })).toBeVisible({ timeout: 30_000 });
  },
  // a module the apps cannot add yet (its guide), and Fireflies with its key, connected
  'services-guide': async (page) => {
    await created(page, [status(['done', 'done', 'done', 'running'])]);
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
        'TRAVELPAYOUTS_TOKEN', 'WHATSAPP_DECRYPTION_KEY', 'TG_API_ID', 'TG_API_HASH', 'DEEPSEEK_API_KEY'] })] }));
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
    await created(page, () => (typed ? doneStatus(SERVER_URL, {}, { connect_links: { google: GOOGLE_LINK } }) : status(['done', 'done', 'done', 'running'])));
    await decideService(page, 'service-gmail-connect');
    await page.getByTestId('more-key-google-oauth-client-id').fill('123-example.apps.googleusercontent.com');
    await page.getByTestId('more-key-google-oauth-client-secret').fill('GOCSPX-' + 'x'.repeat(28));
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
  // Claude's sign-in before the command (Linux) and before Create (cloud).
  'linux-signin': async (page) => {
    await ready(page);
    await page.getByTestId('path-linux').click();
    await page.getByTestId('ai-choice-claude-subscription').click();
    await page.getByTestId('step-next').click();
    await page.getByTestId('owner-name').fill('Ada Example');
    await page.getByTestId('linux-continue').click();
    await page.getByTestId('linux-backups-continue').click();
    await expect(page.getByTestId('signin-early-open')).toBeVisible();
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
    await signInEarly(page);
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
    const signIn = { kind: 'sign-in', provider: 'claude-subscription', url: 'https://claude.ai/oauth/authorize?code=true&state=example', user_code: null, needs_code: true, expires: 1795001800 };
    await ready(page, await mockAll(page, { ip: IP, statuses: [status(['done', 'done', 'done', 'done', 'done', 'done', 'running'], { action: signIn })] }));
    await page.getByTestId('path-linux').click();
    await page.getByTestId('ai-choice-claude-subscription').click();
    await page.getByTestId('step-next').click();
    await page.getByTestId('owner-name').fill('Ada Example');
    await page.getByTestId('linux-continue').click();
    await page.getByTestId('linux-backups-continue').click();
    await signInEarly(page);
    await page.getByTestId('linux-signin-next').click();
    await page.getByTestId('linux-paste').locator('summary').click();
    await page.getByTestId('linux-server').fill(`https://k7m2qx-${IP.replaceAll('.', '-')}.sslip.io`);
    await expect(page.getByTestId('signin-url')).toBeVisible({ timeout: 60_000 });
  },
};

async function shoot(page, name) {
  mkdirSync(OUT, { recursive: true });
  await page.mouse.move(0, 0); // no hover state in the pictures
  // The whole page in one picture: a viewport as tall as the page, so the live background is laid
  // out for all of it, as a person scrolling sees it (a full-page capture shows the still aurora
  // under the page below the first screen; the test after the banding ones checks that).
  const size = page.viewportSize();
  for (let i = 0; i < 3; i++) {
    const tall = await page.evaluate(() => document.documentElement.scrollHeight);
    if (tall <= page.viewportSize().height) break;
    await page.setViewportSize({ width: size.width, height: tall });
    await page.waitForTimeout(500);
  }
  await stepMotion(page);
  // From the top: a field filled at the short viewport scrolled the page, and the page can still
  // be a few pixels taller than the grown viewport (its padding is in vh), so that scroll stayed
  // and cut the top of the picture (the mascot's head at y = 2 on the cloud form at 360).
  await page.evaluate(() => window.scrollTo(0, 0));
  const png = await page.screenshot({ animations: 'allow' });
  await page.setViewportSize(size);
  writeFileSync(join(OUT, `${name}.png`), png);
  const img = decodePng(png);
  writeFileSync(join(OUT, `${name}-x8.png`), encodePng({ ...img, rgba: stretch(img.rgba) }));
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
      await stepMotion(page, 1);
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
      await stepMotion(page, 1);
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
      await stepMotion(page, 1);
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
// (look.css html.liquid.light) under the liquid look's grain, stretched 8x from the pale floor.
// Measured, mean run, as shipped / with coaurora's dither and the grain both off (2026-12-02):
//   360: 1.22 / 2.64   768: 1.35 / 3.43   1280: 1.35 / 4.08   1920: 1.31 / 4.73
// median run: 1 everywhere as shipped, 2 everywhere without. Each mean limit is the geometric
// midpoint (margin x1.47 at 360, x1.59 at 768, x1.74 at 1280, x1.90 at 1920 on either side).
const MEDIAN_LIMIT = 2;
// The same strip with the grain hidden, so only coaurora's dither breaks the runs. Measured, mean run, as shipped /
// with the dither off (2026-12-14): 360: 1.87 / 2.63   768: 2.22 / 3.41   1280: 2.44 / 4.06   1920: 2.60 / 4.72;
// median run 1 everywhere as shipped, 2 everywhere without. Each limit is the geometric midpoint (x1.19 at 360,
// x1.24 at 768, x1.29 at 1280, x1.35 at 1920 on either side); the median alone also tells them apart.
const DITHER_MEAN_LIMIT = { 360: 2.22, 768: 2.75, 1280: 3.15, 1920: 3.50 };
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
    // The dither on its own: the grain hidden, the canvas alone must not band. The grain breaks the runs above
    // whether coaurora dithers or not, so without this a frame with the dither off passed them all.
    await page.evaluate(() => {
      const sheet = new CSSStyleSheet();
      sheet.replaceSync('html, html *, html::before, html::after, body::before, body::after { --grain: none !important; }');
      document.adoptedStyleSheets = [...document.adoptedStyleSheets, sheet];
    });
    await page.waitForTimeout(300);
    const bare = decodePng(await page.screenshot());
    expect.soft(medianFlatRun(bare.rgba, bare.width, bare.height, strip, 'columns'), `median flat run down columns at ${width}, grain hidden`).toBeLessThan(MEDIAN_LIMIT);
    expect.soft(meanFlatRun(bare.rgba, bare.width, bare.height, strip, 'columns'), `mean flat run down columns at ${width}, grain hidden`).toBeLessThan(DITHER_MEAN_LIMIT[width]);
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
      await stepMotion(page);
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

// The hold pauses only what moves for ever. A finite animation, as a fade-in on a new screen would be, is
// whole in the picture (paused with everything else, it was caught half way, here at the start of a
// minute's fade); an endless one stays paused while the page is held, and so costs nothing.
test('held motion: a finite fade-in is whole in the picture, an endless animation holds', async ({ page }) => {
  await page.setViewportSize(viewport(1280));
  await holdMotion(page);
  await ready(page);
  await page.evaluate(() => {
    const sheet = new CSSStyleSheet();
    sheet.replaceSync('@keyframes e2e-fade { from { opacity: 0 } } @keyframes e2e-spin { to { transform: rotate(360deg) } }'
      + ' .e2e-fade { animation: e2e-fade 60s linear } .e2e-spin { animation: e2e-spin 60s linear infinite }');
    document.adoptedStyleSheets = [...document.adoptedStyleSheets, sheet];
    document.querySelector('h1').classList.add('e2e-fade');
    document.querySelector('footer').classList.add('e2e-spin');
  });
  const state = (selector) => page.evaluate((s) => document.querySelector(s).getAnimations().map((a) => a.playState).join(), selector);
  await expect.poll(() => state('footer'), { message: 'the endless animation is paused while held' }).toBe('paused');
  await stepMotion(page, 1);
  expect(await page.evaluate(() => getComputedStyle(document.querySelector('h1')).opacity), 'the fade-in is whole').toBe('1');
  expect(await state('footer'), 'the endless animation is held again after the step').toBe('paused');
});

// A state that installs Playwright's clock and runs it on (silent, late): a step still ends. Its fake
// performance.now ran minutes ahead of the real frames, and a step waiting on it never did.
test('held motion: a step ends under an installed clock run minutes ahead', async ({ page }) => {
  test.setTimeout(60_000);
  await page.setViewportSize(viewport(1280));
  await holdMotion(page);
  await page.clock.install();
  await ready(page);
  await page.clock.fastForward('10:00');
  await stepMotion(page, 1);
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

