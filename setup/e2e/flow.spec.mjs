// SPDX-License-Identifier: AGPL-3.0-only
// The whole page flow against mocked providers and a mocked new server (mock/providers.mjs).
// Every test also checks that each request the page made went to an allowed host.
import { execFileSync } from 'node:child_process';
import { expect, test as base } from '@playwright/test';
import { BACKUP_SSH_KEY, DEFAULT_PAGE_ORIGIN, PROVIDER_HOSTS, doneStatus, mockAll, namePrefixOf, readCloudConfig, setupCodeOf, status } from './mock/providers.mjs';

const HZ_TOKEN = 'hz-example-token-0001';
const DO_TOKEN = 'dop_v1_example0001';
const KEY_A = 'sk-ant-api03-' + 'A1b2C3d4'.repeat(5);
const NAME = 'Ada Example';
const TZ = 'Europe/Berlin';
const PAIR = 'K7M2QX9P';
const CODE_RE = /^[A-Z2-7]{52}$/;

// The new server only under its own name, <prefix>-<dashed ip>, the prefix its cloud-init or setup.sh gave it.
const allowed = (host, label) => PROVIDER_HOSTS.includes(host) || host === `${label}.sslip.io` || host === `${label}.nip.io`;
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
      }
    }
  },
});

// Steps 1 and 2 of a path (steps.js): the AI and its key, then the name; `next` is step 2's button
// (step-next on the cloud path, linux-continue on the Linux one).
async function fillAi(page, { limit, next = 'step-next' } = {}) {
  await page.getByTestId('ai-choice-anthropic-key').click();
  await page.getByTestId('ai-anthropic-key').fill(KEY_A);
  if (limit) await page.getByTestId('ai-monthly-limit').fill(limit);
  await page.getByTestId('step-next').click();
  await page.getByTestId('owner-name').fill(NAME);
  await expect(page.getByTestId('owner-tz')).toHaveValue(TZ);
  if (next === 'linux-continue') await page.getByTestId('backup-choice-none').click();
  await page.getByTestId(next).click();
}

