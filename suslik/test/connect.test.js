// SPDX-License-Identifier: AGPL-3.0-only

// Settings ▸ Connections (src/connect.js) and Settings → Secrets without the web panel (LocalPanel), against a fake of
// the stack's connector (scripts/connector.py; tests/test_connector.py checks the real one). Guards: owner only, off
// without a connector, the six connections and their states, only documented fields (no value, no token, no http
// address) reach the apps, a module switch refuses missing keys, a device is set up with the owner's code once, and a
// key goes to the connector signed and is never answered back or logged.
import { test } from 'node:test';
import assert from 'node:assert/strict';
import crypto from 'node:crypto';
import fs from 'node:fs';
import os from 'node:os';
import path from 'node:path';
import { openDb, Store } from '../src/db.js';
import { Auth, totpAt, base32Decode } from '../src/auth.js';
import { Bridge } from '../src/bridge.js';
import { buildServer } from '../src/server.js';
import { loadConfig } from './test-config.js';
import { Secrets, keyId } from '../src/secrets.js';
import { Connect, ConnectClient, LocalPanel, connections, CONNECTIONS, googleCallback, googleSetup, googleLinks, GOOGLE_PATHS } from '../src/connect.js';
import { FakeOpenClaw } from './fake-openclaw.js';

const SECRET = Buffer.from('12345678901234567890');
const step = () => Math.floor(Date.now() / 30_000);
const TOKEN = 'c'.repeat(64);
const VALUE = 'serp-GATEWAYVALUE-9z9z';
const BOT = '123456789:' + 'B'.repeat(35);

class DeviceKey {
  constructor () {
    const { publicKey, privateKey } = crypto.generateKeyPairSync('ec', { namedCurve: 'prime256v1' });
    this.priv = privateKey;
    this.pub = publicKey.export({ type: 'spki', format: 'der' }).toString('base64');
  }

  sign (text) { return crypto.sign('sha256', Buffer.from(text, 'utf8'), { key: this.priv, dsaEncoding: 'der' }).toString('base64'); }
}

const QR = Array.from({ length: 21 }, (_, y) => Array.from({ length: 21 }, (_, x) => ((x * y) % 3 ? '1' : '0')).join(''));

function baseState () {
  return {
    keys: { GOOGLE_OAUTH_CLIENT_ID: { set: true, last4: '.com' }, GOOGLE_OAUTH_CLIENT_SECRET: { set: true, last4: 'XyZ1' },
      SERPAPI_KEY: { set: false, last4: null }, ELEVENLABS_API_KEY: { set: true, last4: 'el12' }, ANTHROPIC_API_KEY: { set: false, last4: null },
      WHATSAPP_DECRYPTION_KEY: { set: false, last4: null } },
    catalog: [{ key: 'SERPAPI_KEY', label: 'SerpApi key', description: 'SerpApi', pattern: '', hint: '' },
      { key: 'GOOGLE_OAUTH_CLIENT_ID', label: 'Google OAuth client ID', description: 'Google', pattern: '^.+$', hint: 'ends with .apps.googleusercontent.com' },
      { key: 'WHATSAPP_DECRYPTION_KEY', label: 'WhatsApp backup key', description: 'The 64 digits', pattern: '', hint: '' },
      { key: 'ANTHROPIC_API_KEY', label: 'Anthropic API key', description: 'The assistant', pattern: '', hint: '', required: true }],
    modules: ['suslik', 'gmail', 'calendar', 'tailnet'],
    busy: null, switched: {}, logins: {},
    google: { accounts: [{ label: 'home', email: 'ann@gmail.com' }] },
    whatsapp: { email: '', signedIn: false }, telegram: { signedIn: false, user: '' },
    bot: { token: false, owner: false, username: '' }, tailnet: { state: 'NeedsLogin' },
  };
}

/** The connector's HTTP side, answering like scripts/connector.py. */
function fakeConnector (st = baseState()) {
  const calls = [];
  const json = (status, body) => new Response(JSON.stringify(body), { status, headers: { 'content-type': 'application/json' } });
  const applies = new Map();
  const fetchImpl = async (url, opts = {}) => {
    const p = new URL(url).pathname;
    const body = opts.body ? JSON.parse(opts.body) : undefined;
    calls.push({ method: opts.method, path: p, body });
    if (opts.headers?.authorization !== `Bearer ${TOKEN}`) return json(401, { error: 'unauthorized', code: 'unauthorized' });
    if (p === '/v1/state') return json(200, st);
    if (p === '/v1/keys' && opts.method === 'PUT') {
      applies.set(body.id, { state: 'applied', keys: Object.keys(body.changes), at: 9, message: 'Saved; restarted openclaw-gateway' });
      return json(200, { ok: true, message: 'Saved.', apply: { state: 'applying', keys: Object.keys(body.changes), at: 8, message: 'Saved; the services restart' } });
    }
    const k = p.match(/^\/v1\/keys\/([a-f0-9]+)$/);
    if (k) return applies.has(k[1]) ? json(200, applies.get(k[1])) : json(404, { error: 'no such change', code: 'not_found' });
    if (p === '/v1/google/client') {
      if (body.clientSecret !== 'GOCSPX-right') return json(400, { error: 'Not saved: this secret is not the client\'s secret.', code: 'bad_value' });
      return json(200, { ok: true, message: 'Google knows this client; saved.', apply: { state: 'applying', keys: ['GOOGLE_OAUTH_CLIENT_ID', 'GOOGLE_OAUTH_CLIENT_SECRET'], at: 8, message: '' } });
    }
    if (p === '/v1/google/redirects' || p === '/v1/google/check') return json(200, st.google);
    if (p === '/v1/logins/google/input' && body.state === 'used-state-used-state') return json(409, { error: 'old', code: 'wrong_state' });
    const mod = p.match(/^\/v1\/modules\/(\w+)$/);
    if (mod) return json(200, { started: true });
    const l = p.match(/^\/v1\/logins\/(\w+)(\/input)?$/);
    if (l) {
      if (opts.method === 'GET') return st.logins[l[1]] ? json(200, st.logins[l[1]]) : json(404, { error: 'no sign-in ran', code: 'no_login' });
      if (l[1] === 'bot' && body.token !== BOT) return json(400, { error: 'A bot token looks like 123456789:AAE…', code: 'bad_request' });
      if (l[1] === 'whatsapp' && !l[2]) return json(400, { error: 'Add your backup\'s 64-character key first', code: 'needs_keys', needs: ['WHATSAPP_DECRYPTION_KEY'], secret: 'x' });
      return json(200, st.logins[l[1]] || { id: l[1], state: 'starting', message: 'Starting…', at: 5 });
    }
    const more = p.match(/^\/v1\/more\/([a-z-]+)$/);
    if (more) {
      const c = st.more?.connectors?.find((x) => x.id === more[1]);
      if (!c) return json(404, { error: 'No such connector', code: 'unknown' });
      if (opts.method === 'POST' && body.values.token === 'xoxp-bad') return json(422, { error: 'Slack did not take the token: invalid_auth', code: 'refused' });
      return json(200, { ...c, state: opts.method === 'POST' ? 'connected' : 'off', password: 'leak', link: { title: 'x', url: 'http://plain.example' } });
    }
    if (p === '/v1/custom' && opts.method === 'POST') {
      if (!String(body.url).startsWith('https://')) return json(400, { error: 'The address starts with https://', code: 'bad_value' });
      return json(200, { id: 'linear', name: body.name, url: body.url, host: 'mcp.example.com', header: body.header, value: body.value,
        state: 'connected', detail: 'Connected: 3 tools', tools: 3, at: Math.floor(Date.now() / 1000) });
    }
    if (/^\/v1\/custom\/[a-z-]+$/.test(p) && opts.method === 'DELETE') return json(200, { ok: true });
    if (p === '/v1/whatsapp/phones' && opts.method === 'POST') {
      if (body.number === '15550100100') return json(404, { error: 'That phone is not one of your WhatsApp numbers', code: 'no_phone' });
      return json(200, { phones: (st.whatsapp.phones || []).map((x) => (x.number === body.number ? { ...x, business: body.business ?? x.business } : x)) });
    }
    if (p === '/v1/liveness') return st.liveness ? json(200, st.liveness) : json(404, { error: 'not found', code: 'not_found' });
    const rs = p.match(/^\/v1\/connectors\/([a-z-]+)\/restart$/);
    if (rs && opts.method === 'POST') return rs[1] === 'demo' ? json(200, { ok: true, restarted: ['demo-mcp'] }) : json(404, { error: 'Nothing of that name runs on this server', code: 'unknown' });
    return json(404, { error: 'not found', code: 'not_found' });
  };
  return { fetchImpl, calls, st };
}

