// SPDX-License-Identifier: AGPL-3.0-only
// Mocked Hetzner, DigitalOcean and new-server endpoints for the setup page, as Playwright routes.
// Every request the page makes is recorded (url, method, headers, body, whether the server's
// address was on screen when a status request arrived), so tests assert what went where.
// Synthetic data only: RFC 5737 addresses, example names.
import { createHash, createHmac } from 'node:crypto';
import { readFileSync } from 'node:fs';
import { join } from 'node:path';

const fixtures = join(import.meta.dirname, '..', '..', 'test', 'fixtures');
const builtPage = join(import.meta.dirname, '..', '..', 'dist', 'suslik-setup.html');
// The origin the release's setup.sh bakes in when the answers carry no SETUP_PAGE_ORIGIN (contract §1).
// The official page (https://jagajaga.me/suslik/setup) and its origin, a release's default.
export const DEFAULT_PAGE_ORIGIN = new URL('https://jagajaga.me/suslik/setup').origin;
const fixture = (name) => readFileSync(join(fixtures, name), 'utf8');

export const PROVIDER_HOSTS = ['api.hetzner.cloud', 'api.hetzner.com', 'api.digitalocean.com'];
// Where the page checks a key before it is used (each key to its own service only), and the relay the
// Linux command reports its address through.
export const KEY_CHECK_HOSTS = ['api.anthropic.com', 'api.openai.com', 'api.elevenlabs.io', 'api.deepseek.com', 'api.fireflies.ai'];
export const RELAY_HOST = 'ntfy.sh';
// A key that contains this is refused by its service's check (401; Fireflies: 500, as it answers).
export const BAD_KEY_MARK = 'Refused';

// The relay report the machine posts (scripts/setup_boot.py): topic and mac from the setup code.
export const relayTopicOf = (code) => createHash('sha256').update('suslik-relay-topic\n' + code).digest('hex').slice(0, 32);
// Only the key checks, for a page driven without the other mocks (visual.spec): a key is accepted unless it carries
// BAD_KEY_MARK, and no request leaves the machine.
export async function mockKeyChecks(page) {
  for (const host of KEY_CHECK_HOSTS) {
    await page.route(`https://${host}/**`, (route) => {
      if (route.request().method() === 'OPTIONS') return route.fulfill({ status: 204, headers: { ...PROVIDER_CORS, 'access-control-allow-headers': '*' } });
      const h = route.request().headers();
      const bad = [h.authorization, h['x-api-key'], h['xi-api-key']].some((v) => (v ?? '').includes(BAD_KEY_MARK));
      return route.fulfill({ status: bad ? 401 : 200, headers: { 'content-type': 'application/json', ...PROVIDER_CORS }, body: '{}' });
    });
  }
}

export function relayLine(code, address) {
  const mac = createHmac('sha256', code).update('suslik-relay\n' + address).digest('hex');
  return JSON.stringify({ id: 'm1', time: 1795000000, event: 'message', topic: relayTopicOf(code), message: JSON.stringify({ v: 1, address, mac }) });
}
// The new server's own key for a Storage Box (status backup_ssh_key), invented
export const BACKUP_SSH_KEY = 'ssh-ed25519 ' + 'AAAAC3NzaC1lZDI1NTE5AAAAI' + 'x'.repeat(43) + ' suslik-backup';

// The providers answer any origin; credentials are never sent.
const PROVIDER_CORS = {
  'access-control-allow-origin': '*',
  'access-control-allow-methods': 'GET, POST, PUT, DELETE, OPTIONS',
  'access-control-allow-headers': 'Authorization, Content-Type',
  'access-control-max-age': '600',
};

