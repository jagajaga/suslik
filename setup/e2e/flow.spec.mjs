// SPDX-License-Identifier: AGPL-3.0-only
// The whole page flow against mocked providers and a mocked new server (mock/providers.mjs).
// Every test also checks that each request the page made went to an allowed host.
import { execFileSync } from 'node:child_process';
import { expect, test as base } from '@playwright/test';
import { BACKUP_SSH_KEY, BAD_KEY_MARK, DEFAULT_PAGE_ORIGIN, KEY_CHECK_HOSTS, PROVIDER_HOSTS, RELAY_HOST, doneStatus, mockAll, namePrefixOf, readCloudConfig, setupCodeOf, status } from './mock/providers.mjs';

const HZ_TOKEN = 'hz-example-token-0001';
const DO_TOKEN = 'dop_v1_example0001';
const KEY_A = 'sk-ant-api03-' + 'A1b2C3d4'.repeat(5);
const NAME = 'Ada Example';
const TZ = 'Europe/Berlin';
const PAIR = 'K7M2QX9P';
const CODE_RE = /^[A-Z2-7]{52}$/;

// The new server only under its own name, <prefix>-<dashed ip>, the prefix its cloud-init or setup.sh gave it.
// Besides: each key's own service, to check it before it is used, and the relay a Linux machine reports through.
const allowed = (host, label) => PROVIDER_HOSTS.includes(host) || KEY_CHECK_HOSTS.includes(host) || host === RELAY_HOST
  || host === `${label}.sslip.io` || host === `${label}.nip.io`;
// Each provider's token goes to that provider's API and nowhere else.
// (Hetzner's two: its Cloud API and its Storage Box API, where the page makes a box for backups)
const TOKEN_HOSTS = [[HZ_TOKEN, ['api.hetzner.cloud', 'api.hetzner.com']], [DO_TOKEN, ['api.digitalocean.com']]];

const test = base.extend({
  mocks: async ({ page }, use) => {
    const made = [];
    await use(async (opts) => {
      const m = await mockAll(page, opts);
      made.push(m);
      return m;
    });
    for (const m of made) {
      for (const r of m.log) {
        expect(m.labels().some((l) => allowed(r.host, l)), r.url).toBe(true);
        const all = r.url + JSON.stringify(r.headers) + r.body;
        for (const [token, hosts] of TOKEN_HOSTS) if (all.includes(token)) expect(hosts, `${r.url} carries a token of ${hosts[0]}`).toContain(r.host);
        // The Anthropic key is checked at Anthropic only; no other service and never the relay sees it.
        if (all.includes(KEY_A)) expect(KEY_CHECK_HOSTS.filter((h) => h !== 'api.anthropic.com').concat(RELAY_HOST), r.url).not.toContain(r.host);
        if (r.host === RELAY_HOST) expect(r.method, r.url).toBe('GET');
      }
    }
  },
});

// Steps 1 and 2 of a path (steps.js): the AI and its key, then the name; `next` is step 2's button
// (step-next on the cloud path, linux-continue on the Linux one, which then takes the Backups step's
// default, "Later, in the app", unless `backups` names another choice).
async function fillAi(page, { limit, next = 'step-next', backups } = {}) {
  await page.getByTestId('ai-choice-anthropic-key').click();
  await page.getByTestId('ai-anthropic-key').fill(KEY_A);
  if (limit) await page.getByTestId('ai-monthly-limit').fill(limit);
  await page.getByTestId('step-next').click();
  await page.getByTestId('owner-name').fill(NAME);
  await expect(page.getByTestId('owner-tz')).toHaveValue(TZ);
  await page.getByTestId(next).click();
  if (next === 'linux-continue') {
    if (backups) await page.getByTestId('backup-choice-' + backups).click();
    await page.getByTestId('linux-backups-continue').click();
  }
}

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

async function cloudReady(page, m, provider, token, ai = {}) {
  await m.open();
  await expect(page.locator('html')).toHaveAttribute('data-gate', 'ready');
  await page.getByTestId('path-cloud').click();
  await fillAi(page, ai);
  await page.getByTestId('provider-' + provider).click();
  await page.getByTestId('cloud-token').fill(token);
  await checkToken(page);
  await expect(page.getByTestId('cloud-region')).toBeVisible();
  if (!ai.backups) await page.getByTestId('backup-choice-none').click();
}

async function hetznerCreated(page, mocks, opts = {}) {
  const m = await mocks(opts);
  await cloudReady(page, m, 'hetzner', HZ_TOKEN, { limit: '50' });
  await page.getByTestId('cloud-create').click();
  await expect(page.getByTestId('server-address')).toHaveText(m.ip);
  return m;
}

const lines = (text) => text.split('\n').filter((l) => l !== '').sort();
const codeOf = (runcmd) => setupCodeOf(runcmd);

function decodeQr(png) {
  return execFileSync('zbarimg', ['--raw', '-q', png], { encoding: 'utf8' }).trim();
}