async function setup ({ url = 'http://suslik-connect:8001', st, callback = '' } = {}) {
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), 'suslik-connect-'));
  const tokenFile = path.join(dir, 'connect.token');
  fs.writeFileSync(tokenFile, TOKEN + '\n');
  const fake = fakeConnector(st);
  const client = new ConnectClient({ url, tokenFile, fetchImpl: fake.fetchImpl });
  const notes = [];
  const logs = [];
  const notify = async (userId, body) => { notes.push(body); };
  const connect = new Connect({ client, notify, log: (l) => logs.push(l), callback });
  const config = loadConfig({ SUSLIK_PACE_MS: '0', SUSLIK_SECRET_KEY: crypto.randomBytes(32).toString('hex') });
  const db = openDb(':memory:');
  const store = new Store(db);
  const auth = new Auth({ db, config });
  auth.setPassword('owner password 123');
  auth.setTotpSecret(SECRET);
  const panel = new LocalPanel({ client, auth, dataDir: dir, log: (l) => logs.push(l), callback });
  const secrets = new Secrets({ panel, waitMs: 50, pollMs: 5, sleep: async () => {}, notify, log: (l) => logs.push(l),
    forget: () => 'remove its device key in Settings → Secrets' });
  const bridge = new Bridge({ store, oc: new FakeOpenClaw(), config });
  const app = buildServer({ config, auth, bridge, store, secrets, connect, requestLog: (line) => logs.push(line) });
  const login = async (payload) => {
    const r = await app.inject({ method: 'POST', url: '/api/v1/auth/login', payload });
    assert.equal(r.statusCode, 200, r.body);
    const token = r.json().token;
    return { authorization: `Bearer ${token}`, deviceId: auth.authenticate(token).id };
  };
  // the sign-in spends this step's code (a step that turns meanwhile is still within the drift allowed); the device
  // set-up below uses the next step's code, which stays newer than the one spent
  const owner = await login({ password: 'owner password 123', totp: totpAt(SECRET, step()), deviceName: 'Pixel 9' });
  const t = auth.createTestUser('tester');
  const tester = await login({ username: 'tester', password: t.password, totp: totpAt(base32Decode(t.totpSecret), step()), deviceName: 'X' });
  const call = (method, u, payload, who = owner) => app.inject({ method, url: u, headers: { authorization: who.authorization }, ...(payload !== undefined ? { payload } : {}) });
  return { app, owner, tester, fake, notes, logs, call, dir, auth };
}

test('only the owner reaches connections; off without a connector', async () => {
  const { app, call, tester } = await setup();
  assert.equal((await app.inject({ url: '/api/v1/connect' })).statusCode, 401);
  const r = await call('GET', '/api/v1/connect', undefined, tester);
  assert.equal(r.statusCode, 403);
  assert.equal(r.json().code, 'owner_only');
  assert.equal((await call('POST', '/api/v1/connect/telegram/login', {}, tester)).statusCode, 403);
  const off = await setup({ url: '' });
  const o = await off.call('GET', '/api/v1/connect');
  assert.equal(o.statusCode, 501);
  assert.equal(o.json().code, 'not_enabled');
  assert.equal((await off.call('GET', '/api/v1/secrets')).json().code, 'not_enabled', 'no panel and no connector: no secrets either');
});