async function cloudReady(page, m, provider, token, ai = {}) {
  await m.open();
  await expect(page.locator('html')).toHaveAttribute('data-gate', 'ready');
  await page.getByTestId('path-cloud').click();
  await fillAi(page, ai);
  await page.getByTestId('provider-' + provider).click();
  await page.getByTestId('cloud-token').fill(token);
  await page.getByTestId('cloud-check').click();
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
    `SETUP_PAGE_ORIGIN="${DEFAULT_PAGE_ORIGIN}"`, `SUSLIK_NAME_PREFIX="${prefix}"`,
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

test('failure shows log tail, delete sends DELETE and says nothing more is billed', async ({ page, mocks }) => {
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
  await expect(page.getByText('Deleted. Nothing more is billed for it.')).toBeVisible();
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
  for (const r of m.log) if (r !== posted[0]) expect(r.url + JSON.stringify(r.headers) + r.body).not.toContain(KEY_B);
});

// Deleting a server ends its setup: nothing spins any more, and "Start again" opens the first step.
test('after Delete server nothing spins and Start again opens the first step', async ({ page, mocks }) => {
  await page.clock.install();
  const m = await hetznerCreated(page, mocks, { statuses: ['abort'] });
  await page.clock.fastForward('21:00');
  await expect(page.getByTestId('failure')).toHaveAttribute('data-kind', 'unanswered', { timeout: 30_000 });
  await page.getByTestId('failure-delete-server').click();
  await page.getByRole('button', { name: 'Delete ' + m.created().name }).click();
  await expect(page.getByText('Deleted. Nothing more is billed for it.')).toBeVisible();
  await expect(page.locator('.progress-steps li[data-state="running"]')).toHaveCount(0);
  await expect(page.getByTestId('progress-step-waiting')).not.toHaveAttribute('data-state', 'running');
  const spinning = await page.locator('.progress-steps li').evaluateAll((lis) => lis.filter((li) => getComputedStyle(li, '::before').animationName !== 'none').length);
  expect(spinning).toBe(0);
  await page.getByTestId('progress-start-again').click();
  await expect(page.getByTestId('ai-choice-anthropic-key')).toBeVisible();
  await expect(page.getByTestId('failure')).toHaveCount(0);
});

test('reload after create offers resume and delete', async ({ page, mocks }) => {
  const m = await hetznerCreated(page, mocks, { statuses: (log, n) => (n < 2 ? status(['running']) : status(['done', 'done', 'running'])) });
  const code = setupCodeOf(JSON.parse(m.requests('POST', '/v1/servers')[0].body).user_data);
  const dialogs = [];
  page.on('dialog', (d) => { dialogs.push(d.type()); d.accept(); });
  await page.reload();
  expect(dialogs).toContain('beforeunload');
  await expect(page.getByTestId('cloud-resume')).toBeVisible();
  await expect(page.getByTestId('cloud-delete')).toBeVisible();
  await expect(page.getByTestId('cloud-create')).toHaveCount(0);
  const before = m.log.length;
  await page.getByTestId('cloud-token').fill(HZ_TOKEN);
  await page.getByTestId('cloud-resume').click();
  await expect(page.getByTestId('server-address')).toHaveText(m.ip);
  const after = m.log.slice(before);
  expect(after.some((r) => r.method === 'GET' && new URL(r.url).pathname === '/v1/servers/' + m.serverId)).toBe(true);
  expect(m.requests('POST', '/v1/servers')).toHaveLength(1);
  // The resumed polls carry the original setup code (the mock answers 403 to any other) and the
  // progress moves on.
  await expect(page.getByTestId('progress-step-fetch')).toHaveAttribute('data-state', 'running', { timeout: 30_000 });
  const resumedPolls = m.log.slice(before).filter((r) => r.method === 'GET' && r.url.endsWith('/setup/status'));
  expect(resumedPolls.length).toBeGreaterThan(0);
  for (const p of resumedPolls) expect(p.headers['x-setup-code']).toBe(code);
  expect(m.requests('POST', '/v1/servers')).toHaveLength(1);
});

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

test('reload after create, then delete, sends DELETE and says nothing more is billed', async ({ page, mocks }) => {
  const m = await hetznerCreated(page, mocks, { statuses: [status(['running'])] });
  page.on('dialog', (d) => d.accept());
  await page.reload();
  await page.getByTestId('cloud-token').fill(HZ_TOKEN);
  await page.getByTestId('cloud-delete').click();
  await expect(page.getByText('Deleted. Nothing more is billed for it.')).toBeVisible();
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
  await page.getByTestId('cloud-check').click();
  await expect(page.getByTestId('cloud-region')).toBeVisible();
  expect(m.log.some((r) => r.host === 'api.digitalocean.com' && r.headers.authorization === 'Bearer ' + DO_TOKEN)).toBe(true);
  expect(m.log.filter((r) => r.host === 'api.hetzner.cloud')).toHaveLength(0);
});

test('the AI step says where the key goes on each path', async ({ page, mocks }) => {
  const m = await mocks();
  await m.open();
  await page.getByTestId('path-cloud').click();
  await expect(page.getByText('Your key goes only to your new server, inside its setup data, which your cloud provider also keeps.')).toBeVisible();
  await page.getByTestId('step-back').click();
  await page.getByTestId('path-linux').click();
  await expect(page.getByText('A key goes only to your new server.')).toBeVisible();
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
  expect(m.log).toHaveLength(0);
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
  await page.getByTestId('cloud-check').click();
  await expect(page.getByTestId('cloud-region')).toBeVisible();
});

test('delete after a reload, then a new server can be created', async ({ page, mocks }) => {
  const m = await hetznerCreated(page, mocks, { statuses: [status(['running'])] });
  page.on('dialog', (d) => d.accept());
  await page.reload();
  await page.getByTestId('cloud-token').fill(HZ_TOKEN);
  await page.getByTestId('cloud-delete').click();
  await expect(page.getByText('Deleted. Nothing more is billed for it.')).toBeVisible();
  await page.getByTestId('provider-hetzner').click();
  await page.getByTestId('cloud-token').fill(HZ_TOKEN);
  await page.getByTestId('cloud-check').click();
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
  await page.getByTestId('cloud-check').click();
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
  await page.getByTestId('cloud-create').click();
  await expect(page.getByTestId('server-address')).toHaveText(m.ip);
  const posts = m.requests('POST', '/v1/servers');
  expect(posts).toHaveLength(2);
  const second = readCloudConfig(JSON.parse(posts[1].body).user_data).answers;
  expect(lines(second)).toEqual(lines([
    `OWNER_NAME="${NAME}"`, `OWNER_TZ="${TZ}"`, 'AI_PROVIDER="claude-subscription"', 'MEMORY_IMPORT_CAP="20%"', `SETUP_PAGE_ORIGIN="${DEFAULT_PAGE_ORIGIN}"`,
    `SUSLIK_NAME_PREFIX="${namePrefixOf(JSON.parse(posts[1].body).user_data)}"`,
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
  // the new server's progress promises its minutes again
  await expect(page.getByRole('heading', { name: 'Setting up your server' })).toBeVisible({ timeout: 30_000 });
  await expect(page.locator('.step-count')).toHaveText('Step 4 of 5 · about 10 minutes, keep this tab open');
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
  await expect(page.getByText('The machine needs a public IP address, with ports 80 and 443 reachable')).toBeVisible();
  const command = await page.getByTestId('linux-command').innerText();
  // downloads, checks against the build's SHA-256 (all zeros in this test build), and only then runs it
  expect(command).toMatch(/^curl -fsSLo suslik-setup\.sh https:\/\/github\.com\/jagajaga\/suslik\/releases\/download\/v0\.0\.0-test\/setup\.sh && echo '0{64}  suslik-setup\.sh' \| sha256sum -c - && sudo sh suslik-setup\.sh [A-Z2-7]{52}$/);
  const code = command.split(' ').at(-1);
  await expect(page.getByTestId('linux-checksum')).toHaveText('0'.repeat(64));
  // a bare IP address names no prefix: the page asks for the address setup.sh prints
  await page.getByTestId('linux-server').fill('203.0.113.9');
  await expect(page.getByText('That is not a public address like https://k7m2qx-203-0-113-7.sslip.io.')).toBeVisible();
  await page.getByTestId('linux-server').fill('https://k7m2qx-203-0-113-9.sslip.io');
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
    'MEMORY_IMPORT_CAP="5/day"',
  ].join('\n')));
  expect(posted[0].body).not.toContain(code);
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
    await page.getByTestId('linux-server').fill('https://k7m2qx-203-0-113-9.sslip.io');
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
  await page.getByTestId('linux-server').fill('https://k7m2qx-203-0-113-9.sslip.io');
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
  await page.getByTestId('linux-server').fill('https://k7m2qx-203-0-113-9.sslip.io');
  await expect(page.getByTestId('done')).toBeVisible({ timeout: 30_000 });
});

test('claude sign-in pastes the code back', async ({ page, mocks }) => {
  const signed = (log) => log.some((r) => r.method === 'POST' && r.url.endsWith('/setup/signin'));
  const signIn = { kind: 'sign-in', provider: 'claude-subscription', url: 'https://claude.ai/oauth/authorize?code=true&state=example', user_code: null, needs_code: true, expires: 1795001800 };
  const m = await mocks({
    ip: '203.0.113.10',
    statuses: (log) => (signed(log) ? doneStatus('https://203-0-113-10.sslip.io', { result: { ...doneStatus('x').result, server_url: 'https://203-0-113-10.sslip.io', graph: 'off-no-openai-key' } })
      : status(['done', 'done', 'done', 'done', 'done', 'done', 'running'], { action: signIn })),
  });
  await linuxCommandShown(page, m);
  await page.getByTestId('ai-choice-claude-subscription').click();
  await expect(page.getByText("Subscription sign-in is not an officially supported way for other apps to use these plans, may stop working without notice and counts against the plan's limits.")).toBeVisible();
  await page.getByTestId('ai-choice-claude-subscription').click();
  // the optional key says what it is for; the import runs on the subscription: its share is offered
  await page.getByTestId('ai-openai-optional').locator('summary').click();
  await expect(page.getByText('Not needed: your subscription also remembers what you tell Suslik in chat.', { exact: false })).toBeVisible();
  await page.getByTestId('step-next').click();
  await expect(page.getByTestId('ai-import-share-20')).toHaveAttribute('aria-pressed', 'true');
  await page.getByTestId('owner-name').fill(NAME);
  await page.getByTestId('backup-choice-none').click();
  await page.getByTestId('linux-continue').click();
  await page.getByTestId('linux-server').fill('https://k7m2qx-203-0-113-10.sslip.io');
  await expect(page.getByTestId('signin-url')).toHaveAttribute('href', signIn.url, { timeout: 30_000 });
  await page.getByTestId('signin-paste').fill('example#Code_123');
  await page.getByTestId('signin-send').click();
  await expect(page.getByTestId('done')).toBeVisible({ timeout: 30_000 });
  await expect(page.getByTestId('done-graph-off')).toBeVisible();
  const signin = m.requests('POST', '/setup/signin');
  expect(signin).toHaveLength(1);
  expect(signin[0].host).toMatch(/^k7m2qx-203-0-113-10\.(sslip|nip)\.io$/);
  expect(JSON.parse(signin[0].body)).toEqual({ code: 'example#Code_123' });
  for (const r of m.log) if (r !== signin[0]) expect(r.body).not.toContain('example#Code_123');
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
    'MEMORY_IMPORT_CAP="5/day"', `SETUP_PAGE_ORIGIN="${DEFAULT_PAGE_ORIGIN}"`, `SUSLIK_NAME_PREFIX="${namePrefixOf(text)}"`,
  ].join('\n')));
  const code = codeOf(cc.runcmd);
  expect(code).toMatch(CODE_RE);
  expect(cc.answers).not.toContain(code);
  expect(m.log).toHaveLength(0);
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
    if (all.includes(KEY_A)) expect(r.host, r.url).toBe('api.hetzner.cloud');
    if (PROVIDER_HOSTS.includes(r.host)) expect(r.headers.authorization).toBe('Bearer ' + HZ_TOKEN);
    else {
      expect(all).not.toContain(HZ_TOKEN);
      expect(r.headers['x-setup-code']).toBe(code);
    }
  }
});