// Contract §3: allowed origins are SETUP_PAGE_ORIGIN and `null`; the allow header is the request's
// Origin when allowed, else SETUP_PAGE_ORIGIN (so the browser refuses the answer); never *.
function serverCors(origin, pageOrigin) {
  const allowed = origin === 'null' || origin === pageOrigin;
  return {
    'access-control-allow-origin': allowed ? origin : pageOrigin,
    vary: 'Origin',
    'access-control-allow-methods': 'GET, POST',
    'access-control-allow-headers': 'X-Setup-Code, Content-Type',
    'cache-control': 'no-store',
  };
}

export const STEP_IDS = ['boot', 'docker', 'fetch', 'certificate', 'install', 'database', 'assistant', 'backups', 'suslik'];

// A status body: `states` lists the state of the first steps, the rest are pending.
export function status(states, extra = {}) {
  const now = Math.floor(Date.now() / 1000);
  const steps = STEP_IDS.map((id, i) => (states[i] ? { id, state: states[i], started: now - 30 } : { id }));
  return { steps, failed: null, action: null, done: false, result: null, backup_ssh_key: BACKUP_SSH_KEY, ...extra };
}

export function doneStatus(serverUrl, extra = {}, result = {}) {
  return status(STEP_IDS.map(() => 'done'), {
    done: true,
    result: {
      server_url: serverUrl,
      pair_code: 'K7M2QX9P',
      pair_expires: Math.floor(Date.now() / 1000) + 900,
      owner: { username: 'owner', password: 'example-password-1', totp_uri: 'otpauth://totp/Suslik:owner?secret=JBSWY3DPEHPK3PXP&issuer=Suslik' },
      graph: 'on',
      ...result,
    },
    ...extra,
  });
}

const json = (route, status, body, headers) => route.fulfill({ status, headers: { 'content-type': 'application/json', ...headers }, body: body === null ? '' : JSON.stringify(body) });

/** Install the routes on `page`. opts:
 *  ip: the new server's address ('203.0.113.7'); serverId: the provider's id (4242);
 *  namePrefix: the install's name prefix a Linux server was set up with ('k7m2qx'; '' for none). A
 *    server made from a create takes the SUSLIK_NAME_PREFIX of its cloud-init instead. The server
 *    answers only at <prefix>-<dashed ip>.sslip.io and the nip.io twin;
 *  statuses: the status bodies in order (the last one repeats), each a body, {code} or 'abort' (no
 *    answer, as from a server that is not up); or a
 *    function (log, n) giving the n-th answer from what the page sent so far;
 *  dropletIpAfter: DigitalOcean answers this many getServer polls without an address;
 *  pageOrigin: where open() serves the built page (default DEFAULT_PAGE_ORIGIN, at /suslik/setup, as served);
 *  code: () => the setup code the server accepts (default: the one in the create's cloud-init);
 *  createFails: how the n-th create is answered although the server is made: 'abort' (no answer),
 *    'garbage' (a 201 that is not JSON) or a status (an error body); null or absent: normally;
 *  findEmpty: this many lookups by name find nothing, as if the provider listed the server late;
 *  findRefused: this many lookups by name answer 401 first, as if the token had been revoked;
 *  answersFail: how the n-th POST /setup/answers is answered: 'abort' or a status (with an error
 *    body); absent: 204;
 *  offAfter: the first server made is switched off (as its cloud-init does when setup stops before the
 *    server can answer) from this many lookups by id on: GET /v1/servers/<id> or /v2/droplets/<id> says
 *    status "off". A server made after it (Try again) runs;
 *  relay: () => {code, address} or null: what the Linux machine has reported through ntfy.sh so far
 *    (default: nothing; the address is pasted). A poll of another topic finds nothing;
 *  keyStatus: (host, key) => the status a key check answers (default 200, or a refusal for BAD_KEY_MARK). */