test('the six connections, in order, with their states and what they still need', async () => {
  const st = baseState();
  st.busy = { id: 'meetings', on: true, at: 3, message: 'Switching meeting notes on…' };
  st.logins.telegram = { id: 'telegram', state: 'failed', message: 'Telegram did not sign in; start again', at: 4 };
  const { call } = await setup({ st });
  const r = await call('GET', '/api/v1/connect');
  assert.equal(r.statusCode, 200);
  assert.equal(r.headers['cache-control'], 'private, no-cache', 'the overview is a cached read (conditional.js)');
  assert.match(r.headers.etag, /^W\//);
  const v = r.json();
  assert.deepEqual(v.connections.map((c) => c.id), CONNECTIONS);
  assert.deepEqual(v.connections.map((c) => c.title), ['Gmail and Calendar', 'WhatsApp', 'Telegram account', 'Telegram bot', 'Meeting notes', 'Tailscale']);
  const by = Object.fromEntries(v.connections.map((c) => [c.id, c]));
  assert.equal(by.google.state, 'connected');
  assert.equal(by.google.detail, 'Connected: ann@gmail.com');
  assert.deepEqual(by.google.accounts, [{ label: 'home', email: 'ann@gmail.com' }]);
  assert.deepEqual(by.google.module, { name: 'gmail', on: true });
  assert.equal(by.whatsapp.state, 'needs_keys');
  assert.deepEqual(by.whatsapp.needs, ['WHATSAPP_DECRYPTION_KEY']);
  assert.deepEqual(by.whatsapp.needsKeys, [{ key: 'WHATSAPP_DECRYPTION_KEY', label: 'WhatsApp backup key' }]);
  assert.equal(by.telegram.state, 'failed');
  assert.equal(by.telegram.detail, 'Telegram did not sign in; start again');
  assert.equal(by.bot.state, 'off');
  assert.equal(by.bot.kind, 'token');
  assert.equal(by.meetings.state, 'switching');
  assert.deepEqual(v.busy, { id: 'meetings', message: 'Switching meeting notes on…', at: 3 });
  assert.equal(by.tailnet.state, 'ready');
  assert.equal(by.tailnet.kind, 'toggle');
  assert.ok(!r.body.includes('last4'), 'no key detail in Connections');
});

test('connections() covers every state', () => {
  const st = baseState();
  st.keys.ANTHROPIC_API_KEY = { set: true };
  st.modules = ['suslik', 'meetings', 'telegram'];
  st.telegram = { signedIn: true, user: '@ann' };
  st.bot = { token: true, owner: true, username: 'ann_bot' };
  st.switched.tailnet = { ok: false, message: 'Its services did not start; it was switched back off', at: 7 };
  const by = Object.fromEntries(connections(st).map((c) => [c.id, c]));
  assert.equal(by.google.state, 'off', 'accounts but Gmail off');
  assert.equal(by.meetings.state, 'connected');
  assert.equal(by.telegram.detail, 'Connected: @ann');
  assert.equal(by.bot.detail, 'Connected: @ann_bot');
  assert.equal(by.tailnet.state, 'failed');
  assert.match(by.tailnet.detail, /switched back off/);
  st.keys.GOOGLE_OAUTH_CLIENT_SECRET = { set: false };
  assert.equal(connections(st)[0].state, 'needs_keys');
});

test('a connection this server cannot switch on is not offered, and its switch is refused with the reason', async () => {
  const why = "Meeting notes can't be switched on from the app on this server: it has no image for one of its services, and the app can't build one";
  const st = baseState();
  st.unavailable = { meetings: why, nope: 'not a connection', tailnet: 7 };
  assert.deepEqual(connections(st).map((c) => c.id), ['google', 'whatsapp', 'telegram', 'bot', 'tailnet']);
  assert.deepEqual(connections({ ...st, modules: [...st.modules, 'meetings'] }).map((c) => c.id), CONNECTIONS, 'on: it stays, to be switched off');
  assert.ok(connections({ ...st, busy: { id: 'meetings', on: false, at: 3 } }).some((c) => c.id === 'meetings'), 'switching: it stays');
  for (const older of [undefined, null, [], 'meetings']) {
    assert.deepEqual(connections({ ...st, unavailable: older }).map((c) => c.id), CONNECTIONS, `an older connector: ${older}`);
  }

  const { call, fake } = await setup({ st });
  const list = (await call('GET', '/api/v1/connect')).json().connections;
  assert.ok(!list.some((c) => c.id === 'meetings'));
  const r = await call('PUT', '/api/v1/connect/meetings/module', { on: true });
  assert.equal(r.statusCode, 409);
  assert.deepEqual([r.json().code, r.json().error], ['unavailable', why]);
  assert.ok(!fake.calls.some((c) => c.method === 'PUT'), 'nothing reached the connector');
  assert.equal((await call('PUT', '/api/v1/connect/meetings/module', { on: false })).statusCode, 200, 'off is never refused');
});

test('a switch refuses missing keys, takes only true or false, and goes to the connector', async () => {
  const { call, fake } = await setup();
  let r = await call('PUT', '/api/v1/connect/meetings/module', { on: true });
  assert.equal(r.statusCode, 400);
  assert.equal(r.json().code, 'needs_keys');
  assert.deepEqual(r.json().needs, ['ANTHROPIC_API_KEY']);
  assert.equal((await call('PUT', '/api/v1/connect/tailnet/module', { on: 'yes' })).json().code, 'bad_request');
  assert.equal((await call('PUT', '/api/v1/connect/bot/module', { on: true })).json().code, 'unknown');
  assert.equal((await call('PUT', '/api/v1/connect/nope/module', { on: true })).statusCode, 404);
  r = await call('PUT', '/api/v1/connect/tailnet/module', { on: false });
  assert.equal(r.statusCode, 200, r.body);
  assert.equal(r.json().id, 'tailnet');
  assert.deepEqual(fake.calls.find((c) => c.method === 'PUT').body, { on: false });
});

test('sign-ins carry only their own fields, and answers only documented ones', async () => {
  const st = baseState();
  st.logins.telegram = { id: 'telegram', state: 'qr', qr: { size: 21, rows: QR }, expires: 99, message: 'scan', at: 5, link: 'tg://login?token=EXAMPLE0000_-x' };
  st.logins.tailnet = { id: 'tailnet', state: 'open_url', url: 'http://login.example/a/1', message: '', at: 5 };
  const { call, fake, logs } = await setup({ st });
  let r = await call('GET', '/api/v1/connect/telegram/login');
  assert.deepEqual(r.json(), { id: 'telegram', state: 'qr', message: 'scan', at: 5, qr: { size: 21, rows: QR }, expires: 99, link: 'tg://login?token=EXAMPLE0000_-x' });
  assert.equal(r.headers['cache-control'], 'no-store', 'a sign-in carries its token: never kept');
  assert.equal(r.headers.etag, undefined);
  r = await call('GET', '/api/v1/connect/tailnet/login');
  assert.equal(r.json().url, undefined, 'never an http address');
  r = await call('GET', '/api/v1/connect/whatsapp/login');
  assert.equal(r.statusCode, 404);
  assert.equal(r.json().code, 'no_login');
  r = await call('POST', '/api/v1/connect/bot/login', { token: BOT, extra: 'x' });
  assert.equal(r.statusCode, 200, r.body);
  assert.deepEqual(fake.calls.at(-1).body, { token: BOT });
  r = await call('POST', '/api/v1/connect/bot/login', { token: 'nope' });
  assert.equal(r.statusCode, 400);
  assert.match(r.json().error, /bot token/);
  r = await call('POST', '/api/v1/connect/whatsapp/login', { email: 'ann@example.com', numbers: '15550100199' });
  assert.deepEqual(r.json(), { error: "Add your backup's 64-character key first", code: 'needs_keys', needs: ['WHATSAPP_DECRYPTION_KEY'] });
  r = await call('POST', '/api/v1/connect/google/login', { label: 'home', redirectUri: 7 });
  assert.equal(r.statusCode, 400);
  assert.equal((await call('POST', '/api/v1/connect/meetings/login', {})).statusCode, 404);
  assert.equal((await call('POST', '/api/v1/connect/telegram/code', { code: '12345' })).statusCode, 404, 'no login code is ever taken');
  r = await call('POST', '/api/v1/connect/telegram/password', { password: 'hunter2' });
  assert.equal(r.statusCode, 200);
  assert.deepEqual(fake.calls.at(-1), { method: 'POST', path: '/v1/logins/telegram/input', body: { password: 'hunter2' } });
  assert.equal((await call('POST', '/api/v1/connect/google/code', { state: 's' })).json().code, 'bad_request');
  r = await call('POST', '/api/v1/connect/whatsapp/token', { token: 'oauth2_4/0Abc' });
  assert.deepEqual(fake.calls.at(-1).body, { token: 'oauth2_4/0Abc' });
  assert.equal((await call('DELETE', '/api/v1/connect/telegram/login')).statusCode, 200);
  assert.ok(!logs.join('\n').includes(BOT) && !logs.join('\n').includes('hunter2') && !logs.join('\n').includes('oauth2_4'), 'no value in any log');
});

test('a finished sign-in is told to the owner once', async () => {
  const st = baseState();
  st.logins.bot = { id: 'bot', state: 'done', message: 'Connected: @ann_bot', at: Math.floor(Date.now() / 1000) };
  const { call, notes } = await setup({ st });
  await call('GET', '/api/v1/connect/bot/login');
  await call('GET', '/api/v1/connect');
  assert.equal(notes.length, 1);
  assert.equal(notes[0].title, 'Telegram bot connected');
  assert.equal(notes[0].kind, 'security');
  assert.ok(!JSON.stringify(notes).includes(BOT));
});

test('an unreachable connector is a 503 the apps retry', async () => {
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), 'suslik-connect-'));
  const client = new ConnectClient({ url: 'http://x:1', tokenFile: path.join(dir, 'none'), fetchImpl: async () => { throw new Error('ECONNREFUSED'); } });
  await assert.rejects(client.call('GET', '/v1/state'), (e) => e.status === 503 && e.code === 'connector_unreachable');
  const refused = new ConnectClient({ url: 'http://x:1', tokenFile: path.join(dir, 'none'), fetchImpl: async () => new Response('{}', { status: 401 }) });
  await assert.rejects(refused.call('GET', '/v1/state'), (e) => e.status === 503);
});

// -- Settings → Secrets without the web panel ---------------------------------------------------------------------