// A reload comes back to the step it was on (steps.js wizardMemory), with the AI choice and the name,
// but never a key: the key is typed again, so a key choice comes back to step 1.
test('a reload keeps the step and the answers, never a key', async ({ page, mocks }) => {
  const m = await mocks();
  await m.open();
  await expect(page.locator('html')).toHaveAttribute('data-gate', 'ready');
  await page.getByTestId('path-cloud').click();
  await expect(page.getByTestId('stepper')).toHaveAttribute('data-step', '1');
  await page.getByTestId('ai-choice-anthropic-key').click();
  await expect(page.getByTestId('step-next')).toBeDisabled();
  await page.getByTestId('ai-anthropic-key').fill('sk-nope');
  await expect(page.getByText("That doesn't look like an Anthropic API key")).toBeVisible();
  await page.getByTestId('ai-anthropic-key').fill(KEY_A);
  await expect(page.getByText('Looks like an Anthropic key.')).toBeVisible();
  await page.getByTestId('step-next').click();
  await page.getByTestId('owner-name').fill(NAME);
  await expect(page.getByTestId('stepper')).toHaveAttribute('data-step', '2');
  const kept = await page.evaluate(() => JSON.stringify({ ...sessionStorage }) + JSON.stringify({ ...localStorage }));
  expect(kept).not.toContain(KEY_A.slice(0, 16));
  await page.reload();
  await expect(page.getByTestId('stepper')).toHaveAttribute('data-step', '1');
  await expect(page.getByTestId('ai-choice-anthropic-key')).toHaveAttribute('aria-checked', 'true');
  await expect(page.getByTestId('ai-anthropic-key')).toHaveValue('');
  // the subscription needs no key: a reload on step 2 stays there, the name still typed
  await page.getByTestId('ai-choice-claude-subscription').click();
  await page.getByTestId('step-next').click();
  await expect(page.getByTestId('owner-name')).toHaveValue(NAME);
  await page.reload();
  await expect(page.getByTestId('stepper')).toHaveAttribute('data-step', '2');
  await expect(page.getByTestId('owner-name')).toHaveValue(NAME);
  // back to the start forgets it all
  await page.getByTestId('step-back').click();
  await page.getByTestId('step-back').click();
  await page.reload();
  await expect(page.getByTestId('path-cloud')).toBeVisible();
  expect(m.log).toHaveLength(0);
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
  await expect(page.getByTestId('linux-continue')).toBeDisabled();
  await expect(page.getByTestId('step-hint')).toContainText('Choose where backups go');
  await page.getByTestId('backup-choice-none').click();
  await expect(page.getByText('Without backups, losing this server loses', { exact: false })).toBeVisible();
  await page.getByTestId('linux-continue').click();
  await page.getByTestId('linux-server').fill('https://k7m2qx-203-0-113-9.sslip.io');
  await expect(page.getByTestId('done')).toBeVisible({ timeout: 40_000 });
  await expect(page.getByTestId('done-backup')).toHaveText('Backups: off. You chose no backups. Set them up any time in the Suslik app: Settings ▸ Backups.');
  expect(m.requests('POST', '/setup/keys')).toHaveLength(0);
});