test('hetzner happy path', async ({ page, mocks }, info) => {
  const m = await hetznerCreated(page, mocks, {
    statuses: [status(['running']), status(['done', 'done', 'running']), doneStatus('https://203-0-113-7.sslip.io')],
  });
  await expect(page.getByTestId('progress-step-boot')).toHaveAttribute('data-state', /running|done/);
  await expect(page.getByTestId('done')).toBeVisible({ timeout: 60_000 });

  const create = m.requests('POST', '/v1/servers');
  expect(create).toHaveLength(1);
  const body = JSON.parse(create[0].body);
  expect(body.name).toMatch(/^suslik-[a-z0-9]{4}$/);
  expect(body.image).toBe('ubuntu-24.04');
  expect(body.labels).toEqual({ suslik: 'setup' });
  const cc = readCloudConfig(body.user_data);
  // The install's name prefix: the server is <prefix>-203-0-113-7.sslip.io, and the page polls that name.
  const prefix = namePrefixOf(body.user_data);
  expect(prefix).toMatch(/^[a-z2-7]{6}$/);
  expect(lines(cc.answers)).toEqual(lines([
    `OWNER_NAME="${NAME}"`, `OWNER_TZ="${TZ}"`, 'AI_PROVIDER="anthropic-key"', `ANTHROPIC_API_KEY="${KEY_A}"`, 'AI_MONTHLY_LIMIT_USD="50"', 'MEMORY_IMPORT_CAP="5/day"',
    `SETUP_PAGE_ORIGIN="${DEFAULT_PAGE_ORIGIN}"`, `SUSLIK_NAME_PREFIX="${prefix}"`, 'SETUP_KEYS="yes"',
  ].join('\n')));
  expect(cc.runcmd).toContain("curl -fsSL --retry 3 'https://github.com/jagajaga/suslik/releases/download/v0.0.0-test/setup.sh'");
  // a cloud server: setup.sh hardens it, and a setup that stops before the server can answer switches it off
  expect(cc.runcmd).toContain('&& SUSLIK_CLOUD_SERVER=1 sh /root/suslik-setup.sh ');
  expect(cc.runcmd).toMatch(/ \|\| \{ echo '[^']+'; poweroff; \}"\]$/);
  expect(body.user_data).toMatch(/\nssh_pwauth: false\n$/);
  expect(cc.runcmd).toContain(`echo '${'0'.repeat(64)}  /root/suslik-setup.sh' | sha256sum -c -`);
  const code = codeOf(cc.runcmd);
  expect(code).toMatch(CODE_RE);
  expect(cc.answers).not.toContain(code);
  expect(cc.answers).not.toContain('SETUP_CODE');
  // The setup code goes to the new server as X-Setup-Code and is shown nowhere on the page.
  const polls = m.requests('GET', '/setup/status');
  expect(polls.length).toBeGreaterThanOrEqual(3);
  for (const p of polls) expect(p.headers['x-setup-code']).toBe(code);
  for (const p of polls) expect(p.host).toMatch(new RegExp(`^${prefix}-203-0-113-7\\.(sslip|nip)\\.io$`));
  expect(await page.locator('body').innerText()).not.toContain(code);

  await expect(page.getByTestId('done-server-url')).toHaveText('https://203-0-113-7.sslip.io');
  const png = info.outputPath('done-qr.png');
  await page.getByTestId('done-qr').screenshot({ path: png });
  expect(decodeQr(png)).toBe(`https://203-0-113-7.sslip.io/pair?code=${PAIR}`);
  await expect(page.getByTestId('done-pair-link')).toHaveAttribute('href', `suslik://pair?server=${encodeURIComponent('https://203-0-113-7.sslip.io')}&code=${PAIR}`);
});

test('digitalocean droplet gets its ip on a later poll', async ({ page, mocks }) => {
  const m = await mocks({ ip: '198.51.100.23', dropletIpAfter: 1, statuses: [doneStatus('https://198-51-100-23.sslip.io')] });
  await cloudReady(page, m, 'digitalocean', DO_TOKEN);
  await page.getByTestId('cloud-create').click();
  await expect(page.getByTestId('progress-step-waiting')).toBeVisible();
  await expect(page.getByTestId('server-address')).toHaveCount(0);
  await expect(page.getByTestId('server-address')).toHaveText('198.51.100.23', { timeout: 40_000 });
  await expect(page.getByTestId('done')).toBeVisible({ timeout: 40_000 });
  const body = JSON.parse(m.requests('POST', '/v2/droplets')[0].body);
  expect(body.image).toBe('ubuntu-24-04-x64');
  expect(body.tags).toEqual(['suslik']);
  expect(m.requests('GET', '/v2/droplets/' + m.serverId).length).toBeGreaterThanOrEqual(2);
  const polls = m.requests('GET', '/setup/status');
  expect(polls.length).toBeGreaterThan(0);
  for (const p of polls) expect(p.addressShown).toBe(true);
});

test('failure shows log tail, delete sends DELETE and warns about backup charges', async ({ page, mocks }) => {
  const failed = status(['done', 'done', 'done', 'done', 'failed'], {
    failed: { step: 'install', message: 'The installer stopped.', log_tail: 'line 1\nE: example failure [hidden]' },
  });
  const m = await hetznerCreated(page, mocks, { statuses: [failed] });
  await expect(page.getByTestId('failure')).toBeVisible({ timeout: 30_000 });
  await expect(page.getByTestId('failure-step')).toHaveText('Installing');
  await expect(page.getByTestId('failure-log')).toContainText('E: example failure [hidden]');
  await page.getByTestId('failure-delete-server').click();
  const name = m.created().name;
  await page.getByRole('button', { name: 'Delete ' + name }).click();
  await expect(page.getByText('Server deleted. Backup storage may still be billed separately.')).toBeVisible();
  expect(m.requests('DELETE', '/v1/servers/' + m.serverId)).toHaveLength(1);
  expect(await page.evaluate(() => localStorage.getItem('suslik-setup'))).toBeNull();
  await expect(page.getByRole('heading', { name: 'Setup stopped' })).toBeVisible();
  await expect(page.locator('.step-count')).toHaveText('Step 4 of 5 · stopped');
});

// A key the provider refused on a cloud server (failed.retry "answers"). The server took its first answers in its
// cloud-init and asks the page for new ones: the person types the key again and the same server goes on. Nothing is
// deleted, no second server is made, and the new key goes only to that server.
test('cloud key refused: enter a new key, the same server goes on', async ({ page, mocks }) => {
  const KEY_B = 'sk-ant-api03-' + 'Z9y8X7w6'.repeat(5);
  const count = (log, path) => log.filter((r) => r.method === 'POST' && r.url.endsWith(path)).length;
  const refused = { step: 'install', message: 'Anthropic did not accept this API key. Copy it again, all of it, or make a new one, and enter it again.', log_tail: 'checking the Anthropic API key: HTTP 401', retry: 'answers' };
  const m = await hetznerCreated(page, mocks, {
    statuses: (log) => {
      const answers = count(log, '/setup/answers'), retries = count(log, '/setup/retry');
      if (retries === 0) return status(['done', 'done', 'done', 'done', 'failed'], { failed: refused });
      if (answers === 0) return status(['done', 'done', 'done', 'done', 'running'], { action: { kind: 'answers' } });
      return doneStatus('https://203-0-113-7.sslip.io');
    },
  });
  await expect(page.getByTestId('failure')).toBeVisible({ timeout: 30_000 });
  await expect(page.getByText(refused.message)).toBeVisible();
  // the plain sentence is enough: the log line waits under a closed "Details"
  await expect(page.getByTestId('failure-log')).toBeHidden();
  await page.getByTestId('failure-details').locator('summary').click();
  await expect(page.getByTestId('failure-log')).toHaveText(refused.log_tail);
  await expect(page.getByTestId('failure-retry')).toHaveCount(0);
  await expect(page.getByText('This server stays: enter the key again, or another one, and send it. Or delete the server and start over.')).toBeVisible();
  await expect(page.getByTestId('failure-delete-server')).toBeVisible();
  await page.getByTestId('failure-change').click();
  await expect(page.getByTestId('answers-again')).toBeVisible();
  await page.getByTestId('ai-anthropic-key').fill(KEY_B);
  await page.getByTestId('answers-resend').click();
  await expect(page.getByTestId('done')).toBeVisible({ timeout: 60_000 });
  expect(m.requests('POST', '/v1/servers')).toHaveLength(1);
  expect(m.requests('DELETE', '/v1/servers/' + m.serverId)).toHaveLength(0);
  expect(m.requests('POST', '/setup/retry')).toHaveLength(1);
  const posted = m.requests('POST', '/setup/answers');
  expect(posted).toHaveLength(1);
  expect(posted[0].host).toBe(`${m.label()}.sslip.io`);
  expect(posted[0].body).toContain(`ANTHROPIC_API_KEY="${KEY_B}"`);
  expect(posted[0].body).not.toContain('SETUP_PAGE_ORIGIN');
  // the new key went to the server, and before that to Anthropic's own check only
  for (const r of m.log) if (r !== posted[0] && r.host !== 'api.anthropic.com') expect(r.url + JSON.stringify(r.headers) + r.body).not.toContain(KEY_B);
});

// Deleting a server ends its setup: nothing spins any more, and "Start again" opens the first step.
test('after Delete server nothing spins and Start again opens the first step', async ({ page, mocks }) => {
  await page.clock.install();
  const m = await hetznerCreated(page, mocks, { statuses: ['abort'] });
  await page.clock.fastForward('21:00');
  await expect(page.getByTestId('failure')).toHaveAttribute('data-kind', 'unanswered', { timeout: 30_000 });
  await page.getByTestId('failure-delete-server').click();
  await page.getByRole('button', { name: 'Delete ' + m.created().name }).click();
  await expect(page.getByText('Server deleted. Backup storage may still be billed separately.')).toBeVisible();
  await expect(page.locator('.progress-steps li[data-state="running"]')).toHaveCount(0);
  await expect(page.getByTestId('progress-step-waiting')).not.toHaveAttribute('data-state', 'running');
  const spinning = await page.locator('.progress-steps li').evaluateAll((lis) => lis.filter((li) => getComputedStyle(li, '::before').animationName !== 'none').length);
  expect(spinning).toBe(0);
  await page.getByTestId('progress-start-again').click();
  await expect(page.getByTestId('ai-choice-anthropic-key')).toBeVisible();
  await expect(page.getByTestId('failure')).toHaveCount(0);
});

// The tab keeps the token (vault.js): a reload after Create carries on with the same server, nothing typed again.
test('reload after create resumes by itself, with no token typed', async ({ page, mocks }) => {
  const m = await hetznerCreated(page, mocks, { statuses: (log, n) => (n < 2 ? status(['running']) : status(['done', 'done', 'running'])) });
  const code = setupCodeOf(JSON.parse(m.requests('POST', '/v1/servers')[0].body).user_data);
  const dialogs = [];
  page.on('dialog', (d) => { dialogs.push(d.type()); d.accept(); });
  const before = m.log.length;
  await page.reload();
  expect(dialogs).toContain('beforeunload');
  await expect(page.getByTestId('server-address')).toHaveText(m.ip);
  await expect(page.getByTestId('cloud-token')).toHaveCount(0);
  await expect(page.getByTestId('cloud-create')).toHaveCount(0);
  const after = m.log.slice(before);
  expect(after.some((r) => r.method === 'GET' && new URL(r.url).pathname === '/v1/servers/' + m.serverId)).toBe(true);
  // The resumed polls carry the original setup code (the mock answers 403 to any other) and the
  // progress moves on.
  await expect(page.getByTestId('progress-step-fetch')).toHaveAttribute('data-state', 'running', { timeout: 30_000 });
  const resumedPolls = m.log.slice(before).filter((r) => r.method === 'GET' && r.url.endsWith('/setup/status'));
  expect(resumedPolls.length).toBeGreaterThan(0);
  for (const p of resumedPolls) expect(p.headers['x-setup-code']).toBe(code);
  expect(m.requests('POST', '/v1/servers')).toHaveLength(1);
});

// A new tab keeps nothing of the old one (sessionStorage): the token is asked for again, to resume or to delete.
async function inNewTab(page) {
  page.on('dialog', (d) => d.accept());
  await page.evaluate(() => sessionStorage.clear());
  await page.reload();
}

test('closing the tab after create and opening the page again offers resume and delete', async ({ page, mocks }) => {
  const m = await hetznerCreated(page, mocks, { statuses: [status(['running'])] });
  const name = m.created().name;
  const again = await page.context().newPage();
  page.on('dialog', (d) => d.accept());
  await page.close({ runBeforeUnload: false });
  const m2 = await mockAll(again, { statuses: [status(['running'])] });
  await m2.open();
  await expect(again.getByTestId('cloud-resume')).toBeVisible();
  await expect(again.getByText('A server named ' + name + ' was created for this setup')).toBeVisible();
  const record = JSON.parse(await again.evaluate(() => localStorage.getItem('suslik-setup')));
  expect(Object.keys(record).sort()).toEqual(['createdAt', 'namePrefix', 'provider', 'serverId', 'serverName', 'setupCode']);
  // the name prefix the cloud-init gave the server: a resumed page polls that name
  expect(record.namePrefix).toBe(namePrefixOf(m.created().user_data));
  expect(JSON.stringify(record)).not.toContain(HZ_TOKEN);
  expect(JSON.stringify(record)).not.toContain(KEY_A);
});

test('deletion after opening a new tab waits for confirmation and warns about separate storage billing', async ({ page, mocks }) => {
  const m = await hetznerCreated(page, mocks, { statuses: [status(['running'])] });
  await inNewTab(page);
  await page.getByTestId('cloud-token').fill(HZ_TOKEN);
  await page.getByTestId('cloud-delete').click();
  await expect(page.getByTestId('cloud-delete-confirm')).toBeVisible();
  expect(m.requests('DELETE', '/v1/servers/' + m.serverId)).toHaveLength(0);
  await page.getByTestId('cloud-delete-confirm').click();
  await expect(page.getByText('Server deleted. Backup storage may still be billed separately.')).toBeVisible();
  expect(m.requests('DELETE', '/v1/servers/' + m.serverId)).toHaveLength(1);
  expect(m.requests('POST', '/v1/servers')).toHaveLength(1);
  expect(await page.evaluate(() => localStorage.getItem('suslik-setup'))).toBeNull();
  await expect(page.getByTestId('provider-hetzner')).toBeVisible();
});

test('a page served from its own https origin names it in the answers and the server accepts it', async ({ page, mocks }) => {
  const origin = 'https://setup.example.test';
  const m = await hetznerCreated(page, mocks, { pageOrigin: origin, statuses: [status(['running']), doneStatus('https://203-0-113-7.sslip.io')] });
  await expect(page.getByTestId('done')).toBeVisible({ timeout: 60_000 });
  const answers = readCloudConfig(JSON.parse(m.requests('POST', '/v1/servers')[0].body).user_data).answers;
  expect(answers).toContain(`SETUP_PAGE_ORIGIN="${origin}"\n`);
  const polls = m.requests('GET', '/setup/status');
  expect(polls.length).toBeGreaterThan(0);
  for (const p of polls) expect(p.origin).toBe(origin);
});

test('double click create sends one POST', async ({ page, mocks }) => {
  const m = await mocks({ statuses: [status(['running'])] });
  await cloudReady(page, m, 'hetzner', HZ_TOKEN);
  await page.getByTestId('cloud-create').dblclick();
  await expect(page.getByTestId('server-address')).toHaveText(m.ip);
  await page.waitForTimeout(500);
  expect(m.requests('POST', '/v1/servers')).toHaveLength(1);
});

// The create is made but its answer is lost, or the provider answers badly: one POST, the saved
// record keeps its name and setup code, and the page finds the server by that name and polls it
// with that code.
for (const [why, createFails] of [['a lost answer', ['abort']], ['a 503', [503]], ['an unreadable 201', ['garbage']]]) {
  test(`${why} to the create finds the server by name, never creates twice`, async ({ page, mocks }) => {
    const m = await mocks({ createFails, findEmpty: 1, statuses: [status(['running'])] });
    await cloudReady(page, m, 'hetzner', HZ_TOKEN);
    await page.getByTestId('cloud-create').click();
    // While the server may exist the page names it and offers no second Create.
    await expect(page.getByText('looking for it by name')).toBeVisible();
    await expect(page.getByTestId('cloud-create')).toHaveCount(0);
    await expect(page.getByTestId('server-address')).toHaveText(m.ip, { timeout: 30_000 });
    const posts = m.requests('POST', '/v1/servers');
    expect(posts).toHaveLength(1);
    const sent = JSON.parse(posts[0].body);
    const code = setupCodeOf(sent.user_data);
    const record = JSON.parse(await page.evaluate(() => localStorage.getItem('suslik-setup')));
    expect(record.serverName).toBe(sent.name);
    expect(record.setupCode).toBe(code);
    const finds = m.requests('GET', '/v1/servers').filter((r) => new URL(r.url).searchParams.get('name') === sent.name);
    expect(finds.length).toBeGreaterThan(0);
    await expect.poll(() => m.requests('GET', '/setup/status').length, { timeout: 30_000 }).toBeGreaterThan(0);
    for (const p of m.requests('GET', '/setup/status')) expect(p.headers['x-setup-code']).toBe(code);
    expect(m.requests('POST', '/v1/servers')).toHaveLength(1);
  });
}

// The token stops working while a lost create is looked up: the page stops looking and asks for
// a token, then resumes by name with the same record; a lookup that finds nothing yet says so.
test('a 401 while looking for a lost create asks for a token and resumes by name', async ({ page, mocks }) => {
  const m = await mocks({ createFails: ['abort'], findRefused: 1, findEmpty: 1, statuses: [status(['running'])] });
  await cloudReady(page, m, 'hetzner', HZ_TOKEN);
  await page.getByTestId('cloud-create').click();
  await expect(page.getByText('Paste a new one to keep looking for')).toBeVisible({ timeout: 30_000 });
  await expect(page.getByText('looking for it by name')).toHaveCount(0);
  await expect(page.getByText('may have been created for this setup')).toBeVisible();
  const record = JSON.parse(await page.evaluate(() => localStorage.getItem('suslik-setup')));
  const finds = () => m.requests('GET', '/v1/servers').filter((r) => new URL(r.url).searchParams.get('name') === record.serverName).length;
  const stopped = finds();
  await page.waitForTimeout(6_000); // longer than a lookup tick
  expect(finds()).toBe(stopped);
  await page.getByTestId('cloud-token').fill(HZ_TOKEN);
  await page.getByTestId('cloud-resume').click();
  await expect(page.getByText('may still exist and be billed to you. The page keeps looking for it by name')).toBeVisible();
  await expect(page.getByText('did not confirm')).toHaveCount(0);
  await expect(page.getByTestId('server-address')).toHaveText(m.ip, { timeout: 30_000 });
  expect(m.requests('POST', '/v1/servers')).toHaveLength(1);
  expect(JSON.parse(await page.evaluate(() => localStorage.getItem('suslik-setup'))).setupCode).toBe(record.setupCode);
});

test('back from one provider to another sends the token only to the one picked last', async ({ page, mocks }) => {
  const m = await mocks();
  await m.open();
  await expect(page.locator('html')).toHaveAttribute('data-gate', 'ready');
  await page.getByTestId('path-cloud').click();
  await fillAi(page);
  await page.getByTestId('provider-hetzner').click();
  await page.getByRole('button', { name: 'Back', exact: true }).click();
  await page.getByTestId('provider-digitalocean').click();
  await page.getByTestId('cloud-token').fill(DO_TOKEN);
  await checkToken(page);
  await expect(page.getByTestId('cloud-region')).toBeVisible();
  expect(m.log.some((r) => r.host === 'api.digitalocean.com' && r.headers.authorization === 'Bearer ' + DO_TOKEN)).toBe(true);
  expect(m.log.filter((r) => r.host === 'api.hetzner.cloud')).toHaveLength(0);
});

test('the AI step says where the key goes on each path', async ({ page, mocks }) => {
  const m = await mocks();
  await m.open();
  await page.getByTestId('path-cloud').click();
  await expect(page.getByText('Your key goes to its provider to be checked, then only to your new server, inside its setup data, which your cloud provider also keeps.')).toBeVisible();
  await page.getByTestId('step-back').click();
  await page.getByTestId('path-linux').click();
  await expect(page.getByText('Your key goes to its provider to be checked, then only to your new server.')).toBeVisible();
});

test('another provider after a pick still shows the cloud-init', async ({ page, mocks }) => {
  const m = await mocks();
  await m.open();
  await page.getByTestId('path-cloud').click();
  await fillAi(page);
  await page.getByTestId('provider-hetzner').click();
  await page.getByRole('button', { name: 'Back', exact: true }).click();
  await page.getByTestId('provider-other').click();
  await page.getByTestId('backup-choice-none').click();
  await page.getByTestId('cloud-init-show').click();
  await expect(page.getByTestId('cloud-init')).toContainText('#cloud-config');
  for (const r of m.log) expect(r.host).toBe('api.anthropic.com');
});

test('a token with a stray space works; one with a character no token has says so', async ({ page, mocks }) => {
  const m = await mocks();
  await m.open();
  await page.getByTestId('path-cloud').click();
  await fillAi(page);
  await page.getByTestId('provider-hetzner').click();
  await page.getByTestId('cloud-token').fill('hz example!');
  await page.getByTestId('cloud-check').click();
  await expect(page.getByText('A provider token has only letters, digits')).toBeVisible();
  await expect(page.getByTestId('cloud-check')).toBeVisible();
  await page.getByTestId('cloud-token').fill(HZ_TOKEN + ' ');
  await checkToken(page);
  await expect(page.getByTestId('cloud-region')).toBeVisible();
});

// A pasted token is checked once typing stops, with no click.
test('a pasted token is checked by itself', async ({ page, mocks }) => {
  const m = await mocks();
  await m.open();
  await page.getByTestId('path-cloud').click();
  await fillAi(page);
  await page.getByTestId('provider-hetzner').click();
  await page.getByTestId('cloud-token').fill(HZ_TOKEN);
  await expect(page.getByTestId('cloud-region')).toBeVisible();
  expect(m.requests('GET', '/v1/locations').length).toBeGreaterThan(0);
  await expect(page.getByTestId('cloud-check')).toHaveCount(0);
});

test('delete in a new tab, then a new server can be created', async ({ page, mocks }) => {
  test.slow(); // two whole servers' worth of steps: WebKit on the loaded box took over 2 minutes (14 Dec)
  const m = await hetznerCreated(page, mocks, { statuses: [status(['running'])] });
  await inNewTab(page);
  await page.getByTestId('cloud-token').fill(HZ_TOKEN);
  await page.getByTestId('cloud-delete').click();
  await expect(page.getByTestId('cloud-delete-confirm')).toBeVisible();
  expect(m.requests('DELETE', '/v1/servers/' + m.serverId)).toHaveLength(0);
  await page.getByTestId('cloud-delete-confirm').click();
  await expect(page.getByText('Server deleted. Backup storage may still be billed separately.')).toBeVisible();
  await page.getByTestId('provider-hetzner').click();
  await page.getByTestId('cloud-token').fill(HZ_TOKEN);
  await checkToken(page);
  await expect(page.getByTestId('cloud-region')).toBeVisible();
  // after a reload the answers are typed again: back to them, then on to the server step as it was
  await page.getByTestId('path-back').click();
  await page.getByTestId('step-back').click();
  await fillAi(page);
  await page.getByTestId('backup-choice-none').click();
  await page.getByTestId('cloud-create').click();
  await expect.poll(() => m.requests('POST', '/v1/servers').length).toBe(2);
});

test('a key or limit cleared after a refused create is not in the next one', async ({ page, mocks }) => {
  const KEY_O = 'sk-proj-' + 'Z9y8X7w6'.repeat(4);
  const m = await mocks({ createFails: [422], statuses: [status(['running'])] });
  await m.open();
  await expect(page.locator('html')).toHaveAttribute('data-gate', 'ready');
  await page.getByTestId('path-cloud').click();
  await page.getByTestId('ai-choice-openai-key').click();
  await page.getByTestId('ai-openai-key').fill(KEY_O);
  await page.getByTestId('ai-monthly-limit').fill('50');
  await page.getByTestId('step-next').click();
  await page.getByTestId('owner-name').fill(NAME);
  await page.getByTestId('step-next').click();
  await page.getByTestId('provider-hetzner').click();
  await page.getByTestId('cloud-token').fill(HZ_TOKEN);
  await checkToken(page);
  await page.getByTestId('backup-choice-none').click();
  await page.getByTestId('cloud-create').click();
  await expect(page.getByText('This size is not available in this region right now.')).toBeVisible();
  const first = readCloudConfig(JSON.parse(m.requests('POST', '/v1/servers')[0].body).user_data).answers;
  expect(first).toContain(`OPENAI_API_KEY="${KEY_O}"`);
  expect(first).toContain('AI_MONTHLY_LIMIT_USD="50"');
  // Claude's subscription: no limit asked; the optional OpenAI key cleared. Back two steps, and on.
  await page.getByTestId('path-back').click();
  await page.getByTestId('step-back').click();
  await page.getByTestId('ai-choice-claude-subscription').click();
  await page.getByTestId('ai-openai-key').fill('');
  await page.getByTestId('step-next').click();
  await page.getByTestId('step-next').click();
  await expect(page.getByTestId('cloud-create')).toBeEnabled();
  await expect(page.getByTestId('signin-early')).toHaveCount(0);
  await page.getByTestId('cloud-create').click();
  await expect(page.getByTestId('server-address')).toHaveText(m.ip);
  const posts = m.requests('POST', '/v1/servers');
  expect(posts).toHaveLength(2);
  const second = readCloudConfig(JSON.parse(posts[1].body).user_data).answers;
  expect(lines(second)).toEqual(lines([
    `OWNER_NAME="${NAME}"`, `OWNER_TZ="${TZ}"`, 'AI_PROVIDER="claude-subscription"', 'MEMORY_IMPORT_CAP="20%"', `SETUP_PAGE_ORIGIN="${DEFAULT_PAGE_ORIGIN}"`,
    `SUSLIK_NAME_PREFIX="${namePrefixOf(JSON.parse(posts[1].body).user_data)}"`, 'SETUP_KEYS="yes"',
  ].join('\n')));
});

// A server that never answers: after 20 minutes the panel names the step it stalled in (here the
// page's own wait for a first answer) and shows the page's log, with the delete offer.
test('a server that never answers: the failure panel names the wait and shows the page log', async ({ page, mocks }) => {
  await page.clock.install();
  const m = await hetznerCreated(page, mocks, { statuses: ['abort'] });
  await expect(page.getByTestId('progress-step-waiting')).toBeVisible();
  // a few polls the server leaves unanswered, then the rest of the 20 minutes
  for (let i = 0; i < 3; i++) {
    const asked = m.requests('GET', '/setup/status').length;
    await page.clock.runFor(6000);
    await expect.poll(() => m.requests('GET', '/setup/status').length).toBeGreaterThan(asked);
  }
  await page.clock.fastForward('21:00');
  await expect(page.getByTestId('failure')).toHaveAttribute('data-kind', 'unanswered', { timeout: 30_000 });
  await expect(page.getByTestId('failure')).toContainText('The server has not answered for 20 minutes.');
  await expect(page.getByTestId('failure-step')).toHaveText('Waiting for an answer');
  await expect(page.getByTestId('failure-step')).toHaveAttribute('data-step', 'waiting');
  const log = await page.getByTestId('failure-log').innerText();
  expect(log).toMatch(new RegExp(`^\\+0:00 Server ${m.created().name} at 203\\.0\\.113\\.7\\n\\+0:\\d\\d No answer from the server \\(\\d+ times, the last at \\+\\d+:\\d\\d\\)$`));
  await expect(page.getByTestId('failure-delete-server')).toBeVisible();
});

// A server whose setup stopped before it could answer switches itself off (its cloud-init); the page
// learns it from the provider within a few polls, says so, and Try again deletes it and makes a new
// one with the same answers (a new name and setup code), whose setup then finishes.
test('a server that switches itself off: the page says so at once, and Try again makes a new one', async ({ page, mocks }) => {
  const creates = (log) => log.filter((r) => r.method === 'POST' && new URL(r.url).pathname === '/v1/servers').length;
  const m = await hetznerCreated(page, mocks, {
    offAfter: 1,
    statuses: (log) => (creates(log) < 2 ? 'abort' : doneStatus('https://203-0-113-7.sslip.io')),
  });
  const first = m.created();
  const shownAt = Date.now();
  await expect(page.getByTestId('failure')).toHaveAttribute('data-kind', 'stopped', { timeout: 30_000 });
  // within a minute of the server being off, without any 20-minute wait
  expect(Date.now() - shownAt).toBeLessThan(60_000);
  await expect(page.getByTestId('failure-step')).toHaveText('Switched off');
  // the card says setup stopped: no time, no "keep this tab open"
  await expect(page.getByRole('heading', { name: 'Setup stopped' })).toBeVisible();
  await expect(page.getByRole('heading', { name: 'Setting up your server' })).toHaveCount(0);
  await expect(page.locator('.step-count')).toHaveText('Step 4 of 5 · stopped');
  // the wait is over: a stopped mark and the reason, no spinner, no minutes
  await expect(page.getByTestId('progress-step-waiting')).toHaveAttribute('data-state', 'failed');
  await expect(page.getByTestId('progress-step-waiting').locator('small')).toHaveText('switched off');
  await expect(page.getByTestId('progress-step-waiting')).not.toContainText(/min\b/);
  expect(await page.getByTestId('progress-step-waiting').evaluate((li) => getComputedStyle(li, '::before').animationName)).toBe('none');
  await expect(page.getByTestId('failure')).toContainText('Setup stopped on your new server before it could report back');
  await expect(page.getByTestId('failure')).toContainText('It could not download Suslik, install Docker or get its secure address.');
  await expect(page.getByTestId('failure')).toContainText(first.name);
  await expect(page.getByTestId('failure-delete-server')).toBeVisible();
  await expect(page.getByTestId('failure-retry')).toHaveCount(0);
  // the provider was asked by id while no status answered
  expect(m.requests('GET', '/v1/servers/' + m.serverId).length).toBeGreaterThanOrEqual(2);
  await page.getByTestId('failure-again').click();
  await expect(page.getByTestId('confirm-replace')).toBeVisible();
  expect(m.requests('DELETE', '/v1/servers/' + m.serverId)).toHaveLength(0);
  await page.getByRole('button', { name: 'Cancel', exact: true }).click();
  await page.getByTestId('failure-again').click();
  await page.getByTestId('confirm-replace').click();
  // the new server's progress promises its minutes again
  await expect(page.getByRole('heading', { name: 'Setting up your server' })).toBeVisible({ timeout: 30_000 });
  await expect(page.locator('.step-count')).toHaveText('Step 4 of 5 · keep this tab open');
  await expect(page.getByTestId('done')).toBeVisible({ timeout: 60_000 });
  expect(m.requests('DELETE', '/v1/servers/' + m.serverId)).toHaveLength(1);
  const posts = m.requests('POST', '/v1/servers');
  expect(posts).toHaveLength(2);
  const second = JSON.parse(posts[1].body);
  expect(second.name).toMatch(/^suslik-[a-z0-9]{4}$/);
  expect(second.name).not.toBe(first.name);
  expect(codeOf(second.user_data)).toMatch(CODE_RE);
  expect(codeOf(second.user_data)).not.toBe(codeOf(first.user_data));
  // the same answers
  expect(lines(readCloudConfig(second.user_data).answers).filter((l) => !l.startsWith('SUSLIK_NAME_PREFIX=')))
    .toEqual(lines(readCloudConfig(first.user_data).answers).filter((l) => !l.startsWith('SUSLIK_NAME_PREFIX=')));
  // the DELETE came before the second create
  const del = m.log.findIndex((r) => r.method === 'DELETE');
  expect(del).toBeLessThan(m.log.indexOf(posts[1]));
  // each server's status requests went to its own name: the first one's before the DELETE, the new one's after
  const [one, two] = m.labels();
  expect(one).not.toBe(two);
  m.log.forEach((r, i) => {
    if (!r.url.endsWith('/setup/status')) return;
    expect(r.host.startsWith((i < del ? one : two) + '.'), r.url).toBe(true);
  });
});

// No answer for 5 minutes: before the 20-minute failure, the page says it is late and lists the usual causes.
test('a server that has not answered for 5 minutes: the page says why it may be late', async ({ page, mocks }) => {
  await page.clock.install();
  const m = await hetznerCreated(page, mocks, { statuses: ['abort'] });
  await page.clock.runFor(6000);
  await expect.poll(() => m.requests('GET', '/setup/status').length).toBeGreaterThan(0);
  await expect(page.getByTestId('progress-late')).toHaveCount(0);
  await page.clock.fastForward('05:10');
  await expect(page.getByTestId('progress-late')).toBeVisible({ timeout: 30_000 });
  await expect(page.getByTestId('progress-late')).toContainText('This is taking longer than usual. Likely causes:');
  await expect(page.getByTestId('progress-late')).toContainText('The provider is slow to start the server.');
  await expect(page.getByTestId('failure')).toHaveCount(0);
});

// The fallback when the relay does not bring the machine's address: open "Or paste its address" and paste it.
async function pasteAddress(page, address) {
  const paste = page.getByTestId('linux-paste');
  if (!(await paste.evaluate((d) => d.open))) await paste.locator('summary').click();
  await page.getByTestId('linux-server').fill(address);
}

async function linuxCommandShown(page, m) {
  await m.open();
  await expect(page.locator('html')).toHaveAttribute('data-gate', 'ready');
  // up front, before any path is chosen
  await expect(page.getByTestId('hero-key-needed')).toHaveText('An AI for it to think with: a Claude Pro or Max subscription, or a paid API key from Anthropic or OpenAI.');
  await page.getByTestId('path-linux').click();
}

test('linux path polls the pasted address and posts answers', async ({ page, mocks }) => {
  const answered = (log) => log.some((r) => r.method === 'POST' && r.url.endsWith('/setup/answers'));
  const m = await mocks({
    ip: '203.0.113.9',
    statuses: (log, n) => (!answered(log) ? status(['done', 'done', 'done', 'done', 'running'], { action: { kind: 'answers' } })
      : n < 4 ? status(['done', 'done', 'done', 'done', 'running']) : doneStatus('https://203-0-113-9.sslip.io')),
  });
  await linuxCommandShown(page, m);
  await fillAi(page, { next: 'linux-continue' });
  // said before the command, so that a machine behind NAT is not found out by a failure
  await expect(page.getByText('The machine needs ports 80 and 443 reachable from the internet.', { exact: false })).toBeVisible();
  const command = await page.getByTestId('linux-command').innerText();
  // downloads, checks against the build's SHA-256 (all zeros in this test build), and only then runs it
  expect(command).toMatch(/^curl -fsSLo suslik-setup\.sh https:\/\/github\.com\/jagajaga\/suslik\/releases\/download\/v0\.0\.0-test\/setup\.sh && echo '0{64}  suslik-setup\.sh' \| sha256sum -c - && sudo sh suslik-setup\.sh [A-Z2-7]{52}$/);
  const code = command.split(' ').at(-1);
  await expect(page.getByTestId('linux-checksum')).toHaveText('0'.repeat(64));
  // a bare IP address names no prefix: the page asks for the address setup.sh prints
  await pasteAddress(page, '203.0.113.9');
  await expect(page.getByText('That is not a public address like https://k7m2qx-203-0-113-7.sslip.io.')).toBeVisible();
  await pasteAddress(page, 'https://k7m2qx-203-0-113-9.sslip.io');
  await expect(page.getByTestId('server-address')).toHaveText('203.0.113.9');
  await expect(page.getByTestId('done')).toBeVisible({ timeout: 60_000 });
  const polls = m.requests('GET', '/setup/status');
  expect(polls.length).toBeGreaterThan(0);
  for (const p of polls) {
    expect(p.addressShown).toBe(true);
    expect(p.headers['x-setup-code']).toBe(code);
  }
  const posted = m.requests('POST', '/setup/answers');
  expect(posted).toHaveLength(1);
  expect(posted[0].headers['content-type']).toBe('text/plain');
  expect(lines(posted[0].body)).toEqual(lines([
    `OWNER_NAME="${NAME}"`, `OWNER_TZ="${TZ}"`, 'AI_PROVIDER="anthropic-key"', `ANTHROPIC_API_KEY="${KEY_A}"`,
    'MEMORY_IMPORT_CAP="5/day"', 'SETUP_KEYS="yes"',
  ].join('\n')));
  expect(posted[0].body).not.toContain(code);
});

// The command reports the machine's address back by itself: setup there posts it, signed with the setup code, to the
// relay; the page polls the relay, checks the signature and goes on with nothing pasted. A report signed with another
// code is ignored.
test('linux: the machine reports its address through the relay, nothing is pasted', async ({ page, mocks }) => {
  const answered = (log) => log.some((r) => r.method === 'POST' && r.url.endsWith('/setup/answers'));
  let told = null;
  const m = await mocks({
    ip: '203.0.113.9',
    relay: () => told,
    statuses: (log) => (!answered(log) ? status(['done', 'done', 'done', 'done', 'running'], { action: { kind: 'answers' } })
      : doneStatus('https://203-0-113-9.sslip.io')),
  });
  await linuxCommandShown(page, m);
  await fillAi(page, { next: 'linux-continue' });
  const code = (await page.getByTestId('linux-command').innerText()).split(' ').at(-1);
  await expect(page.getByTestId('linux-waiting')).toBeVisible();
  // the paste field is there but folded away: the relay is the way
  await expect(page.getByTestId('linux-server')).toBeHidden();
  // a report under this topic but signed with another code: ignored
  told = { code: code.slice(0, -1) + (code.endsWith('A') ? 'B' : 'A'), address: 'https://k7m2qx-198-51-100-66.sslip.io' };
  await expect.poll(() => m.requests('GET', '/').filter((r) => r.host === RELAY_HOST).length, { timeout: 15_000 }).toBeGreaterThan(1);
  await expect(page.getByTestId('server-address')).toHaveCount(0);
  told = { code, address: 'https://k7m2qx-203-0-113-9.sslip.io' };
  await expect(page.getByTestId('server-address')).toHaveText('203.0.113.9', { timeout: 15_000 });
  await expect(page.getByTestId('done')).toBeVisible({ timeout: 60_000 });
  for (const r of m.log.filter((x) => x.host === RELAY_HOST)) {
    expect(r.url).toMatch(/^https:\/\/ntfy\.sh\/[0-9a-f]{32}\/json\?poll=1$/);
    expect(r.url).not.toContain(code);
  }
});

// Behind NAT the machine's own address is not the public one: the person adds a flag to the command, nothing else.
test('linux: behind NAT, the public address goes into the command as a flag', async ({ page, mocks }) => {
  const m = await mocks({ ip: '203.0.113.9' });
  await linuxCommandShown(page, m);
  await fillAi(page, { next: 'linux-continue' });
  const plain = await page.getByTestId('linux-command').innerText();
  await page.getByTestId('linux-nat').locator('summary').click();
  await page.getByTestId('linux-public-ip').fill('10.0.0.5');
  await expect(page.getByTestId('linux-command')).toHaveText(plain);
  await page.getByTestId('linux-public-ip').fill('203.0.113.50');
  await expect(page.getByTestId('linux-command')).toHaveText(plain + ' --public-ip 203.0.113.50');
});

// The answers upload fails: a lost one is sent again by itself; a refused one shows the server's
// words and the AI step again, and the changed answers go to the same server with the same code.
for (const [why, answersFail] of [['lost', ['abort']], ['refused', [400]]]) {
  test(`linux answers upload ${why}: sent again, then the setup goes on`, async ({ page, mocks }) => {
    const accepted = (log) => log.filter((r) => r.method === 'POST' && r.url.endsWith('/setup/answers')).length > answersFail.length;
    const m = await mocks({
      ip: '203.0.113.9',
      answersFail,
      statuses: (log) => (!accepted(log) ? status(['done', 'done', 'done', 'done', 'running'], { action: { kind: 'answers' } })
        : doneStatus('https://203-0-113-9.sslip.io')),
    });
    await linuxCommandShown(page, m);
    await fillAi(page, { next: 'linux-continue' });
    const code = (await page.getByTestId('linux-command').innerText()).split(' ').at(-1);
    await pasteAddress(page, 'https://k7m2qx-203-0-113-9.sslip.io');
    if (why === 'refused') {
      await expect(page.getByText('The server did not take your answers: OWNER_NAME is not allowed here')).toBeVisible({ timeout: 30_000 });
      await page.getByTestId('answers-change').click();
      await page.getByTestId('owner-name').fill('Ada Changed');
      await page.getByTestId('answers-resend').click();
    }
    await expect(page.getByTestId('done')).toBeVisible({ timeout: 60_000 });
    const posted = m.requests('POST', '/setup/answers');
    expect(posted).toHaveLength(2);
    for (const p of [...posted, ...m.requests('GET', '/setup/status')]) expect(p.headers['x-setup-code']).toBe(code);
    expect(posted[1].body).toContain(why === 'refused' ? 'OWNER_NAME="Ada Changed"' : `OWNER_NAME="${NAME}"`);
  });
}

// The provider refuses the key: setup fails with failed.retry "answers" (a retry only asks for them
// again). The page asks for a new key, sends it from a fresh gate to the same server with the same
// code, and posts the retry once; "Try again" alone used to wait on "Sending your answers…" forever.
test('linux key refused: change the key, and the setup goes on', async ({ page, mocks }) => {
  const KEY_B = 'sk-ant-api03-' + 'Z9y8X7w6'.repeat(5);
  const count = (log, path) => log.filter((r) => r.method === 'POST' && r.url.endsWith(path)).length;
  const refused = { step: 'install', message: 'The Anthropic API key was refused (HTTP 401): check it and enter it again', log_tail: 'checking the key: HTTP 401', retry: 'answers' };
  const m = await mocks({
    ip: '203.0.113.9',
    statuses: (log) => {
      const answers = count(log, '/setup/answers'), retries = count(log, '/setup/retry');
      if (answers === 0 || (retries === 1 && answers === 1)) return status(['done', 'done', 'done', 'done', 'running'], { action: { kind: 'answers' } });
      if (retries === 0) return status(['done', 'done', 'done', 'done', 'failed'], { failed: refused });
      return doneStatus('https://203-0-113-9.sslip.io');
    },
  });
  await linuxCommandShown(page, m);
  await fillAi(page, { next: 'linux-continue' });
  const code = (await page.getByTestId('linux-command').innerText()).split(' ').at(-1);
  await pasteAddress(page, 'https://k7m2qx-203-0-113-9.sslip.io');
  await expect(page.getByText(refused.message)).toBeVisible({ timeout: 30_000 });
  await expect(page.getByTestId('failure-retry')).toHaveCount(0);
  await page.getByTestId('failure-change').click();
  await page.getByTestId('ai-anthropic-key').fill(KEY_B);
  await page.getByTestId('answers-resend').click();
  await expect(page.getByTestId('done')).toBeVisible({ timeout: 60_000 });
  const posted = m.requests('POST', '/setup/answers');
  expect(posted).toHaveLength(2);
  expect(m.requests('POST', '/setup/retry')).toHaveLength(1);
  for (const p of [...posted, ...m.requests('POST', '/setup/retry'), ...m.requests('GET', '/setup/status')]) expect(p.headers['x-setup-code']).toBe(code);
  expect(posted[0].body).toContain(`ANTHROPIC_API_KEY="${KEY_A}"`);
  expect(posted[1].body).toContain(`ANTHROPIC_API_KEY="${KEY_B}"`);
});

// A background tab runs no animation frames: the address still counts as shown once it is on the
// page, and the polls start.
test('the address is reported shown without an animation frame', async ({ page, mocks }) => {
  await page.addInitScript(() => { window.requestAnimationFrame = () => 0; });
  const m = await mocks({ ip: '203.0.113.9', statuses: [doneStatus('https://203-0-113-9.sslip.io')] });
  await linuxCommandShown(page, m);
  await fillAi(page, { next: 'linux-continue' });
  await pasteAddress(page, 'https://k7m2qx-203-0-113-9.sslip.io');
  await expect(page.getByTestId('done')).toBeVisible({ timeout: 30_000 });
});

// The server owns this sign-in and requests it while setup runs.
const signIn = { kind: 'sign-in', provider: 'claude-subscription', url: 'https://claude.com/cai/oauth/authorize?code=true&state=0123456789abcdef', user_code: null, needs_code: true, expires: 1795001800 };
const needsClaude = () => status(['done', 'done', 'done', 'done', 'done', 'done', 'running'], { action: signIn });
const sentClaude = (log) => log.some((r) => r.method === 'POST' && r.url.endsWith('/setup/signin'));

async function subscriptionToCommand(page) {
  await page.getByTestId('ai-choice-claude-subscription').click();
  await expect(page.getByText("Subscription sign-in is not an officially supported way for other apps to use these plans, may stop working without notice and counts against the plan's limits.")).toBeVisible();
  await page.getByTestId('ai-choice-claude-subscription').click();
  // the optional key says what it is for; the import runs on the subscription: its share is offered
  await page.getByTestId('ai-openai-optional').locator('summary').click();
  await expect(page.getByText('Not needed: your subscription also remembers what you tell Suslik in chat.', { exact: false })).toBeVisible();
  await page.getByTestId('step-next').click();
  await expect(page.getByTestId('ai-import-share-20')).toHaveAttribute('aria-pressed', 'true');
  await page.getByTestId('owner-name').fill(NAME);
  await page.getByTestId('linux-continue').click();
  await page.getByTestId('linux-backups-continue').click();
  await expect(page.getByTestId('linux-command')).toBeVisible();
  await expect(page.getByTestId('signin-early')).toHaveCount(0);
  await expect(page.getByTestId('signin-url')).toHaveCount(0);
}

test('cloud requests Claude sign-in once during install and resumes after acceptance', async ({ page, mocks }) => {
  let finish = false;
  const m = await mocks({
    statuses: (log) => !sentClaude(log) ? needsClaude()
      : finish ? doneStatus('https://203-0-113-7.sslip.io')
        : status(['done', 'done', 'done', 'done', 'done', 'done', 'done', 'running']),
  });
  const id = (name) => page.getByTestId(name);
  await cloudSubscription(page, m);
  await id('cloud-create').click();
  await expect(id('signin-url')).toHaveAttribute('href', signIn.url, { timeout: 30_000 });
  await expect(id('progress-step-assistant')).toContainText('Waiting for Claude sign-in');
  await id('signin-paste').fill('Code_123#0123456789abcdef');
  expect(m.requests('POST', '/setup/signin')).toHaveLength(0);
  await id('signin-send').click();
  await expect(id('progress-step-backups')).toHaveAttribute('data-state', 'running');
  await expect(id('signin-url')).toHaveCount(0);
  page.on('dialog', (d) => d.accept());
  await page.reload();
  await expect(id('progress-step-backups')).toHaveAttribute('data-state', 'running', { timeout: 30_000 });
  await expect(id('signin-url')).toHaveCount(0);
  await expect(id('signin-early')).toHaveCount(0);
  finish = true;
  await expect(id('done')).toBeVisible({ timeout: 30_000 });
  expect(m.requests('POST', '/v1/servers')).toHaveLength(1);
  const signin = m.requests('POST', '/setup/signin');
  expect(signin).toHaveLength(1);
  expect(JSON.parse(signin[0].body)).toEqual({ code: 'Code_123#0123456789abcdef' });
  for (const r of m.log) if (r !== signin[0]) expect(r.body).not.toContain('Code_123');
});

for (const width of [390, 1440]) test(`linux requests Claude sign-in only during install at ${width}px`, async ({ page, mocks }) => {
  await page.setViewportSize({ width, height: 900 });
  const m = await mocks({
    ip: '203.0.113.10',
    statuses: (log) => sentClaude(log) ? doneStatus('https://203-0-113-10.sslip.io', {}, { graph: 'off-no-openai-key' })
      : needsClaude(),
  });
  await linuxCommandShown(page, m);
  await subscriptionToCommand(page);
  await pasteAddress(page, 'https://k7m2qx-203-0-113-10.sslip.io');
  await expect(page.getByTestId('signin-url')).toHaveAttribute('href', signIn.url, { timeout: 30_000 });
  await page.getByTestId('signin-paste').fill('Code_456#fedcba9876543210');
  await page.getByTestId('signin-send').click();
  await expect(page.getByTestId('signin-feedback')).toContainText('another sign-in');
  expect(m.requests('POST', '/setup/signin')).toHaveLength(0);
  await page.getByTestId('signin-paste').fill('Code_456#0123456789abcdef');
  await page.getByTestId('signin-send').click();
  await expect(page.getByTestId('done')).toBeVisible({ timeout: 30_000 });
  const signin = m.requests('POST', '/setup/signin');
  await expect(page.getByTestId('done-graph-off')).toBeVisible();
  expect(signin).toHaveLength(1);
  expect(signin[0].host).toMatch(/^k7m2qx-203-0-113-10\.(sslip|nip)\.io$/);
  expect(JSON.parse(signin[0].body)).toEqual({ code: 'Code_456#0123456789abcdef' });
});

test('other provider shows a cloud-init text with the answers', async ({ page, mocks }) => {
  const m = await mocks();
  await m.open();
  await page.getByTestId('path-cloud').click();
  await fillAi(page);
  await page.getByTestId('provider-other').click();
  await page.getByTestId('backup-choice-none').click();
  await page.getByTestId('cloud-init-show').click();
  const text = await page.getByTestId('cloud-init').innerText();
  expect(text.startsWith('#cloud-config\n')).toBe(true);
  const cc = readCloudConfig(text);
  expect(namePrefixOf(text)).toMatch(/^[a-z2-7]{6}$/);
  expect(lines(cc.answers)).toEqual(lines([
    `OWNER_NAME="${NAME}"`, `OWNER_TZ="${TZ}"`, 'AI_PROVIDER="anthropic-key"', `ANTHROPIC_API_KEY="${KEY_A}"`,
    'MEMORY_IMPORT_CAP="5/day"', `SETUP_PAGE_ORIGIN="${DEFAULT_PAGE_ORIGIN}"`, `SUSLIK_NAME_PREFIX="${namePrefixOf(text)}"`, 'SETUP_KEYS="yes"',
  ].join('\n')));
  const code = codeOf(cc.runcmd);
  expect(code).toMatch(CODE_RE);
  expect(cc.answers).not.toContain(code);
  // nothing went anywhere but the key's own check
  for (const r of m.log) expect(r.host).toBe('api.anthropic.com');
});

test('every request goes to an allowed host', async ({ page, mocks }) => {
  const m = await hetznerCreated(page, mocks, { statuses: [status(['running']), doneStatus('https://203-0-113-7.sslip.io')] });
  await expect(page.getByTestId('done')).toBeVisible({ timeout: 60_000 });
  expect(m.log.length).toBeGreaterThan(5);
  const code = codeOf(readCloudConfig(JSON.parse(m.requests('POST', '/v1/servers')[0].body).user_data).runcmd);
  for (const r of m.log) {
    expect(allowed(r.host, m.label()), r.url).toBe(true);
    const all = r.url + JSON.stringify(r.headers) + r.body;
    if (all.includes(HZ_TOKEN)) expect(PROVIDER_HOSTS, r.url).toContain(r.host);
    if (all.includes(KEY_A)) expect(['api.hetzner.cloud', 'api.anthropic.com'], r.url).toContain(r.host);
    if (PROVIDER_HOSTS.includes(r.host)) expect(r.headers.authorization).toBe('Bearer ' + HZ_TOKEN);
    else if (r.host === 'api.anthropic.com') {
      expect(r.method).toBe('GET');
      expect(r.headers['x-api-key']).toBe(KEY_A);
      expect(all).not.toContain(code);
    } else {
      expect(all).not.toContain(HZ_TOKEN);
      expect(r.headers['x-setup-code']).toBe(code);
    }
  }
});

// A reload comes back to the step it was on (steps.js wizardMemory), with the AI choice, the name and the key: the
// key is kept in this tab only (sessionStorage, vault.js), never in localStorage, and the page says so.
test('a reload keeps the step, the answers and the key, in this tab only', async ({ page, mocks }) => {
  const m = await mocks();
  await m.open();
  await expect(page.locator('html')).toHaveAttribute('data-gate', 'ready');
  await page.getByTestId('path-cloud').click();
  await expect(page.getByTestId('stepper')).toHaveAttribute('data-step', '1');
  await expect(page.getByText('Your keys and tokens stay in this browser tab only', { exact: false })).toBeVisible();
  await page.getByTestId('ai-choice-anthropic-key').click();
  await expect(page.getByTestId('step-next')).toBeDisabled();
  await page.getByTestId('ai-anthropic-key').fill('sk-nope');
  await expect(page.getByText("That doesn't look like an Anthropic API key")).toBeVisible();
  // a key Anthropic refuses is said so on the page, and the step does not go on
  await page.getByTestId('ai-anthropic-key').fill('sk-ant-api03-' + BAD_KEY_MARK + 'x'.repeat(40));
  await expect(page.getByText('Anthropic does not accept this key', { exact: false })).toBeVisible();
  await expect(page.getByTestId('step-next')).toBeDisabled();
  await page.getByTestId('ai-anthropic-key').fill(KEY_A);
  await expect(page.getByText('Anthropic accepts this key.', { exact: false })).toBeVisible();
  await page.getByTestId('step-next').click();
  await page.getByTestId('owner-name').fill(NAME);
  await expect(page.getByTestId('stepper')).toHaveAttribute('data-step', '2');
  expect(await page.evaluate(() => JSON.stringify({ ...localStorage }))).not.toContain(KEY_A.slice(0, 16));
  expect(await page.evaluate(() => JSON.stringify({ ...sessionStorage }))).toContain(KEY_A);
  await page.reload();
  await expect(page.getByTestId('stepper')).toHaveAttribute('data-step', '2');
  await expect(page.getByTestId('owner-name')).toHaveValue(NAME);
  await page.getByTestId('step-back').click();
  await expect(page.getByTestId('ai-choice-anthropic-key')).toHaveAttribute('aria-checked', 'true');
  await expect(page.getByTestId('ai-anthropic-key')).toHaveValue(KEY_A);
  // back to the start forgets it all, the key too
  await page.getByTestId('step-back').click();
  await page.reload();
  await expect(page.getByTestId('path-cloud')).toBeVisible();
  expect(await page.evaluate(() => JSON.stringify({ ...sessionStorage }))).not.toContain(KEY_A);
  // the only requests: the key checks, each at Anthropic
  for (const r of m.log) expect(r.host).toBe('api.anthropic.com');
});

// Back at the start while a key is still being checked: the answer that comes afterwards brings nothing back.
test('a key check that answers after going back to the start remembers nothing', async ({ page, mocks }) => {
  const m = await mocks();
  await m.open();
  await page.getByTestId('path-cloud').click();
  await page.getByTestId('ai-choice-anthropic-key').click();
  let answer;
  const held = new Promise((resolve) => { answer = resolve; });
  await page.route('https://api.anthropic.com/**', async (route) => {
    if (route.request().method() === 'GET') await held;
    await route.fallback();
  });
  const isCheck = (r) => r.url().startsWith('https://api.anthropic.com/') && r.method() === 'GET';
  const asked = page.waitForRequest(isCheck);
  await page.getByTestId('ai-anthropic-key').fill(KEY_A);
  await asked;
  await page.getByTestId('step-back').click();
  await expect(page.getByTestId('path-cloud')).toBeVisible();
  const answered = page.waitForResponse((r) => isCheck(r.request()));
  answer();
  await (await answered).finished();
  await page.waitForTimeout(300); // what the page does with the answer
  const kept = await page.evaluate(() => JSON.stringify({ ...sessionStorage }));
  expect(kept).not.toContain('suslik-setup-steps');
  expect(kept).not.toContain(KEY_A);
  await page.reload();
  await expect(page.getByTestId('path-cloud')).toBeVisible();
});

// The server requests optional connections after installation.
async function openService(page, id) {
  const section = page.locator('details[data-testid^="service-group-"]').filter({ has: page.getByTestId('service-' + id) });
  if (!await section.evaluate((el) => el.open)) await section.locator('summary').first().click();
}

for (const width of [390, 1440]) test('optional services are a separate step at ' + width, async ({ page, mocks }) => {
  await page.setViewportSize({ width, height: 880 });
  let ready = false;
  const m = await hetznerCreated(page, mocks, {
    statuses: (log) => !ready ? status(['done', 'done', 'done', 'running'])
      : log.some((r) => r.method === 'POST' && r.url.endsWith('/setup/keys')) ? doneStatus('https://203-0-113-7.sslip.io')
        : status(['done', 'done', 'done', 'done', 'done', 'done', 'done', 'done', 'running'], { action: { kind: 'keys', late: true } }),
  });
  const next = page.getByTestId('services-continue');
  await expect(next).toBeHidden();
  ready = true;
  await expect(next).toBeVisible({ timeout: 30000 });
  await expect(page.getByTestId('server-address')).toBeVisible();
  await expect(page.locator('.progress-steps')).toBeHidden();
  await expect(page.locator('main .card:visible')).toHaveCount(1);
  await next.scrollIntoViewIfNeeded();
  await expect.poll(() => next.evaluate((el) => {
    const r = el.getBoundingClientRect();
    return el.contains(document.elementFromPoint(r.x + r.width / 2, r.y + r.height / 2))
      && document.documentElement.scrollWidth <= innerWidth;
  })).toBe(true);
  await next.click();
  await expect(page.getByTestId('done')).toBeVisible({ timeout: 30000 });
  expect(m.requests('POST', '/setup/keys')).toHaveLength(1);
});

const SERVICE_IDS = ['gmail', 'calendar', 'contacts', 'drive', 'maps', 'telegram', 'whatsapp', 'bot', 'slack', 'oura', 'garmin', 'elevenlabs', 'flights', 'fireflies', 'obsidian', 'linkedin', 'logins', 'tailnet'];
const EL_KEY = 'sk_' + 'e1e7'.repeat(10);

test('connect your services: send only explicit choices after confirmation', async ({ page, mocks }) => {
  test.slow(); // a click on each of the 18 rows: WebKit on the shared box took over 2 minutes
  const keyPosts = (log) => log.filter((r) => r.method === 'POST' && r.url.endsWith('/setup/keys')).length;
  const m = await hetznerCreated(page, mocks, {
    statuses: (log) => (keyPosts(log) === 0 ? status(['done', 'done', 'done', 'done', 'running'], { action: { kind: 'keys' } })
      : keyPosts(log) === 1 ? status(['done', 'done', 'done', 'done', 'done', 'done', 'done', 'done', 'running'], { action: { kind: 'keys', late: true } })
        : doneStatus('https://203-0-113-7.sslip.io')),
  });
  const services = page.getByTestId('services');
  await expect(services).toBeVisible({ timeout: 30000 });
  await expect(services.getByRole('button', { name: /skip all|skip everything/i })).toHaveCount(0);
  for (const id of SERVICE_IDS) {
    const row = page.getByTestId('service-' + id);
    await expect(row.getByTestId(`service-${id}-connect`)).toHaveCount(1);
    await expect(row.getByTestId(`service-${id}-skip`)).toHaveCount(1);
  }
  await openService(page, 'elevenlabs');
  await page.getByTestId('service-elevenlabs-connect').click();
  await expect(page.getByTestId('services-continue')).toBeDisabled();
  await page.getByTestId('more-key-elevenlabs-api-key').fill(EL_KEY);
  await expect(page.getByTestId('service-elevenlabs-state')).toHaveText(/connected/i, { timeout: 15_000 });
  await openService(page, 'oura');
  await page.getByTestId('service-oura-connect').click();
  expect(keyPosts(m.log)).toBe(1);
  await page.getByTestId('services-continue').click();
  await expect(page.getByTestId('done')).toBeVisible({ timeout: 30_000 });
  const late = m.requests('POST', '/setup/keys')[1];
  expect(late.body).toContain(`ELEVENLABS_API_KEY="${EL_KEY}"`);
  expect(late.body).toContain('CONNECT_IN_APP="oura"');
  // the ElevenLabs key went to ElevenLabs' own check and to the server, nowhere else
  for (const r of m.log) {
    if ((r.url + JSON.stringify(r.headers) + r.body).includes(EL_KEY)) expect(['api.elevenlabs.io', `${m.label()}.sslip.io`, `${m.label()}.nip.io`]).toContain(r.host);
  }
});

// The server waits 20 minutes for the services step, then finishes without it (result.late_keys "missed"): the done
// screen says what did not reach it, each with its way to finish after setup; a skipped service is not on that list.
test('connect your services: when the server stops waiting, the done screen lists what did not reach it and how to finish', async ({ page, mocks }) => {
  test.slow(); // a click on each of the 18 rows: WebKit on the shared box took over 2 minutes
  let gaveUp = false;
  const m = await hetznerCreated(page, mocks, {
    statuses: () => (gaveUp ? doneStatus('https://203-0-113-7.sslip.io', {}, { late_keys: 'missed' })
      : status(['done', 'done', 'done', 'done', 'done', 'done', 'done', 'done', 'running'], { action: { kind: 'keys', late: true } })),
  });
  await expect(page.getByTestId('services')).toBeVisible({ timeout: 30000 });
  await openService(page, 'elevenlabs');
  await page.getByTestId('service-elevenlabs-connect').click();
  await page.getByTestId('more-key-elevenlabs-api-key').fill(EL_KEY);
  await expect(page.getByTestId('service-elevenlabs-state')).toHaveText(/connected/i, { timeout: 15_000 });
  await openService(page, 'gmail');
  await page.getByTestId('service-gmail-skip').click();
  gaveUp = true;
  await expect(page.getByTestId('done')).toBeVisible({ timeout: 30_000 });
  expect(m.requests('POST', '/setup/keys')).toHaveLength(0);
  const left = page.getByTestId('done-services-left');
  await expect(left).toBeVisible();
  await expect(left.getByRole('heading')).toHaveText('Services not connected yet');
  await expect(left).toContainText('Your server stopped waiting for Connect your services');
  await expect(left.getByTestId('done-service-elevenlabs')).toBeHidden();
  await left.getByTestId('done-services-more').locator('summary').click();
  await expect(left.getByTestId('done-service-elevenlabs')).toContainText('In the app: Settings ▸ Secrets, ElevenLabs API key.');
  await expect(left.getByTestId('done-service-telegram')).toContainText('In the app: Settings ▸ Connections ▸ Telegram account.');
  await expect(left.getByTestId('done-service-obsidian').getByRole('link', { name: 'Open its guide' }))
    .toHaveAttribute('href', 'https://github.com/jagajaga/suslik/blob/main/docs/modules/sync.md');
  await expect(left.getByTestId('done-service-gmail')).toHaveCount(0);
  await expect(left.locator('li')).toHaveCount(SERVICE_IDS.length - 1);
});

// Where backups go: the bucket's keys go only to the new server (POST /setup/keys, when it asks), never to the
// provider; the done screen says where backups went and how the first one did.
const S3_ACCESS = 'INVENTEDACCESS01';
const S3_SECRET = 'invented/secret+0123456789abcdef';

test('hetzner: another S3 bucket\'s keys go only to the new server, and the done screen says backups are on', async ({ page, mocks }) => {
  const keysSent = (log) => log.some((r) => r.method === 'POST' && r.url.endsWith('/setup/keys'));
  const backup = { state: 'on', where: 'Hetzner Object Storage, bucket suslik-backup-abcdefghij', first: 'ok', message: null };
  const m = await mocks({
    statuses: (log) => (!keysSent(log) ? status(['done', 'done', 'done', 'done', 'running'], { action: { kind: 'keys' } })
      : doneStatus('https://203-0-113-7.sslip.io', { backup }, { backup })),
  });
  await cloudReady(page, m, 'hetzner', HZ_TOKEN, { limit: '50', backups: true });
  await expect(page.getByTestId('backup-choice-storagebox')).toHaveAttribute('aria-pressed', 'true');
  await page.getByTestId('backup-choice-s3').click();
  await expect(page.getByTestId('cloud-create')).toBeDisabled();
  await expect(page.getByTestId('cloud-answers-hint')).toContainText('Choose where backups go');
  await page.getByTestId('backup-endpoint').fill('https://nbg1.your-objectstorage.com/');
  await page.getByTestId('backup-bucket').fill('my-backups');
  await page.getByTestId('backup-access-key').fill(S3_ACCESS);
  await page.getByTestId('backup-secret-key').fill(S3_SECRET);
  await page.getByTestId('cloud-create').click();
  await expect(page.getByTestId('done')).toBeVisible({ timeout: 40_000 });
  await expect(page.getByTestId('done-backup')).toHaveText(/^Backups: on, to Hetzner Object Storage, bucket suslik-backup-abcdefghij\. The first backup worked/);
  const keys = m.requests('POST', '/setup/keys');
  expect(keys).toHaveLength(1);
  expect(keys[0].body).toContain('BACKUP_S3_ENDPOINT="nbg1.your-objectstorage.com"');
  expect(keys[0].body).toContain('BACKUP_S3_BUCKET="my-backups"');
  expect(keys[0].body).toContain(`BACKUP_S3_SECRET_KEY="${S3_SECRET}"`);
  for (const r of m.log) if (r !== keys[0]) expect(r.body ?? '').not.toContain(S3_SECRET);
  const answers = readCloudConfig(JSON.parse(m.requests('POST', '/v1/servers')[0].body).user_data).answers;
  expect(answers).toContain('SETUP_KEYS="yes"');
  expect(answers).not.toContain(S3_SECRET);
  expect(m.requests('POST', '/v1/storage_boxes')).toHaveLength(0);
});

test('hetzner: the page makes a Storage Box with the server\'s own key; its password never reaches the server', async ({ page, mocks }) => {
  const keysSent = (log) => log.some((r) => r.method === 'POST' && r.url.endsWith('/setup/keys'));
  const backup = { state: 'on', where: 'a Hetzner Storage Box', first: 'ok', message: null,
    media: 'Photos and files from your chats are kept in the same Storage Box, encrypted.' };
  const m = await mocks({
    statuses: (log) => (!keysSent(log) ? status(['done', 'done', 'done', 'done', 'running'], { action: { kind: 'keys' } })
      : doneStatus('https://203-0-113-7.sslip.io', { backup }, { backup })),
  });
  await cloudReady(page, m, 'hetzner', HZ_TOKEN, { limit: '50', backups: true });
  await expect(page.getByTestId('backup-choice-storagebox')).toHaveAttribute('aria-pressed', 'true');
  await expect(page.getByText('About €3.20 a month', { exact: false })).toBeVisible();
  await page.getByTestId('cloud-create').click();
  await expect(page.getByTestId('done')).toBeVisible({ timeout: 60_000 });
  await expect(page.getByTestId('done-backup')).toHaveText(/^Backups: on, to a Hetzner Storage Box\. The first backup worked/);
  await expect(page.getByTestId('done-media')).toHaveText(/same Storage Box/);
  const made = m.requests('POST', '/v1/storage_boxes');
  expect(made).toHaveLength(1);
  const body = JSON.parse(made[0].body);
  expect(body).toMatchObject({ storage_box_type: 'bx11', location: 'fsn1', ssh_keys: [BACKUP_SSH_KEY],
    access_settings: { ssh_enabled: true, reachable_externally: true, samba_enabled: false, webdav_enabled: false } });
  expect(body.password).toMatch(/^(?=.*[A-Z])(?=.*[a-z])(?=.*[0-9])(?=.*[-]).{12,128}$/);
  expect(made[0].host).toBe('api.hetzner.com');
  // the box's password goes to Hetzner's box API alone; the server gets the box's address, user and nothing else
  for (const r of m.log) if (r !== made[0]) expect(r.body ?? '').not.toContain(body.password);
  const keys = m.requests('POST', '/setup/keys');
  expect(keys).toHaveLength(1);
  expect(keys[0].body).toContain('BACKUP_KIND="storagebox"');
  expect(keys[0].body).toContain('BACKUP_SFTP_HOST="u123456.your-storagebox.de"');
  expect(keys[0].body).toContain('BACKUP_SFTP_USER="u123456"');
  expect(m.requests('GET', '/v1/storage_boxes/9001').length).toBeGreaterThanOrEqual(3);
  const answers = readCloudConfig(JSON.parse(m.requests('POST', '/v1/servers')[0].body).user_data).answers;
  expect(answers).not.toContain(body.password);
});

test('digitalocean: the page makes a Spaces key and gives its halves to the server only', async ({ page, mocks }) => {
  const keysSent = (log) => log.some((r) => r.method === 'POST' && r.url.endsWith('/setup/keys'));
  const m = await mocks({
    statuses: (log) => (!keysSent(log) ? status(['done', 'done', 'done', 'done', 'running'], { action: { kind: 'keys' } })
      : doneStatus('https://203-0-113-7.sslip.io')),
  });
  await cloudReady(page, m, 'digitalocean', DO_TOKEN, { backups: true });
  await expect(page.getByTestId('backup-choice-spaces')).toHaveAttribute('aria-pressed', 'true');
  await page.getByTestId('cloud-create').click();
  await expect(page.getByTestId('done')).toBeVisible({ timeout: 60_000 });
  const made = m.requests('POST', '/v2/spaces/keys');
  expect(made).toHaveLength(1);
  expect(JSON.parse(made[0].body).grants).toEqual([{ bucket: '', permission: 'fullaccess' }]);
  const keys = m.requests('POST', '/setup/keys');
  expect(keys).toHaveLength(1);
  expect(keys[0].body).toContain('BACKUP_KIND="s3"');
  expect(keys[0].body).toContain('BACKUP_S3_ACCESS_KEY="DO00EXAMPLEACCESS"');
  expect(keys[0].body).toContain('BACKUP_S3_SECRET_KEY="example/spaces+secret=0001"');
  expect(keys[0].body).toMatch(/BACKUP_S3_ENDPOINT="[a-z]+[0-9]\.digitaloceanspaces\.com"/);
  for (const r of m.log) if (r !== keys[0] && r.host !== 'api.digitalocean.com') expect(r.body ?? '').not.toContain('example/spaces+secret=0001');
});

test('linux: no backups is a choice the person makes, with a warning, and the done screen says backups are off', async ({ page, mocks }) => {
  const answered = (log) => log.some((r) => r.method === 'POST' && r.url.endsWith('/setup/answers'));
  const backup = { state: 'off', where: null, first: null, message: 'You chose no backups. Set them up any time in the Suslik app: Settings ▸ Backups.' };
  const m = await mocks({
    ip: '203.0.113.9',
    statuses: (log) => (!answered(log) ? status(['done', 'done', 'done', 'done', 'running'], { action: { kind: 'answers' } })
      : doneStatus('https://203-0-113-9.sslip.io', { backup }, { backup })),
  });
  await linuxCommandShown(page, m);
  await page.getByTestId('ai-choice-anthropic-key').click();
  await page.getByTestId('ai-anthropic-key').fill(KEY_A);
  await page.getByTestId('step-next').click();
  await page.getByTestId('owner-name').fill(NAME);
  await page.getByTestId('linux-continue').click();
  // Backups is a step of its own, with a default that needs nothing now: the app sets them up later.
  await expect(page.getByTestId('backup-choice-later')).toBeChecked();
  await page.getByTestId('backup-choice-none').click();
  await expect(page.getByText('Without backups, losing this server loses', { exact: false })).toBeVisible();
  await page.getByTestId('linux-backups-continue').click();
  await pasteAddress(page, 'https://k7m2qx-203-0-113-9.sslip.io');
  await expect(page.getByTestId('done')).toBeVisible({ timeout: 40_000 });
  await expect(page.getByTestId('done-backup')).toHaveText('Backups: off. You chose no backups. Set them up any time in the Suslik app: Settings ▸ Backups.');
  expect(m.requests('POST', '/setup/keys')).toHaveLength(0);
});

async function cloudSubscription(page, m) {
  await m.open();
  const id = (name) => page.getByTestId(name);
  await id('path-cloud').click();
  await id('ai-choice-claude-subscription').click();
  await id('step-next').click();
  await id('owner-name').fill(NAME);
  await id('step-next').click();
  await id('provider-hetzner').click();
  await id('cloud-token').fill(HZ_TOKEN);
  await checkToken(page);
  await id('backup-choice-none').click();
  await expect(id('cloud-create')).toBeEnabled();
  await expect(id('signin-early')).toHaveCount(0);
  await expect(id('signin-url')).toHaveCount(0);
}

test('cloud retries a stopped server without requiring a Claude code before Create', async ({ page, mocks }) => {
  await page.clock.install();
  const m = await mocks({ offAfter: 1, statuses: ['abort'] });
  const id = (name) => page.getByTestId(name);
  await cloudSubscription(page, m);
  await id('cloud-create').click();
  await expect(id('failure-again')).toBeVisible({ timeout: 30000 });
  await page.clock.fastForward('09:00');
  await id('failure-again').click();
  await id('confirm-replace').click();
  await expect(id('signin-early')).toHaveCount(0);
  expect(m.requests('POST', '/setup/signin')).toHaveLength(0);
  await expect.poll(() => m.requests('POST', '/v1/servers').length).toBe(2);
  expect(m.requests('DELETE', '/v1/servers/' + m.serverId)).toHaveLength(1);
});