function changeFor (owner, key, op, args, { ts = Date.now() } = {}) {
  const id = crypto.randomBytes(10).toString('hex');
  const payload = JSON.stringify({ id, op, args, ts, nonce: crypto.randomBytes(16).toString('base64url'), device: owner.deviceId });
  return { id, body: { payload, key: key.pub, sig: key.sign(payload) } };
}

test('secrets on a set-up server: keys only, a device set up with the owner code once, keys go to the connector', async () => {
  const { call, owner, fake, notes, logs, dir } = await setup();
  let r = await call('GET', '/api/v1/secrets');
  assert.equal(r.statusCode, 200, r.body);
  const v = r.json();
  assert.deepEqual(v.only, ['keys']);
  assert.equal(v.panelUrl, null);
  assert.deepEqual(v.secrets.filter((s) => s.required).map((s) => s.key), ['ANTHROPIC_API_KEY'], 'required as the connector computes it');
  assert.deepEqual(v.secrets.map((s) => [s.key, s.label, s.set]).slice(0, 2), [['SERPAPI_KEY', 'SerpApi key', false], ['GOOGLE_OAUTH_CLIENT_ID', 'Google OAuth client ID', true]]);
  assert.equal(v.secrets[1].format.hint, 'ends with .apps.googleusercontent.com');
  assert.equal(v.google.connectUrl, null);
  assert.deepEqual((await call('GET', '/api/v1/secrets/payments')).json().published, false);
  assert.deepEqual((await call('GET', '/api/v1/secrets/selfadmin')).json(), { published: false });

  const key = new DeviceKey();
  // a key change before the device is set up
  r = await call('POST', '/api/v1/secrets/changes', changeFor(owner, key, 'secret.set', { key: 'SERPAPI_KEY', value: VALUE }).body);
  assert.equal(r.json().code, 'device_not_enrolled');
  // a wrong code, then the right one, then the same code again
  r = await call('POST', '/api/v1/secrets/changes', changeFor(owner, key, 'device.enroll', { name: 'Pixel 9', code: '000000' }).body);
  assert.equal(r.json().ok, false);
  assert.match(r.json().message, /not the one your authenticator shows/);
  const good = totpAt(SECRET, step() + 1);
  r = await call('POST', '/api/v1/secrets/changes', changeFor(owner, key, 'device.enroll', { name: 'Pixel 9', code: good }).body);
  assert.equal(r.json().ok, true, r.body);
  const key2 = new DeviceKey();
  r = await call('POST', '/api/v1/secrets/changes', changeFor(owner, key2, 'device.enroll', { name: 'Again', code: good }).body);
  assert.equal(r.json().ok, false, 'a code is good once');
  const devices = (await call('GET', '/api/v1/secrets')).json().devices;
  assert.deepEqual(devices.map((d) => [d.id, d.name]), [[keyId(key.pub), 'Pixel 9']]);
  assert.equal(fs.statSync(path.join(dir, 'connect-devices.json')).mode & 0o777, 0o600);

  // a signed key change goes to the connector with the value; the answer, the logs and the inbox never have it
  const c = changeFor(owner, key, 'secret.set', { key: 'SERPAPI_KEY', value: VALUE });
  r = await call('POST', '/api/v1/secrets/changes', c.body);
  assert.equal(r.statusCode, 200, r.body);
  assert.equal(r.json().ok, true);
  assert.deepEqual(fake.calls.find((x) => x.path === '/v1/keys').body, { id: c.id, changes: { SERPAPI_KEY: VALUE }, by: 'app:Pixel 9' });
  r = await call('GET', `/api/v1/secrets/changes/${c.id}`);
  assert.equal(r.json().apply.state, 'applied');
  assert.deepEqual(r.json().apply.keys, ['SERPAPI_KEY']);
  assert.ok(!r.body.includes(VALUE));
  assert.equal((await call('GET', '/api/v1/secrets')).json().secrets[0].changed.by, 'app:Pixel 9');
  assert.ok(!logs.join('\n').includes(VALUE) && !JSON.stringify(notes).includes(VALUE));
  const tripwire = notes.find((n) => n.title === '🔐 SERPAPI_KEY was set');
  assert.ok(tripwire && tripwire.body.includes('Settings → Secrets') && !tripwire.body.includes('scripts/'), 'no shell command in the tripwire');
  // what the web panel alone can do is refused in words
  r = await call('POST', '/api/v1/secrets/changes', changeFor(owner, key, 'pay.on', {}).body);
  assert.equal(r.json().ok, false);
  assert.match(r.json().message, /need the web panel/);
});

test('a further WhatsApp phone\'s own key: listed as the connector sends it, set from the app under its own name', async () => {
  const st = baseState();
  const name = 'WHATSAPP_DECRYPTION_KEY_15550100143';
  st.keys[name] = { set: false, last4: null };
  st.catalog.splice(3, 0, { key: name, label: 'WhatsApp backup key (+0143)', description: 'The 64 digits', pattern: '^ *(?:[0-9] *){64}$', hint: '64 digits', required: true });
  const { call, owner, fake } = await setup({ st });
  const v = (await call('GET', '/api/v1/secrets')).json();
  const s = v.secrets.find((x) => x.key === name);
  assert.deepEqual([s.label, s.set, s.required, s.format], ['WhatsApp backup key (+0143)', false, true, { hint: '64 digits', pattern: '^ *(?:[0-9] *){64}$' }]);
  const key = new DeviceKey();
  let r = await call('POST', '/api/v1/secrets/changes', changeFor(owner, key, 'device.enroll', { name: 'Pixel 9', code: totpAt(SECRET, step() + 1) }).body);
  assert.equal(r.json().ok, true, r.body);
  const digits = '7'.repeat(64);
  const c = changeFor(owner, key, 'secret.set', { key: name, value: digits });
  r = await call('POST', '/api/v1/secrets/changes', c.body);
  assert.equal(r.json().ok, true, r.body);
  assert.deepEqual(fake.calls.find((x) => x.path === '/v1/keys').body.changes, { [name]: digits });
});

test('nothing the apps show in Connections names a variable (UPPER_SNAKE): only the key fields carry them', () => {
  const UPPER_SNAKE = /\b[A-Z][A-Z0-9]*_[A-Z0-9_]+\b/;
  const KEY_FIELDS = new Set(['key', 'needs', 'id', 'kind', 'state', 'name']);
  const shown = (v, out = []) => {
    if (typeof v === 'string') out.push(v);
    else if (Array.isArray(v)) v.forEach((x) => shown(x, out));
    else if (v && typeof v === 'object') for (const [k, x] of Object.entries(v)) if (!KEY_FIELDS.has(k)) shown(x, out);
    return out;
  };
  const states = [baseState()];
  const off = baseState();
  for (const k of Object.keys(off.keys)) off.keys[k] = { set: false };
  off.modules = ['suslik'];
  states.push(off);
  const failed = baseState();
  failed.switched.tailnet = { ok: false, message: 'Its services did not start; it was switched back off', at: 9 };
  failed.busy = { id: 'meetings', message: 'Switching meeting notes on…', at: 3 };
  states.push(failed);
  for (const st of states) {
    const texts = shown(connections(st));
    assert.ok(texts.length > 20);
    assert.deepEqual(texts.filter((t) => UPPER_SNAKE.test(t)), []);
  }
});

