// SPDX-License-Identifier: AGPL-3.0-only
// The setup page in Chromium, Firefox and WebKit. The web server builds the page as a release
// would (a test version, a zero checksum) and serves setup/dist on 127.0.0.1; every provider
// and server request is answered by mock/providers.mjs.
import { defineConfig, devices } from '@playwright/test';

// Another port lets two checkouts run their e2e at once.
const PORT = Number(process.env.SETUP_E2E_PORT ?? 8791);
const RELEASE = 'v0.0.0-test';
// CI (scripts/ci-browsers.sh) names the commit: git in its container must not be asked.
const COMMIT = process.env.SETUP_COMMIT;
if (COMMIT !== undefined && !/^[0-9a-f]{40}$/.test(COMMIT)) throw new Error(`SETUP_COMMIT is not a sha: ${COMMIT}`);
const build = [
  'node ../build.mjs',
  `--release ${RELEASE}`,
  `--setup-sha256 ${'0'.repeat(64)}`,
  `--setup-url https://github.com/jagajaga/suslik/releases/download/${RELEASE}/setup.sh`,
  ...(COMMIT ? [`--commit ${COMMIT}`] : []),
].join(' ');

export default defineConfig({
  testDir: '.',
  testMatch: '*.spec.mjs',
  timeout: 120_000,
  expect: { timeout: 20_000 },
  fullyParallel: true,
  forbidOnly: Boolean(process.env.CI),
  retries: 0,
  reporter: [['list']],
  use: {
    baseURL: `http://127.0.0.1:${PORT}/`,
    timezoneId: 'Europe/Berlin',
    locale: 'en-GB',
    trace: 'retain-on-failure',
    // The animated background on headless software GL takes most of the CPU and makes every click
    // seconds slow; the flow does not depend on it. csp.spec draws it with motion on once.
    contextOptions: { reducedMotion: 'reduce' },
  },
  projects: [
    { name: 'chromium', use: { ...devices['Desktop Chrome'] } },
    { name: 'firefox', use: { ...devices['Desktop Firefox'] } },
    { name: 'webkit', use: { ...devices['Desktop Safari'] } },
  ],
  webServer: {
    command: `${build} && python3 -m http.server ${PORT} --bind 127.0.0.1 --directory ../dist`,
    url: `http://127.0.0.1:${PORT}/suslik-setup.html`,
    reuseExistingServer: false,
    stdout: 'ignore',
    stderr: 'pipe',
  },
});