export async function mockAll(page, opts = {}) {
  const ip = opts.ip ?? '203.0.113.7';
  const serverId = opts.serverId ?? 4242;
  const dashed = ip.replaceAll('.', '-');
  const statuses = opts.statuses ?? [status(['running']), doneStatus(`https://${dashed}.sslip.io`)];
  const log = [];
  let statusAt = 0;
  let created = null;
  let dropletPolls = 0;
  let creates = 0;
  let finds = 0;
  let refusedFinds = 0;
  let answerPosts = 0;
  let made = 0;
  const createdAll = [];
  let idPolls = 0;
  const off = () => made === 1 && opts.offAfter !== undefined && idPolls > opts.offAfter;
  const listed = () => created && finds++ >= (opts.findEmpty ?? 0);
  // A create the provider made but answered badly (opts.createFails); undefined: answer normally.
  const createAnswer = (route) => {
    const how = (opts.createFails ?? [])[creates++];
    if (how === 'abort') return route.abort('connectionreset');
    if (how === 'garbage') return route.fulfill({ status: 201, headers: PROVIDER_CORS, body: 'not json' });
    if (typeof how === 'number') return json(route, how, { error: { code: 'unavailable', message: 'try again later' } }, PROVIDER_CORS);
    return undefined;
  };
  const pageOrigin = opts.pageOrigin ?? DEFAULT_PAGE_ORIGIN;
  const pageUrl = pageOrigin + '/suslik/setup';
  // The server's SETUP_PAGE_ORIGIN: from the answers in the cloud-init, else the release default.
  const serverPageOrigin = () => {
    const answers = created ? readCloudConfig(created.user_data).answers ?? '' : '';
    return /^SETUP_PAGE_ORIGIN="([^"]*)"$/m.exec(answers)?.[1] ?? DEFAULT_PAGE_ORIGIN;
  };
  const expectedCode = () => (opts.code ? opts.code() : created ? setupCodeOf(created.user_data) : null);
  // The server's first label: <prefix>-<dashed ip> (contract §1, SUSLIK_NAME_PREFIX).
  const label = () => {
    const prefix = created ? namePrefixOf(created.user_data) : (opts.namePrefix ?? 'k7m2qx');
    return prefix ? `${prefix}-${dashed}` : dashed;
  };

  await page.route(pageUrl, (route) => route.fulfill({ status: 200, headers: { 'content-type': 'text/html; charset=utf-8' }, body: readFileSync(builtPage, 'utf8') }));

  page.on('request', (req) => {
    const u = new URL(req.url());
    if (u.protocol === 'data:' || u.protocol === 'file:' || u.hostname === '127.0.0.1' || req.url() === pageUrl) return;
    if (!log.some((r) => r.request === req)) log.push({ request: req, url: req.url(), host: u.hostname, method: req.method(), headers: req.headers(), body: req.postData() ?? '' });
  });
  const entry = (req) => {
    let e = log.find((r) => r.request === req);
    if (!e) {
      const u = new URL(req.url());
      e = { request: req, url: req.url(), host: u.hostname, method: req.method(), headers: req.headers(), body: req.postData() ?? '' };
      log.push(e);
    }
    return e;
  };

  const hetznerServer = (withIp, status = 'initializing') => ({
    id: serverId, name: created?.name ?? opts.name ?? 'suslik-xxxx', status,
    public_net: { ipv4: withIp ? { ip } : null, ipv6: null },
  });
  const droplet = (withIp, status = 'new') => ({
    id: serverId, name: created?.name ?? opts.name ?? 'suslik-xxxx', status,
    networks: { v4: withIp ? [{ ip_address: '10.130.0.2', type: 'private' }, { ip_address: ip, type: 'public' }] : [] },
  });

  await page.route('https://api.hetzner.cloud/**', async (route) => {
    const req = route.request();
    if (req.method() === 'OPTIONS') return route.fulfill({ status: 204, headers: PROVIDER_CORS });
    const e = entry(req);
    const u = new URL(req.url());
    if (req.headers().authorization !== 'Bearer ' + (opts.token ?? 'hz-example-token-0001')) return json(route, 401, { error: { code: 'unauthorized', message: 'unable to authenticate' } }, PROVIDER_CORS);
    if (u.pathname === '/v1/locations') return route.fulfill({ status: 200, headers: { 'content-type': 'application/json', ...PROVIDER_CORS }, body: fixture('hetzner-locations.json') });
    if (u.pathname === '/v1/server_types') return route.fulfill({ status: 200, headers: { 'content-type': 'application/json', ...PROVIDER_CORS }, body: fixture('hetzner-server-types.json') });
    if (u.pathname === '/v1/servers' && req.method() === 'POST') {
      created = JSON.parse(e.body);
      createdAll.push(created);
      made++;
      const bad = createAnswer(route);
      if (bad) return bad;
      return json(route, 201, { server: hetznerServer(true), action: { id: 1, command: 'create_server', status: 'running' }, root_password: null }, PROVIDER_CORS);
    }
    if (u.pathname === '/v1/servers' && req.method() === 'GET' && refusedFinds++ < (opts.findRefused ?? 0)) {
      return json(route, 401, { error: { code: 'unauthorized', message: 'unable to authenticate' } }, PROVIDER_CORS);
    }
    if (u.pathname === '/v1/servers' && req.method() === 'GET') return json(route, 200, { servers: listed() ? [hetznerServer(true)] : [] }, PROVIDER_CORS);
    if (u.pathname === `/v1/servers/${serverId}` && req.method() === 'GET') {
      idPolls++;
      return json(route, 200, { server: hetznerServer(true, off() ? 'off' : 'running') }, PROVIDER_CORS);
    }
    if (u.pathname === `/v1/servers/${serverId}` && req.method() === 'DELETE') return json(route, 200, { action: { id: 2, command: 'delete_server', status: 'running' } }, PROVIDER_CORS);
    return json(route, 404, { error: { code: 'not_found', message: 'not found' } }, PROVIDER_CORS);
  });

  // Storage Boxes (api.hetzner.com): made initializing, active after opts.boxPolls GETs (2), deleted with an action.
  // opts.boxCreate: a status to refuse the create with.
  let boxGets = 0;
  const box = (active) => ({ id: 9001, name: 'suslik-backups', status: active ? 'active' : 'initializing',
    server: active ? 'u123456.your-storagebox.de' : null, username: active ? 'u123456' : null });
  await page.route('https://api.hetzner.com/**', async (route) => {
    const req = route.request();
    if (req.method() === 'OPTIONS') return route.fulfill({ status: 204, headers: PROVIDER_CORS });
    const e = entry(req);
    const u = new URL(req.url());
    if (req.headers().authorization !== 'Bearer ' + (opts.token ?? 'hz-example-token-0001')) return json(route, 401, { error: { code: 'unauthorized', message: 'unable to authenticate' } }, PROVIDER_CORS);
    if (u.pathname === '/v1/storage_boxes' && req.method() === 'POST') {
      e.json = JSON.parse(e.body);
      if (opts.boxCreate) return json(route, opts.boxCreate, { error: { code: 'forbidden', message: 'insufficient permissions' } }, PROVIDER_CORS);
      return json(route, 201, { storage_box: box(false), action: { id: 3, command: 'create', status: 'running' } }, PROVIDER_CORS);
    }
    if (u.pathname === '/v1/storage_boxes/9001' && req.method() === 'GET') return json(route, 200, { storage_box: box(++boxGets > (opts.boxPolls ?? 2)) }, PROVIDER_CORS);
    if (u.pathname === '/v1/storage_boxes/9001' && req.method() === 'DELETE') return json(route, 201, { action: { id: 4, command: 'delete_storage_box', status: 'running' } }, PROVIDER_CORS);
    return json(route, 404, { error: { code: 'not_found', message: 'not found' } }, PROVIDER_CORS);
  });

  await page.route('https://api.digitalocean.com/**', async (route) => {
    const req = route.request();
    if (req.method() === 'OPTIONS') return route.fulfill({ status: 204, headers: PROVIDER_CORS });
    const e = entry(req);
    const u = new URL(req.url());
    if (req.headers().authorization !== 'Bearer ' + (opts.token ?? 'dop_v1_example0001')) return json(route, 401, { id: 'Unauthorized', message: 'Unable to authenticate you' }, PROVIDER_CORS);
    if (u.pathname === '/v2/account') return json(route, 200, { account: { status: 'active', email_verified: true } }, PROVIDER_CORS);
    if (u.pathname === '/v2/regions') return route.fulfill({ status: 200, headers: { 'content-type': 'application/json', ...PROVIDER_CORS }, body: fixture('do-regions.json') });
    if (u.pathname === '/v2/sizes') return route.fulfill({ status: 200, headers: { 'content-type': 'application/json', ...PROVIDER_CORS }, body: fixture('do-sizes.json') });
    if (u.pathname === '/v2/spaces/keys' && req.method() === 'POST') {
      e.json = JSON.parse(e.body);
      return json(route, 201, { key: { name: e.json.name, access_key: 'DO00EXAMPLEACCESS', secret_key: 'example/spaces+secret=0001', grants: e.json.grants, created_at: '2026-01-01T00:00:00Z' } }, PROVIDER_CORS);
    }
    if (u.pathname === '/v2/spaces/keys/DO00EXAMPLEACCESS' && req.method() === 'DELETE') return route.fulfill({ status: 204, headers: PROVIDER_CORS, body: '' });
    if (u.pathname === '/v2/droplets' && req.method() === 'POST') {
      created = JSON.parse(e.body);
      createdAll.push(created);
      made++;
      const bad = createAnswer(route);
      if (bad) return bad;
      return json(route, 202, { droplet: droplet(false) }, PROVIDER_CORS);
    }
    if (u.pathname === '/v2/droplets' && req.method() === 'GET') return json(route, 200, { droplets: listed() ? [droplet(true)] : [] }, PROVIDER_CORS);
    if (u.pathname === `/v2/droplets/${serverId}` && req.method() === 'GET') {
      dropletPolls++;
      idPolls++;
      return json(route, 200, { droplet: droplet(dropletPolls > (opts.dropletIpAfter ?? 0), off() ? 'off' : 'active') }, PROVIDER_CORS);
    }
    if (u.pathname === `/v2/droplets/${serverId}` && req.method() === 'DELETE') return route.fulfill({ status: 204, headers: PROVIDER_CORS, body: '' });
    return json(route, 404, { id: 'not_found', message: 'not found' }, PROVIDER_CORS);
  });

  // Key checks: one route per service, each answering only its own path (Gate/Check.lean).
  const keyOf = (h) => (h.authorization ?? '').replace(/^Bearer /, '') || h['x-api-key'] || h['xi-api-key'] || '';
  for (const host of KEY_CHECK_HOSTS) {
    await page.route(`https://${host}/**`, async (route) => {
      const req = route.request();
      if (req.method() === 'OPTIONS') return route.fulfill({ status: 204, headers: { ...PROVIDER_CORS, 'access-control-allow-headers': 'Authorization, Content-Type, X-Api-Key, Xi-Api-Key, Anthropic-Version, Anthropic-Dangerous-Direct-Browser-Access' } });
      entry(req);
      const key = keyOf(req.headers());
      const refused = host === 'api.fireflies.ai' ? 500 : 401;
      const code = opts.keyStatus ? opts.keyStatus(host, key) : key.includes(BAD_KEY_MARK) ? refused : 200;
      return json(route, code, code === 200 ? { ok: true } : { error: { type: 'authentication_error', message: 'invalid x-api-key' } }, PROVIDER_CORS);
    });
  }

  await page.route(`https://${RELAY_HOST}/**`, async (route) => {
    const req = route.request();
    if (req.method() === 'OPTIONS') return route.fulfill({ status: 204, headers: PROVIDER_CORS });
    entry(req);
    const u = new URL(req.url());
    const told = opts.relay ? opts.relay() : null;
    const body = told && u.pathname === `/${relayTopicOf(told.code)}/json` ? relayLine(told.code, told.address) + '\n' : '';
    return route.fulfill({ status: 200, headers: { 'content-type': 'application/x-ndjson', ...PROVIDER_CORS }, body });
  });

  const server = async (route) => {
    const req = route.request();
    const origin = req.headers().origin;
    const cors = serverCors(origin, serverPageOrigin());
    if (req.method() === 'OPTIONS') return route.fulfill({ status: 204, headers: cors });
    const e = entry(req);
    const u = new URL(req.url());
    if (u.hostname !== `${label()}.sslip.io` && u.hostname !== `${label()}.nip.io`) return route.abort('connectionrefused');
    e.origin = origin;
    const code = expectedCode();
    if (code !== null && req.headers()['x-setup-code'] !== code) return route.fulfill({ status: 403, headers: cors, body: '' });
    if (u.pathname === '/setup/status' && req.method() === 'GET') {
      e.addressShown = await page.getByTestId('server-address').isVisible().catch(() => false);
      const answer = typeof statuses === 'function' ? statuses(log, statusAt) : statuses[Math.min(statusAt, statuses.length - 1)];
      statusAt++;
      if (answer === 'abort') return route.abort('connectionrefused');
      if (answer && answer.code !== undefined) return route.fulfill({ status: answer.code, headers: cors, body: '' });
      return json(route, 200, answer, cors);
    }
    if (u.pathname === '/setup/answers' && req.method() === 'POST') {
      const how = (opts.answersFail ?? [])[answerPosts++];
      if (how === 'abort') return route.abort('connectionreset');
      if (typeof how === 'number') return json(route, how, { error: 'OWNER_NAME is not allowed here' }, cors);
    }
    if (['/setup/answers', '/setup/signin', '/setup/retry', '/setup/keys'].includes(u.pathname) && req.method() === 'POST') {
      return route.fulfill({ status: 204, headers: cors, body: '' });
    }
    return route.fulfill({ status: 404, headers: cors, body: '' });
  };
  await page.route('https://*.sslip.io/**', server);
  await page.route('https://*.nip.io/**', server);

  return {
    log,
    ip,
    pageOrigin,
    open: () => page.goto(pageUrl),
    dashed,
    label,
    serverId,
    created: () => created,
    made: () => made,
    // every server's first label, in the order made (Try again makes a second one)
    labels: () => (createdAll.length ? createdAll.map((c) => `${namePrefixOf(c.user_data)}-${dashed}`) : [label()]),
    requests: (method, pathPrefix) => log.filter((r) => r.method === method && new URL(r.url).pathname.startsWith(pathPrefix)),
  };
}

// The setup code a cloud-config hands to setup.sh (the last word of its runcmd).
export function setupCodeOf(userData) {
  return /sh \/root\/suslik-setup\.sh ([A-Z2-7]+) \|\| \{/m.exec(userData)?.[1] ?? null;
}

// The name prefix a cloud-config hands to the server (SUSLIK_NAME_PREFIX in its answers file).
export function namePrefixOf(userData) {
  return /^SUSLIK_NAME_PREFIX="([^"]*)"$/m.exec(readCloudConfig(userData).answers ?? '')?.[1] ?? '';
}

// The cloud-config the page sent as user_data: the answers file and the runcmd line.
export function readCloudConfig(userData) {
  const content = /\n\s+content: (\S+)\n/.exec(userData);
  const runcmd = /\nruncmd:\n\s+- (.+)\n?/.exec(userData);
  return {
    answers: content ? Buffer.from(content[1], 'base64').toString('utf8') : null,
    runcmd: runcmd ? runcmd[1] : null,
  };
}