test('the history imports are off until he opts in, then connecting, importing and done, told once', async () => {
  const st = baseState();
  let by = Object.fromEntries(connections(st).map((c) => [c.id, c]));
  assert.equal(by.telegram.history.state, 'off');
  assert.equal(by.whatsapp.history.state, 'off');
  assert.equal(by.google.history, null, 'mail is not a history import');
  assert.match(by.telegram.blurb, /one more device on your account; you can remove it anytime in Telegram ▸ Settings ▸ Devices/);
  assert.match(by.whatsapp.blurb, /nothing is sent to WhatsApp/);
  st.logins.telegram = { id: 'telegram', state: 'qr', message: '', at: 5, link: 'javascript:alert(1)' };
  by = Object.fromEntries(connections(st).map((c) => [c.id, c]));
  assert.equal(by.telegram.history.state, 'connecting');
  assert.equal(by.telegram.login.link, undefined, 'only a tg://login link');
  const now = Math.floor(Date.now() / 1000);
  st.modules.push('telegram');
  st.telegram = { signedIn: true, user: '@ann' };
  st.logins.telegram = { id: 'telegram', state: 'done', message: 'Connected', at: now };
  st.imports = { telegram: { state: 'importing', message: 'Importing your history', at: now } };
  assert.equal(connections(st).find((c) => c.id === 'telegram').history.state, 'importing');
  st.imports.telegram = { state: 'done', message: 'Your history is imported', at: now + 1 };
  const { call, notes } = await setup({ st });
  await call('GET', '/api/v1/connect');
  await call('GET', '/api/v1/connect');
  const told = notes.filter((n) => n.title === 'Your Telegram history is backed up');
  assert.equal(told.length, 1);
  assert.equal(told[0].kind, 'setup');
});

test('more connectors: the catalog passes with documented fields only, connects and disconnects, owner only', async () => {
  const st = baseState();
  st.more = {
    connectors: [
      { id: 'slack', title: 'Slack', blurb: 'Search and read your Slack', reads: 'Reads channels', kind: 'form', state: 'off', detail: '',
        accounts: [], multiple: true, steps: ['Open the link'], link: { title: 'Create the Slack app', url: 'https://api.slack.com/apps?new_app=1' },
        fields: [{ name: 'label', label: 'Workspace nickname', secret: false, placeholder: 'work', pattern: '^[a-z]+$', hint: 'a-z', value: 'x' },
          { name: 'token', label: 'User OAuth Token', secret: true, placeholder: 'xoxp-…', pattern: '', hint: '' }],
        needsKeys: [], token: 'xoxp-SHOULD-NOT-PASS' },
      { id: 'fireflies', title: 'Fireflies', blurb: 'Meetings become notes', reads: 'Reads transcripts', kind: 'keys', state: 'off',
        detail: '', accounts: [], multiple: false, steps: [], link: null, fields: [], needsKeys: [{ key: 'FIREFLIES_API_KEY', label: 'Fireflies API key' }] },
      { id: 'BAD ID', kind: 'form' }, { id: 'odd', kind: 'teleport' }],
    custom: [{ id: 'linear', name: 'Linear', url: 'https://mcp.example.com/mcp', host: 'mcp.example.com', header: 'Authorization',
      value: 'Bearer LEAKED', state: 'connected', detail: 'Connected: 3 tools', tools: 3, at: 7 }],
    customAvailable: true, customWhy: '',
  };
  const { call, tester, fake, logs, notes } = await setup({ st });
  const r = await call('GET', '/api/v1/connect');
  assert.equal(r.statusCode, 200);
  const more = r.json().more;
  assert.deepEqual(more.connectors.map((c) => c.id), ['slack', 'fireflies']);
  assert.deepEqual(Object.keys(more.connectors[0]).sort(), ['accounts', 'blurb', 'detail', 'fields', 'id', 'kind', 'link', 'multiple',
    'needsKeys', 'reads', 'state', 'steps', 'title']);
  assert.deepEqual(Object.keys(more.connectors[0].fields[0]).sort(), ['hint', 'label', 'name', 'pattern', 'placeholder', 'secret']);
  assert.ok(!JSON.stringify(r.json()).includes('LEAKED') && !JSON.stringify(r.json()).includes('SHOULD-NOT-PASS'));
  assert.deepEqual(more.custom[0], { id: 'linear', name: 'Linear', url: 'https://mcp.example.com/mcp', host: 'mcp.example.com',
    header: 'Authorization', state: 'connected', detail: 'Connected: 3 tools', tools: 3, at: 7 });
  // an older connector without `more`: none in the answer
  delete st.more;
  assert.equal((await call('GET', '/api/v1/connect')).json().more, undefined);
  st.more = more;

  assert.equal((await call('POST', '/api/v1/connect/more/slack', { values: { label: 'work', token: 'xoxp-1' } }, tester)).statusCode, 403);
  const c = await call('POST', '/api/v1/connect/more/slack', { values: { label: 'work', token: 'xoxp-GOODTOKEN-1' } });
  assert.equal(c.statusCode, 200, c.body);
  assert.equal(c.json().state, 'connected');
  assert.equal(c.json().link, null, 'an http link never reaches the apps');
  assert.equal(c.json().password, undefined);
  assert.deepEqual(fake.calls.at(-1), { method: 'POST', path: '/v1/more/slack', body: { values: { label: 'work', token: 'xoxp-GOODTOKEN-1' } } });
  assert.equal(notes.at(-1).title, 'Slack connected');
  const bad = await call('POST', '/api/v1/connect/more/slack', { values: { label: 'work', token: 'xoxp-bad' } });
  assert.equal(bad.statusCode, 422);
  assert.equal(bad.json().code, 'refused');
  for (const body of [{}, { values: [] }, { values: { 'Bad-Name': 'x' } }, { values: { token: 5 } }]) {
    assert.equal((await call('POST', '/api/v1/connect/more/slack', body)).statusCode, 400, JSON.stringify(body));
  }
  const d = await call('DELETE', '/api/v1/connect/more/slack?account=work');
  assert.equal(d.statusCode, 200);
  assert.equal(fake.calls.at(-1).method, 'DELETE');

  const add = await call('POST', '/api/v1/connect/custom', { name: 'Linear', url: 'https://mcp.example.com/mcp', header: 'Authorization', value: 'Bearer VALUE-9z9z' });
  assert.equal(add.statusCode, 200, add.body);
  assert.equal(add.json().value, undefined, 'the value never comes back');
  assert.equal(add.json().tools, 3);
  assert.equal(notes.at(-1).title, 'Linear added as a connector');
  const refused = await call('POST', '/api/v1/connect/custom', { name: 'X', url: 'http://x.example' });
  assert.equal(refused.statusCode, 400);
  assert.equal(refused.json().code, 'bad_value');
  assert.equal((await call('POST', '/api/v1/connect/custom', { name: 'X', url: 5 })).statusCode, 400);
  assert.equal((await call('DELETE', '/api/v1/connect/custom/linear')).json().ok, true);
  assert.equal((await call('DELETE', '/api/v1/connect/custom/..%2Fx')).statusCode, 404);
  assert.ok(!logs.join('\n').includes('VALUE-9z9z') && !logs.join('\n').includes('GOODTOKEN'), 'values are never logged');
});

// -- the guided Google setup (Settings ▸ Connections ▸ Google) -----------------------------------------------------

const CALLBACK = 'https://203-0-113-7.sslip.io/api/v1/connect/google/callback';

test('Google is sent to this server only when it has a public https name Google takes', () => {
  assert.equal(googleCallback('https://203-0-113-7.sslip.io', ''), CALLBACK);
  assert.equal(googleCallback('https://suslik.example.net', '/secure/suslik-app'), 'https://suslik.example.net/secure/suslik-app/api/v1/connect/google/callback');
  assert.equal(googleCallback('https://Box.Example.org:8443/', ''), 'https://box.example.org:8443/api/v1/connect/google/callback');
  for (const bad of ['http://box.example.org', 'https://localhost', 'https://203.0.113.7', 'https://[::1]', 'https://suslik.example.com', 'https://box', 'not a url', '']) {
    assert.equal(googleCallback(bad, ''), '', bad);
  }
  assert.equal(googleCallback('https://box.example.org', '/a b'), '', 'a base path that is not a path');
});

test('the setup state: both ways through, what is done, the next step, the pages to open', () => {
  const fresh = baseState();
  fresh.keys.GOOGLE_OAUTH_CLIENT_ID = { set: false };
  fresh.keys.GOOGLE_OAUTH_CLIENT_SECRET = { set: false };
  fresh.google = { accounts: [], client: { set: false, project: '', type: '', path: '', redirects: {}, checkedAt: 0 }, check: null };
  let v = googleSetup(fresh, CALLBACK);
  assert.deepEqual(v.paths, GOOGLE_PATHS);
  assert.deepEqual(v.next, { personal: 'personal', external: 'project' });
  assert.deepEqual(GOOGLE_PATHS.personal, ['personal', 'apis', 'link', 'check']);
  assert.equal(v.finished, false);
  assert.equal(v.via, 'server');
  assert.equal(v.clientType, 'web');
  assert.deepEqual(v.redirectUris.map((r) => [r.uri, r.required, r.state]), [[CALLBACK, true, 'unknown'], ['http://localhost:8765/', false, 'unknown']]);
  assert.equal(v.links.apis, 'https://console.cloud.google.com/flows/enableapi?apiid=gmail.googleapis.com,calendar-json.googleapis.com,people.googleapis.com,drive.googleapis.com,sheets.googleapis.com');
  assert.equal(v.links.personal, 'https://console.cloud.google.com/auth/overview/personal?clientType=web');
  assert.equal(v.links.publish, 'https://console.cloud.google.com/auth/audience');
  assert.equal(v.links.client, 'https://console.cloud.google.com/auth/clients/create');
  // no public name: the device gets the answer, so a Desktop client with no address to add
  v = googleSetup(fresh, '');
  assert.equal(v.via, 'app');
  assert.equal(v.clientType, 'desktop');
  assert.deepEqual(v.redirectUris, []);
  assert.equal(v.links.personal, 'https://console.cloud.google.com/auth/overview/personal?clientType=desktop');

  // a client whose redirect address is missing: the client step is not done, and the pages open its project
  const st = baseState();
  st.google = { accounts: [], client: { set: true, project: '123456789012', type: 'web', path: 'external', redirects: { [CALLBACK]: 'missing' }, checkedAt: 7 }, check: null };
  v = googleSetup(st, CALLBACK);
  assert.equal(v.path, 'external');
  assert.equal(v.done.client, false);
  assert.equal(v.next.external, 'client');
  assert.equal(v.redirectUris[0].state, 'missing');
  assert.equal(v.links.clients, 'https://console.cloud.google.com/auth/clients?project=123456789012');
  assert.equal(v.links.apis, `https://console.cloud.google.com/flows/enableapi?apiid=${'gmail.googleapis.com,calendar-json.googleapis.com,people.googleapis.com,drive.googleapis.com,sheets.googleapis.com'}&project=123456789012`);
  // added: linking is next; an account in Testing leaves "publish" undone; a disabled API leaves "apis" undone
  st.google.client.redirects[CALLBACK] = 'ok';
  assert.equal(googleSetup(st, CALLBACK).next.external, 'apis');
  assert.equal(googleSetup(st, CALLBACK).next.personal, 'apis');
  st.google.accounts = [{ label: 'home', email: 'ann@gmail.com', parts: ['gmail', 'calendar'], actions: false, triage: false, linkedAt: 100, expiresAt: 700 }];
  v = googleSetup(st, CALLBACK);
  assert.equal(v.testing, true);
  assert.equal(v.next.external, 'publish');
  assert.equal(v.next.personal, 'check');
  st.google.accounts[0].expiresAt = 0;
  st.google.check = { at: 120, ok: false, accounts: [{ label: 'home', email: 'ann@gmail.com', token: { ok: true, message: '' },
    apis: { gmail: { state: 'ok', count: 1234 }, calendar: { state: 'disabled', count: 0, message: 'off', fixUrl: 'https://console.cloud.google.com/flows/enableapi?apiid=calendar-json.googleapis.com&project=123456789012' }, contacts: { state: 'skipped', count: 0 } } }] };
  v = googleSetup(st, CALLBACK);
  assert.equal(v.next.external, 'apis');
  assert.equal(v.check.accounts[0].apis.calendar.fixUrl.startsWith('https://console.cloud.google.com/'), true);
  st.google.check.accounts[0].apis.calendar = { state: 'ok', count: 3, fixUrl: 'https://evil.example/' };
  st.google.check.ok = true;
  v = googleSetup(st, CALLBACK);
  assert.equal(v.finished, true);
  assert.equal(v.check.accounts[0].apis.calendar.fixUrl, undefined, 'only console pages are offered as fixes');
  // a check older than the newest link does not count
  st.google.accounts[0].linkedAt = 200;
  assert.equal(googleSetup(st, CALLBACK).done.check, false);
  assert.deepEqual(Object.keys(googleLinks()), ['personal', 'project', 'apis', 'consent', 'publish', 'client', 'clients', 'permissions']);
});

test('"Link account" through this server: its own address, the parts asked for, and nothing else', async () => {
  const { call, fake } = await setup({ callback: CALLBACK });
  let r = await call('POST', '/api/v1/connect/google/login', { label: 'work', via: 'server', parts: ['gmail', 'calendar'], actions: true, triage: false, redirectUri: 'https://evil.example/' });
  assert.equal(r.statusCode, 200, r.body);
  assert.deepEqual(fake.calls.at(-1), { method: 'POST', path: '/v1/logins/google', body: { label: 'work', redirectUri: CALLBACK, parts: ['gmail', 'calendar'], actions: true, triage: false } });
  for (const bad of [{ label: 'work', via: 'server', parts: ['drive'] }, { label: 'work', via: 'server', parts: [] }, { label: 'work', via: 'server', actions: 'yes' }, { label: 7 }]) {
    r = await call('POST', '/api/v1/connect/google/login', bad);
    assert.equal(r.statusCode, 400, JSON.stringify(bad));
  }
  r = await call('POST', '/api/v1/connect/google/login', { label: 'home', redirectUri: 'http://127.0.0.1:43123/' });
  assert.deepEqual(fake.calls.at(-1).body, { label: 'home', redirectUri: 'http://127.0.0.1:43123/' }, 'the device loopback as before');
  const none = await setup();
  r = await none.call('POST', '/api/v1/connect/google/login', { label: 'home', via: 'server' });
  assert.equal(r.json().code, 'no_callback');
});

test('Google\'s answer lands on this server: the code goes to the connector once, the page says go back, nothing is logged', async () => {
  const { app, fake, logs } = await setup({ callback: CALLBACK });
  const code = '4/0AeanS-SECRETCODE-1234';
  let r = await app.inject({ url: `/api/v1/connect/google/callback?state=good-state-good-state&code=${encodeURIComponent(code)}&scope=x` });
  assert.equal(r.statusCode, 200);
  assert.match(r.headers['content-type'], /text\/html/);
  assert.equal(r.headers['cache-control'], 'no-store');
  assert.match(r.headers['content-security-policy'], /default-src 'none'/);
  assert.match(r.body, /Google said yes/);
  assert.match(r.body, /href="suslik:\/\/settings\/google-setup"/);
  assert.deepEqual(fake.calls.at(-1), { method: 'POST', path: '/v1/logins/google/input', body: { state: 'good-state-good-state', code } });
  assert.ok(!r.body.includes(code));
  r = await app.inject({ url: '/api/v1/connect/google/callback?state=used-state-used-state&code=4%2Fabcdefghij' });
  assert.equal(r.statusCode, 400);
  assert.match(r.body, /used already/);
  r = await app.inject({ url: '/api/v1/connect/google/callback?state=good-state-good-state&error=access_denied' });
  assert.match(r.body, /Nothing was linked/);
  assert.deepEqual(fake.calls.at(-1), { method: 'POST', path: '/v1/logins/google/input', body: { state: 'good-state-good-state', error: 'access_denied' } },
    'a refusal ends the sign-in it belongs to');
  r = await app.inject({ url: '/api/v1/connect/google/callback?state=used-state-used-state&error=access_denied' });
  assert.match(r.body, /used already/, 'another state ends nothing');
  const before = fake.calls.length;
  for (const q of ['', '?code=4%2Fabc', '?state=%3Cscript%3E&code=x', `?state=${'a'.repeat(100)}&code=x`]) {
    r = await app.inject({ url: `/api/v1/connect/google/callback${q}` });
    assert.equal(r.statusCode, 400, q);
    assert.match(r.body, /incomplete/);
  }
  assert.equal(fake.calls.length, before, 'a malformed answer never reaches the connector');
  assert.ok(!logs.join('\n').includes('SECRETCODE'), 'the code is never logged');
});

test('the setup, its checks and the client: owner only; the client is a signed change checked by the connector', async () => {
  const st = baseState();
  st.google = { accounts: [], client: { set: false }, check: null };
  const { call, tester, owner, fake, notes, logs } = await setup({ st, callback: CALLBACK });
  for (const [m, u] of [['GET', '/api/v1/connect/google/setup'], ['POST', '/api/v1/connect/google/check'], ['POST', '/api/v1/connect/google/redirects']]) {
    assert.equal((await call(m, u, m === 'POST' ? {} : undefined, tester)).statusCode, 403, u);
  }
  let r = await call('GET', '/api/v1/connect/google/setup');
  assert.equal(r.statusCode, 200, r.body);
  assert.equal(r.headers['cache-control'], 'no-store', 'it carries the running sign-in\'s consent link: never kept by a cache');
  assert.equal(r.headers.etag, undefined);
  assert.equal(r.json().via, 'server');
  r = await call('POST', '/api/v1/connect/google/redirects', {});
  assert.deepEqual(fake.calls.at(-2), { method: 'POST', path: '/v1/google/redirects', body: { callback: CALLBACK } });
  r = await call('POST', '/api/v1/connect/google/check', {});
  assert.equal(fake.calls.at(-2).path, '/v1/google/check');

  const key = new DeviceKey();
  await call('POST', '/api/v1/secrets/changes', changeFor(owner, key, 'device.enroll', { name: 'Pixel 9', code: totpAt(SECRET, step() + 1) }).body);
  const id = '123456789012-abcdefghijklmnop.apps.googleusercontent.com';
  let c = changeFor(owner, key, 'google.client', { clientId: id, clientSecret: 'GOCSPX-wrong', type: 'web', path: 'personal' });
  r = await call('POST', '/api/v1/secrets/changes', c.body);
  assert.equal(r.json().ok, false);
  assert.match(r.json().message, /not the client's secret/);
  c = changeFor(owner, key, 'google.client', { clientId: id, clientSecret: 'GOCSPX-right', type: 'web', path: 'personal' });
  r = await call('POST', '/api/v1/secrets/changes', c.body);
  assert.equal(r.json().ok, true, r.body);
  assert.deepEqual(fake.calls.filter((x) => x.path === '/v1/google/client').at(-1).body,
    { id: c.id, clientId: id, clientSecret: 'GOCSPX-right', type: 'web', path: 'personal', callback: CALLBACK, by: 'app:Pixel 9' });
  assert.ok(!r.body.includes('GOCSPX') && !logs.join('\n').includes('GOCSPX') && !JSON.stringify(notes).includes('GOCSPX'));
  assert.ok(notes.some((n) => n.title === '🔐 Your Google OAuth client was set'));
});

test('Restart: the owner restarts one of his modules through the connector; the row says it can be', async () => {
  const st = baseState();
  st.more = { connectors: [{ id: 'demo', title: 'Demo', blurb: 'b', reads: 'r', kind: 'form', state: 'failed', detail: 'It stopped answering',
    accounts: [], multiple: false, steps: [], link: null, fields: [], needsKeys: [], restartable: true }], custom: [], customAvailable: false, customWhy: '' };
  const { call, tester, fake } = await setup({ st });
  assert.equal((await call('GET', '/api/v1/connect')).json().more.connectors[0].restartable, true);
  assert.equal((await call('POST', '/api/v1/connect/demo/restart', undefined, tester)).statusCode, 403);
  const r = await call('POST', '/api/v1/connect/demo/restart');
  assert.equal(r.statusCode, 200, r.body);
  assert.deepEqual(r.json(), { ok: true, restarted: ['demo-mcp'] });
  assert.deepEqual(fake.calls.at(-1), { method: 'POST', path: '/v1/connectors/demo/restart', body: {} });
  assert.equal((await call('POST', '/api/v1/connect/other/restart')).statusCode, 404);
  assert.equal((await call('POST', '/api/v1/connect/BAD%20ID/restart')).statusCode, 404);
});

test('a module the liveness job gave up on is one Inbox item with Restart, once per time it broke', async () => {
  const st = baseState();
  const { fake, notes } = await setup({ st });
  const client = new ConnectClient({ url: 'http://suslik-connect:8001', tokenFile: (() => { const d = fs.mkdtempSync(path.join(os.tmpdir(), 'lv-')); fs.writeFileSync(path.join(d, 't'), TOKEN); return path.join(d, 't'); })(), fetchImpl: fake.fetchImpl });
  const told = [];
  const connect = new Connect({ client, notify: async (u, b) => { told.push(b); } });
  await connect.checkLiveness();                                   // an older connector: 404, nothing
  assert.equal(told.length, 0);
  const at = Math.floor(Date.now() / 1000) - 60;
  st.liveness = { broken: [{ service: 'demo-mcp', title: 'Demo', at, why: 'no answer within the timeout' }, { service: 'Bad Name', title: 'x', at }] };
  await connect.checkLiveness();
  await connect.checkLiveness();
  assert.equal(told.length, 1, 'once, and never for a malformed service');
  assert.equal(told[0].title, 'Demo stopped answering');
  assert.deepEqual(told[0].actions, [{ id: 'restart', label: 'Restart' }]);
  assert.ok(!told[0].body.includes('demo-mcp') && told[0].body.includes('no answer within the timeout'), 'no container name, the reason as said');
  assert.equal(told[0].dedupeKey, `liveness:demo-mcp:${at}`);
  st.liveness.broken[0].at = at + 600;                             // broke again later: told again
  await connect.checkLiveness();
  assert.equal(told.length, 2);
  st.liveness = { broken: [{ service: 'old-mcp', title: 'Old', at: at - 3 * 24 * 3600 }] };
  await connect.checkLiveness();
  assert.equal(told.length, 2, 'long broken before this server saw it: not news');
  assert.equal(notes.length, 0);
});

test('Module doctor: an owner module row carries its resources, history and the fixes waiting for him, shaped', async () => {
  const st = baseState();
  st.more = { connectors: [{ id: 'demo', title: 'Demo', blurb: 'b', reads: 'r', kind: 'form', state: 'failed', detail: 'x',
    accounts: [], multiple: false, steps: [], link: null, fields: [], needsKeys: [], restartable: true,
    care: { usage: [{ container: 'demo-mcp', pids: 498, pidsLimit: 512, pidsAtStart: 12, memMb: 900, memLimitMb: 1024, memMbAtStart: 80, cpuPct: 3.5, at: 5, startedAt: 's', secret: 'x' }],
      history: [{ at: 4, container: 'demo-mcp', event: 'restarted', why: 'no answer', by: 'liveness' }, 'junk'],
      pending: [{ id: 'abcdef0123456789abcd', sentence: 'restart the module demo', tier: 'low', expires: 9 }, { id: '../x', sentence: 's' }] } }],
  custom: [], customAvailable: false, customWhy: '' };
  const { call } = await setup({ st });
  const care = (await call('GET', '/api/v1/connect')).json().more.connectors[0].care;
  assert.deepEqual(care.usage, [{ container: 'demo-mcp', startedAt: 's', pids: 498, pidsLimit: 512, pidsAtStart: 12, memMb: 900, memLimitMb: 1024, memMbAtStart: 80, cpuPct: 3.5, at: 5 }]);
  assert.deepEqual(care.history, [{ at: 4, container: 'demo-mcp', event: 'restarted', why: 'no answer', by: 'liveness' }]);
  assert.deepEqual(care.pending, [{ id: 'abcdef0123456789abcd', sentence: 'restart the module demo', tier: 'low', expires: 9 }]);
});

test('Telegram signed the server out: the row is failed with its sign-in, and the owner gets one Inbox item that opens Connections', async () => {
  const st = baseState();
  st.modules = ['suslik', 'telegram'];
  const at = Math.floor(Date.now() / 1000) - 60;
  // what the connector answers once the backup saw AUTH_KEY_UNREGISTERED: the session file is still there
  st.telegram = { signedIn: false, user: '@ann', signedOut: { reason: 'AUTH_KEY_UNREGISTERED', at } };
  let by = Object.fromEntries(connections(st).map((c) => [c.id, c]));
  assert.equal(by.telegram.state, 'failed', 'never "connected" while Telegram refuses the session');
  assert.match(by.telegram.detail, /Telegram signed Suslik out.*Sign in again/);
  assert.equal(by.telegram.history.state, 'failed');
  // a sign-in under way says its own state; one that failed after it says why
  st.logins.telegram = { id: 'telegram', state: 'qr', message: 'scan', at: at + 5 };
  assert.notEqual(Object.fromEntries(connections(st).map((c) => [c.id, c])).telegram.state, 'failed');
  st.logins.telegram = { id: 'telegram', state: 'failed', message: 'Telegram did not sign in; start again', at: at + 9 };
  assert.equal(Object.fromEntries(connections(st).map((c) => [c.id, c])).telegram.detail, 'Telegram did not sign in; start again');
  st.logins = {};
  // the module off: nothing is claimed
  st.modules = ['suslik'];
  assert.equal(Object.fromEntries(connections(st).map((c) => [c.id, c])).telegram.state, 'off');
  st.modules = ['suslik', 'telegram'];

  const { fake } = await setup({ st });
  const tokenFile = (() => { const d = fs.mkdtempSync(path.join(os.tmpdir(), 'so-')); fs.writeFileSync(path.join(d, 't'), TOKEN); return path.join(d, 't'); })();
  const client = new ConnectClient({ url: 'http://suslik-connect:8001', tokenFile, fetchImpl: fake.fetchImpl });
  const told = [];
  const connect = new Connect({ client, notify: async (u, b) => { told.push(b); } });
  await connect.checkSignins();
  await connect.checkSignins();
  assert.equal(told.length, 1, 'once per time it happened');
  assert.equal(told[0].priority, 'high');
  assert.equal(told[0].target, 'suslik://settings/connections');
  assert.match(told[0].title, /sign in again/);
  assert.ok(!told[0].body.includes('AUTH_KEY'), 'Telegram\'s own word stays in the log');
  st.telegram.signedOut = { reason: 'SESSION_REVOKED', at: at + 3600 };     // signed out again later: told again
  await connect.checkSignins();
  assert.equal(told.length, 2);
  st.telegram = { signedIn: true, user: '@ann' };                           // signed in again: nothing
  await connect.checkSignins();
  assert.equal(told.length, 2);
  by = Object.fromEntries(connections(st).map((c) => [c.id, c]));
  assert.equal(by.telegram.state, 'connected');
});

test('each WhatsApp phone: its account, sign-in, Business switch and key, documented fields only', async () => {
  const st = baseState();
  st.whatsapp.phones = [
    { number: '15550100199', last4: '0199', first: true, email: 'ann@gmail.com', ownEmail: false, signedIn: true, business: false, key: 'WHATSAPP_DECRYPTION_KEY', keySet: true, ownKey: true, token: 'leak' },
    { number: '15550100143', last4: '0143', first: false, email: 'other@example.org', ownEmail: true, signedIn: false, business: false, key: 'WHATSAPP_DECRYPTION_KEY_15550100143', keySet: false, ownKey: false },
    { number: 'nope' }];
  const { call, fake } = await setup({ st });
  const wa = (await call('GET', '/api/v1/connect')).json().connections.find((c) => c.id === 'whatsapp');
  assert.deepEqual(wa.phones.map((p) => [p.last4, p.email, p.signedIn, p.key]),
    [['0199', 'ann@gmail.com', true, 'WHATSAPP_DECRYPTION_KEY'], ['0143', 'other@example.org', false, 'WHATSAPP_DECRYPTION_KEY_15550100143']]);
  assert.ok(!JSON.stringify(wa).includes('leak'));
  let r = await call('POST', '/api/v1/connect/whatsapp/phone', { number: '+15550100143', business: true, extra: 'x' });
  assert.equal(r.statusCode, 200, r.body);
  assert.deepEqual(fake.calls.at(-1).body, { number: '15550100143', business: true });
  assert.equal(r.json().phones[1].business, true);
  assert.equal((await call('POST', '/api/v1/connect/whatsapp/phone', { number: '15550100143', business: 'yes' })).statusCode, 400);
  assert.equal((await call('POST', '/api/v1/connect/whatsapp/phone', { number: 'abc' })).statusCode, 400);
  assert.equal((await call('POST', '/api/v1/connect/whatsapp/phone', { number: '15550100100', business: true })).json().code, 'no_phone');
  await call('POST', '/api/v1/connect/whatsapp/login', { number: '15550100143', email: 'other@example.org' });
  assert.deepEqual(fake.calls.at(-1).body, { email: 'other@example.org', number: '15550100143' });
});

test('older Add account uses a server handoff for a web client and preserves desktop sign-in', async () => {
  const { call, fake } = await setup({ callback: CALLBACK });
  const redirects = { [CALLBACK]: 'missing', 'http://localhost:8765/': 'missing' };
  const redirectUri = 'http://127.0.0.1:33311/';
  for (const [type, expected] of [['', CALLBACK], ['web', CALLBACK], ['desktop', redirectUri]]) {
    fake.st.google.client = { type, redirects };
    const r = await call('POST', '/api/v1/connect/google/login', { label: 'extra', redirectUri });
    assert.equal(r.statusCode, 200);
    assert.deepEqual(fake.calls.at(-1).body, { label: 'extra', redirectUri: expected });
  }
});
