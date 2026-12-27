// SPDX-License-Identifier: AGPL-3.0-only

// The connector framework's gateway API (src/connectors.js), against a fake of the connector service
// (scripts/connector.py /v1/connectors; tests/test_connectors_registry.py checks the real one). Guards: owner only on
// every route; the assistant can propose, read a state and list, and has no approve, turn-on or delete route; the
// owner's Inbox gets the item with the proposal link; approve, on and delete are signed changes (an unsigned body is
// refused, a changed proposal is a 409 stale, the secret is in no log, answer or tripwire); the OAuth callback answers
// a small page, never a stack trace; a definition the engine would refuse is refused here with its reasons.
import { test } from 'node:test';
import assert from 'node:assert/strict';
import crypto from 'node:crypto';
import fs from 'node:fs';
import os from 'node:os';
import path from 'node:path';
import { openDb, Store } from '../src/db.js';
import { Auth, totpAt, base32Decode } from '../src/auth.js';
import { Bridge } from '../src/bridge.js';
import { Inbox } from '../src/inbox.js';
import { buildServer, buildBotServer } from '../src/server.js';
import { loadConfig } from './test-config.js';
import { Secrets } from '../src/secrets.js';
import { Connect, ConnectClient, LocalPanel, oauthCallback, connectorOp } from '../src/connect.js';
import { Connectors } from '../src/connectors.js';
import { definitionDigest } from '../src/connector-def.js';
import { FakeOpenClaw } from './fake-openclaw.js';

const SECRET = Buffer.from('12345678901234567890');
const step = () => Math.floor(Date.now() / 30_000);
const TOKEN = 'c'.repeat(64);
const PASTED = 'oura-PASTEDTOKEN-ABCDEFGH1234';
const DEFINITION = fs.readFileSync(new URL('../../tests/fixtures/connectors/valid/my-weather.json', import.meta.url), 'utf8');
const CALLBACK = 'https://suslik.example.org/api/v1/connect/oauth/callback';

class DeviceKey {
  constructor () {
    const { publicKey, privateKey } = crypto.generateKeyPairSync('ec', { namedCurve: 'prime256v1' });
    this.priv = privateKey;
    this.pub = publicKey.export({ type: 'spki', format: 'der' }).toString('base64');
  }

  sign (text) { return crypto.sign('sha256', Buffer.from(text, 'utf8'), { key: this.priv, dsaEncoding: 'der' }).toString('base64'); }
}

function changeFor (owner, key, op, args, { sign = true } = {}) {
  const id = crypto.randomBytes(10).toString('hex');
  // a pasted token travels beside the signed payload; the payload holds its sha256
  const { secret, ...rest } = args;
  if (secret !== undefined) rest.secretHash = crypto.createHash('sha256').update(secret).digest('hex');
  args = rest;
  const payload = JSON.stringify({ id, op, args, ts: Date.now(), nonce: crypto.randomBytes(16).toString('base64url'), device: owner.deviceId });
  return { id, body: { payload, key: key.pub, ...(sign ? { sig: key.sign(payload) } : {}), ...(secret !== undefined ? { secret } : {}) } };
}

/** The connector service's /v1/connectors side, in memory. */
function fakeConnector () {
  const calls = [];
  const proposals = new Map();
  const installed = new Map();
  const json = (status, body) => new Response(JSON.stringify(body), { status, headers: { 'content-type': 'application/json' } });
  const SUMMARY = { fetches: ['Reads from api.open-meteo.com'], domains: ['api.open-meteo.com'], every: 'every 6 hours', stores: ['Each item becomes a memory episode'], needs: [{ kind: 'token', label: 'Your Weather token' }], script: null };
  const entry = (id, defn) => ({
    id, title: defn.title, blurb: defn.blurb, reads: '', kind: 'form', state: 'connected', detail: 'Running', accounts: [], multiple: false, fields: [], steps: [],
    link: null, needsKeys: [], source: 'custom', on: installed.get(id).on, memory: { on: false, episodes: 0, ready: 0 },
    lastRun: { at: 5, ok: true, message: '1 request to api.open-meteo.com' }, needsSignin: false, digest: installed.get(id).digest,
    summary: SUMMARY,
    auth: [{ kind: 'token', label: 'Token', field: { name: 'token', label: 'Personal token', pattern: '^[A-Za-z0-9_-]{20,200}$', hint: 'about 30 letters and digits', placeholder: '' } }],
  });
  const fetchImpl = async (url, opts = {}) => {
    const u = new URL(url);
    const p = u.pathname;
    const body = opts.body ? JSON.parse(opts.body) : undefined;
    calls.push({ method: opts.method, path: p, search: u.search, body });
    if (opts.headers?.authorization !== `Bearer ${TOKEN}`) return json(401, { error: 'unauthorized', code: 'unauthorized' });
    if (p === '/v1/state') return json(200, { keys: {}, catalog: [], modules: [], more: { connectors: [...installed].map(([id, v]) => entry(id, v.defn)), custom: [], customAvailable: true, customWhy: '', proposals: [...proposals.values()].map((x) => ({ id: x.id, title: x.defn.title, state: 'new', at: 5 })) } });
    if (p === '/v1/connectors/proposals' && opts.method === 'POST') {
      const defn = JSON.parse(body.definition);
      const id = 'p' + crypto.randomBytes(8).toString('hex');
      const digest = definitionDigest(body.definition, body.transform);
      proposals.set(id, { id, defn, digest, by: body.by, text: body.definition });
      return json(200, { id, digest });
    }
    let m = p.match(/^\/v1\/connectors\/proposals\/(p[a-f0-9]{16})$/);
    if (m) {
      const x = proposals.get(m[1]);
      if (!x) return json(404, { error: 'This proposal was approved, rejected or has expired.', code: 'unknown' });
      if (opts.method === 'DELETE') { proposals.delete(m[1]); return json(200, { ok: true }); }
      return json(200, { id: x.id, digest: x.digest, title: x.defn.title, summary: SUMMARY, definition: x.defn, transform: null });
    }
    m = p.match(/^\/v1\/connectors\/(p[a-f0-9]{16})\/approve$/);
    if (m) {
      const x = proposals.get(m[1]);
      if (!x) return json(404, { error: 'This proposal was approved, rejected or has expired.', code: 'unknown' });
      if (body.digest !== x.digest) return json(409, { error: 'This proposal changed after you read it: open it again.', code: 'stale' });
      installed.set(x.defn.id, { defn: x.defn, digest: x.digest, on: true, secret: body.secret });
      proposals.delete(m[1]);
      return json(200, { ok: true, id: x.defn.id });
    }
    if (p === '/v1/connectors/oauth/finish') {
      if (body.state === 'unknown-state-unknown-state') return json(400, { error: 'This sign-in ran out.', code: 'oauth' });
      return json(200, { ok: true, id: 'my-weather' });
    }
    m = p.match(/^\/v1\/connectors\/([a-z][a-z0-9-]*)$/);
    if (m && installed.has(m[1])) {
      const x = installed.get(m[1]);
      if (opts.method === 'DELETE') { installed.delete(m[1]); return json(200, { ok: true }); }
      if (opts.method === 'PUT' && body.on === true && body.digest !== x.digest) return json(409, { error: 'This is not the version you read.', code: 'stale' });
      if (opts.method === 'PUT' && typeof body.on === 'boolean') x.on = body.on;
      return json(200, entry(m[1], x.defn));
    }
    m = p.match(/^\/v1\/connectors\/([a-z][a-z0-9-]*)\/(oauth|token)$/);
    if (m && opts.method === 'POST') {
      if (m[2] === 'oauth') return json(200, { url: `https://provider.example.net/authorize?redirect_uri=${encodeURIComponent(body.redirect)}&state=s` });
      return json(200, { ok: true });
    }
    return json(404, { error: 'not found', code: 'not_found' });
  };
  return { fetchImpl, calls, proposals, installed };
}

const MCP_ANSWERS = { 'https://ok.example/mcp': { ok: true }, 'https://no.example/mcp': { ok: false, refused: true, why: 'trusted partners only' }, 'https://key.example/mcp': { ok: false, why: 'no way in' } };

async function setup ({ url = 'http://suslik-connect:8001', callback = CALLBACK } = {}) {
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), 'suslik-connectors-'));
  const tokenFile = path.join(dir, 'connect.token');
  fs.writeFileSync(tokenFile, TOKEN + '\n');
  const fake = fakeConnector();
  const client = new ConnectClient({ url, tokenFile, fetchImpl: fake.fetchImpl });
  const notes = [];
  const logs = [];
  const notify = async (userId, body) => { notes.push(body); };
  const connect = new Connect({ client, notify, log: (l) => logs.push(l) });
  const connectors = new Connectors({ client, callback, dataDir: dir, log: (l) => logs.push(l), notify });
  const config = loadConfig({ SUSLIK_PACE_MS: '0', SUSLIK_SECRET_KEY: crypto.randomBytes(32).toString('hex') });
  const db = openDb(':memory:');
  const store = new Store(db);
  const auth = new Auth({ db, config });
  auth.setPassword('owner password 123');
  auth.setTotpSecret(SECRET);
  const panel = new LocalPanel({ client, auth, dataDir: dir, log: (l) => logs.push(l) });
  const secrets = new Secrets({ panel, waitMs: 50, pollMs: 5, sleep: async () => {}, notify, log: (l) => logs.push(l), forget: () => 'x', applyConnector: (op, args) => connectorOp(client, op, args) });
  const bridge = new Bridge({ store, oc: new FakeOpenClaw(), config });
  const app = buildServer({ config, auth, bridge, store, secrets, connect, connectors, requestLog: (line) => logs.push(line) });
  const inbox = new Inbox({ db });
  const delivered = [];
  const bot = buildBotServer({ inbox, token: 'bot-secret', connectors, cards: { approvals: { mcp: { check: async (u) => MCP_ANSWERS[u] ?? null } } }, deliver: async (u, item) => { delivered.push(item.id); }, log: (l) => logs.push(l) });
  const login = async (payload) => {
    const r = await app.inject({ method: 'POST', url: '/api/v1/auth/login', payload });
    assert.equal(r.statusCode, 200, r.body);
    const token = r.json().token;
    return { authorization: `Bearer ${token}`, deviceId: auth.authenticate(token).id };
  };
  const owner = await login({ password: 'owner password 123', totp: totpAt(SECRET, step()), deviceName: 'Pixel 9' });
  const t = auth.createTestUser('tester');
  const tester = await login({ username: 'tester', password: t.password, totp: totpAt(base32Decode(t.totpSecret), step()), deviceName: 'X' });
  const call = (method, u, payload, who = owner) => app.inject({ method, url: u, headers: { authorization: who.authorization }, ...(payload !== undefined ? { payload } : {}) });
  const botCall = (method, u, payload, headers = { authorization: 'Bearer bot-secret' }) => bot.inject({ method, url: u, headers, ...(payload !== undefined ? { payload } : {}) });
  // the owner's phone, set up with the authenticator code
  const key = new DeviceKey();
  if (!url) return { app, call, connectors };
  const enrol = await call('POST', '/api/v1/secrets/changes', changeFor(owner, key, 'device.enroll', { name: 'Pixel 9', code: totpAt(SECRET, step() + 1) }).body);
  assert.equal(enrol.json().ok, true, enrol.body);
  return { app, bot, owner, tester, fake, notes, logs, call, botCall, inbox, delivered, key, connectors };
}

const propose = (botCall, payload = { definition: DEFINITION, note: 'for the weather' }) => botCall('POST', '/internal/connectors/proposals', payload);

test('non-owner: 403 on every owner route; off without a connector', async () => {
  const { app, call, tester } = await setup();
  for (const [method, url, body] of [
    ['POST', '/api/v1/connect/more/my-weather/oauth'], ['PUT', '/api/v1/connect/more/my-weather', { on: false }],
    ['POST', '/api/v1/connect/more/my-weather/token', { token: PASTED }], ['GET', '/api/v1/connect/proposals/p0123456789abcdef'],
    ['POST', '/api/v1/connect/proposals', { definition: DEFINITION }], ['DELETE', '/api/v1/connect/proposals/p0123456789abcdef'],
  ]) {
    const r = await call(method, url, body, tester);
    assert.equal(r.statusCode, 403, `${method} ${url}`);
    assert.equal(r.json().code, 'owner_only');
    assert.equal((await app.inject({ method, url })).statusCode, 401, `${method} ${url} without a session`);
  }
  const off = await setup({ url: '' });
  assert.equal((await off.call('GET', '/api/v1/connect/proposals/p0123456789abcdef')).json().code, 'not_enabled');
});

test('the assistant proposes: the owner gets an Inbox item with the proposal link; the answer is {id, state}', async () => {
  const { botCall, inbox, delivered, fake } = await setup();
  assert.equal((await botCall('POST', '/internal/connectors/proposals', { definition: DEFINITION }, {})).statusCode, 401);
  const r = await propose(botCall);
  assert.equal(r.statusCode, 200, r.body);
  const { id, state } = r.json();
  assert.equal(state, 'waiting');
  assert.match(id, /^p[a-f0-9]{16}$/);
  assert.equal(fake.calls.find((c) => c.path === '/v1/connectors/proposals').body.by, 'assistant');
  const [item] = inbox.list(1).items;
  assert.equal(item.title, 'Approve the Weather connector?');
  assert.equal(item.target, `suslik://connector-proposal/${id}`);
  assert.equal(delivered.length, 1);
  // an object definition is accepted too, and its text is what is stored
  const o = await propose(botCall, { definition: JSON.parse(DEFINITION) });
  assert.equal(o.statusCode, 200, o.body);
});

test('a definition the engine would refuse is a 422 with the reasons, and nothing is stored or sent', async () => {
  const { botCall, call, fake, inbox } = await setup();
  const bad = JSON.stringify({ ...JSON.parse(DEFINITION), domains: ['localhost'] });
  for (const r of [await propose(botCall, { definition: bad }), await call('POST', '/api/v1/connect/proposals', { definition: bad })]) {
    assert.equal(r.statusCode, 422, r.body);
    assert.ok(r.json().reasons.length >= 1);
    assert.equal(r.json().code, 'invalid');
  }
  assert.equal((await propose(botCall, { definition: '{not json' })).statusCode, 422);
  assert.equal((await propose(botCall, { definition: DEFINITION, transform: 'x = 1' })).statusCode, 422, 'a script without transform: true');
  assert.equal((await propose(botCall, {})).statusCode, 400);
  const big = await propose(botCall, { definition: DEFINITION, transform: '#'.repeat(16 * 1024 + 1) });
  assert.equal(big.statusCode, 413, 'a script over 16 KB');
  assert.equal(big.json().code, 'too_large');
  assert.equal(fake.calls.filter((c) => c.path === '/v1/connectors/proposals').length, 0);
  assert.equal(inbox.list(1).items.length, 0);
});

test('the assistant listener has no approve, turn-on or delete route', async () => {
  const { botCall } = await setup();
  const r = await propose(botCall);
  const { id } = r.json();
  for (const [method, url, body] of [
    ['POST', `/internal/connectors/proposals/${id}/approve`, { digest: 'a'.repeat(64) }], ['POST', `/internal/connectors/${id}/approve`, {}],
    ['POST', '/internal/connectors/approve', {}], ['PUT', '/internal/connectors/my-weather', { on: true }],
    ['POST', '/internal/connectors/my-weather/on', {}], ['DELETE', '/internal/connectors/my-weather'],
    ['DELETE', `/internal/connectors/proposals/${id}`], ['POST', '/api/v1/secrets/changes', {}], ['POST', '/internal/connect/oauth', {}],
  ]) {
    assert.equal((await botCall(method, url, body)).statusCode, 404, `${method} ${url}`);
  }
});

test('the assistant reads a proposal\'s state, and lists only ids, titles, on and the last run', async () => {
  const { botCall, call, owner, key, fake } = await setup();
  const a = (await propose(botCall)).json().id;
  assert.deepEqual((await botCall('GET', `/internal/connectors/proposals/${a}`)).json(), { id: a, state: 'waiting' });
  // rejected by the owner
  assert.equal((await call('DELETE', `/api/v1/connect/proposals/${a}`)).statusCode, 200);
  assert.equal((await botCall('GET', `/internal/connectors/proposals/${a}`)).json().state, 'rejected');
  assert.equal((await botCall('GET', '/internal/connectors/proposals/p0000000000000000')).json().state, 'expired');
  assert.equal((await botCall('GET', '/internal/connectors/proposals/nonsense')).statusCode, 404);
  // approved by the phone
  const p = fake.proposals;
  const b = (await propose(botCall)).json().id;
  const digest = p.get(b).digest;
  const r = await call('POST', '/api/v1/secrets/changes', changeFor(owner, key, 'connector.approve', { id: b, digest, secret: PASTED }).body);
  assert.equal(r.statusCode, 200, r.body);
  assert.equal(r.json().ok, true, r.body);
  assert.equal((await botCall('GET', `/internal/connectors/proposals/${b}`)).json().state, 'approved');
  const list = (await botCall('GET', '/internal/connectors')).json();
  assert.deepEqual(list, [{ id: 'my-weather', title: 'Weather', on: true, lastRun: { at: 5, ok: true, message: '1 request to api.open-meteo.com' } }]);
  assert.ok(!JSON.stringify(list).includes(PASTED));
});

test('the assistant sees what the server is signed in to (names only), and whether a service lets Suslik in', async () => {
  const { botCall, connectors } = await setup();
  const real = connectors.client.call.bind(connectors.client);
  connectors.client.call = async (m, p, ...rest) => {
    const r = await real(m, p, ...rest);
    return p === '/v1/state' ? { ...r, serverAccounts: [{ title: 'Dropbox', usedFor: 'the backup', account: 'someone' }],
      extensions: [{ id: 'dropbox-files', source: 'builtin', title: 'Dropbox', blurb: 'Reads it.', on: false, detail: 'Signed in already.', accounts: ['someone'] }, { id: 'my-x', source: 'custom', title: 'X' }] } : r;
  };
  const r = (await botCall('GET', '/internal/connections')).json();
  assert.deepEqual(r.signedIn, [{ title: 'Dropbox', usedFor: 'the backup' }]);
  assert.deepEqual(r.offered, [{ title: 'Dropbox', blurb: 'Reads it.', on: false, detail: 'Signed in already.', link: 'suslik://settings/ext-dropbox-files' }]);
  assert.ok(Array.isArray(r.connectors));
  const check = async (url) => (await botCall('POST', '/internal/connections/check', { url })).json();
  assert.deepEqual(await check('https://ok.example/mcp'), { signIn: 'yes', why: null });
  assert.deepEqual(await check('https://no.example/mcp'), { signIn: 'refused', why: 'trusted partners only' });
  assert.deepEqual(await check('https://key.example/mcp'), { signIn: 'token', why: 'no way in' });
  assert.deepEqual(await check('https://other.example/mcp'), { signIn: 'unknown', why: null });
  assert.equal((await botCall('POST', '/internal/connections/check', { url: 'http://ok.example' })).statusCode, 400);
  assert.equal((await botCall('GET', '/internal/connections', undefined, {})).statusCode, 401);
});

test('approve is a signed change: an unsigned body is refused, a changed proposal is 409 stale, the secret is never logged or told', async () => {
  const { botCall, call, owner, key, fake, logs, notes, inbox } = await setup();
  const id = (await propose(botCall)).json().id;
  const digest = fake.proposals.get(id).digest;
  // there is no unsigned approve route for the app: the route does not exist, and the change op refuses an unsigned body
  for (const [method, url] of [['POST', `/api/v1/connect/proposals/${id}/approve`], ['POST', `/api/v1/connect/more/my-weather/approve`], ['PUT', '/api/v1/connect/more/my-weather']]) {
    const r = await call(method, url, method === 'PUT' ? { on: true } : { digest });
    assert.ok([400, 404].includes(r.statusCode), `${method} ${url} -> ${r.statusCode}`);
    assert.notEqual(r.statusCode, 200);
  }
  assert.equal((await call('PUT', '/api/v1/connect/more/my-weather', { on: true })).json().code, 'signed_required');
  let r = await call('POST', '/api/v1/secrets/changes', changeFor(owner, key, 'connector.approve', { id, digest, secret: PASTED }, { sign: false }).body);
  assert.equal(r.json().code, 'step_up_required');
  assert.equal(fake.installed.size, 0);
  // a digest that differs: stale
  r = await call('POST', '/api/v1/secrets/changes', changeFor(owner, key, 'connector.approve', { id, digest: 'f'.repeat(64), secret: PASTED }).body);
  assert.equal(r.statusCode, 409, r.body);
  assert.equal(r.json().code, 'stale');
  assert.equal(fake.installed.size, 0);
  // the right one
  r = await call('POST', '/api/v1/secrets/changes', changeFor(owner, key, 'connector.approve', { id, digest, secret: PASTED }).body);
  assert.equal(r.json().ok, true, r.body);
  assert.equal(fake.installed.get('my-weather').secret, PASTED, 'the secret reached the connector once');
  const everywhere = JSON.stringify({ logs, notes, inbox: inbox.list(1).items, answer: r.body });
  assert.ok(!everywhere.includes(PASTED), 'the secret is in no log, answer, tripwire or inbox item');
  assert.ok(notes.some((n) => n.title.startsWith('🔐 Connector proposal ')), 'the tripwire names the proposal');
});

test('turn on and delete are signed changes; off and memory are unsigned', async () => {
  const { botCall, call, owner, key, fake } = await setup();
  const id = (await propose(botCall)).json().id;
  const digest = fake.proposals.get(id).digest;
  await call('POST', '/api/v1/secrets/changes', changeFor(owner, key, 'connector.approve', { id, digest }).body);
  let r = await call('PUT', '/api/v1/connect/more/my-weather', { on: false });
  assert.equal(r.statusCode, 200, r.body);
  assert.equal(r.json().on, false);
  assert.equal(r.json().source, 'custom');
  assert.equal(r.json().digest, digest);
  assert.equal(r.json().summary.every, 'every 6 hours');
  r = await call('PUT', '/api/v1/connect/more/my-weather', { memory: true });
  assert.equal(r.statusCode, 200);
  assert.deepEqual(fake.calls.at(-2).body, { memory: true, by: 'app' });
  assert.equal((await call('PUT', '/api/v1/connect/more/my-weather', { on: false, memory: true })).statusCode, 400);
  assert.equal((await call('PUT', '/api/v1/connect/more/my-weather', {})).statusCode, 400);
  assert.equal((await call('PUT', '/api/v1/connect/more/My_Weather', { on: false })).statusCode, 404);
  r = await call('POST', '/api/v1/secrets/changes', changeFor(owner, key, 'connector.on', { id: 'my-weather', digest }).body);
  assert.equal(r.json().ok, true, r.body);
  assert.equal(fake.installed.get('my-weather').on, true);
  r = await call('POST', '/api/v1/secrets/changes', changeFor(owner, key, 'connector.on', { id: 'my-weather', digest: 'e'.repeat(64) }).body);
  assert.equal(r.statusCode, 409, 'not the installed version');
  r = await call('POST', '/api/v1/secrets/changes', changeFor(owner, key, 'connector.delete', { id: 'my-weather', data: 'forget' }).body);
  assert.equal(r.json().ok, true, r.body);
  assert.equal(fake.calls.at(-1).path + fake.calls.at(-1).search, '/v1/connectors/my-weather?data=forget');
  assert.equal(fake.installed.size, 0);
  r = await call('POST', '/api/v1/secrets/changes', changeFor(owner, key, 'connector.delete', { id: 'my-weather', data: 'all' }).body);
  assert.equal(r.json().ok, false);
});

test('the owner reads a proposal and makes one of their own', async () => {
  const { call, fake } = await setup();
  let r = await call('POST', '/api/v1/connect/proposals', { definition: DEFINITION });
  assert.equal(r.statusCode, 200, r.body);
  const { id, digest } = r.json();
  assert.equal(fake.calls.find((c) => c.path === '/v1/connectors/proposals').body.by, 'owner');
  r = await call('GET', `/api/v1/connect/proposals/${id}`);
  assert.equal(r.statusCode, 200);
  assert.equal(r.json().digest, digest);
  assert.equal(r.json().title, 'Weather');
  assert.deepEqual(Object.keys(r.json().summary), ['fetches', 'domains', 'every', 'stores', 'needs', 'script']);
  assert.equal((await call('GET', '/api/v1/connect/proposals/nope')).statusCode, 404);
  assert.equal((await call('GET', '/api/v1/connect/proposals/p0000000000000000')).statusCode, 404);
  // GET /api/v1/connect carries the proposals waiting
  const st = await call('GET', '/api/v1/connect');
  assert.equal(st.statusCode, 200, st.body);
  assert.deepEqual(st.json().more.proposals.map((x) => [x.id, x.title, x.state]), [[id, 'Weather', 'new']]);
});

test('OAuth: the address to open carries this server\'s callback; a token is checked against its pattern, then sealed', async () => {
  const { call, botCall, fake, owner, key, logs } = await setup();
  const id = (await propose(botCall)).json().id;
  await call('POST', '/api/v1/secrets/changes', changeFor(owner, key, 'connector.approve', { id, digest: fake.proposals.get(id).digest }).body);
  let r = await call('POST', '/api/v1/connect/more/my-weather/oauth');
  assert.equal(r.statusCode, 200, r.body);
  assert.match(r.json().url, /^https:\/\/provider\.example\.net\//);
  const sent = fake.calls.find((c) => c.path === '/v1/connectors/my-weather/oauth').body;
  assert.equal(sent.redirect, CALLBACK);
  assert.equal(sent.device, String(owner.deviceId));
  const none = await setup({ callback: '' });
  assert.equal((await none.call('POST', '/api/v1/connect/more/my-weather/oauth')).json().code, 'no_callback');
  // a token
  r = await call('POST', '/api/v1/connect/more/my-weather/token', { token: 'short' });
  assert.equal(r.statusCode, 400);
  assert.equal(r.json().code, 'bad_value');
  assert.ok(!r.body.includes('short'));
  assert.equal((await call('POST', '/api/v1/connect/more/my-weather/token', { token: 'has space ' + PASTED })).statusCode, 400);
  assert.equal(fake.calls.filter((c) => c.path.endsWith('/token')).length, 0, 'a token that does not fit never reaches the connector');
  r = await call('POST', '/api/v1/connect/more/my-weather/token', { token: PASTED });
  assert.equal(r.statusCode, 200, r.body);
  assert.deepEqual(fake.calls.find((c) => c.path.endsWith('/token')).body, { token: PASTED });
  assert.ok(!r.body.includes(PASTED) && !logs.join('\n').includes(PASTED));
});

test('the public callback: a tiny page, no session, no-store, a CSP; unknown state is a 400 page, never a stack trace', async () => {
  const { app, fake, logs } = await setup();
  const code = 'authcode-SECRETCODE-1234';
  let r = await app.inject({ url: `/api/v1/connect/oauth/callback?state=good-state-good-state&code=${code}` });
  assert.equal(r.statusCode, 200);
  assert.match(r.headers['content-type'], /text\/html/);
  assert.equal(r.headers['cache-control'], 'no-store');
  assert.match(r.headers['content-security-policy'], /default-src 'none'/);
  assert.match(r.body, /You can close this page and go back to Suslik\./);
  assert.deepEqual(fake.calls.at(-1), { method: 'POST', path: '/v1/connectors/oauth/finish', search: '', body: { state: 'good-state-good-state', code } });
  assert.ok(!r.body.includes(code));
  r = await app.inject({ url: '/api/v1/connect/oauth/callback?state=unknown-state-unknown-state&code=abcdef' });
  assert.equal(r.statusCode, 400);
  assert.match(r.body, /<html/);
  assert.ok(!/at .*\.js|Error:|stack/i.test(r.body), 'no stack trace');
  const before = fake.calls.length;
  for (const q of ['', '?code=abc', '?state=%3Cscript%3E&code=x', `?state=${'a'.repeat(200)}&code=x`, '?state=good-state-good-state&error=access_denied']) {
    r = await app.inject({ url: `/api/v1/connect/oauth/callback${q}` });
    assert.equal(r.statusCode, 400, q);
    assert.equal(r.headers['cache-control'], 'no-store');
  }
  assert.equal(fake.calls.length, before, 'a malformed answer never reaches the connector');
  assert.ok(!logs.join('\n').includes('SECRETCODE'));
});

test('the public callback is rate limited per address, and an unreachable connector is a 400 page too', async () => {
  const { app, fake } = await setup();
  let limited = 0;
  for (let i = 0; i < 40; i++) {
    const r = await app.inject({ url: '/api/v1/connect/oauth/callback?state=good-state-good-state&code=abc' });
    if (r.headers['retry-after']) limited++;
  }
  assert.ok(limited >= 10, `limited ${limited}`);
  assert.ok(fake.calls.length <= 31);
  const off = await setup({ url: '' });
  const r = await off.app.inject({ url: '/api/v1/connect/oauth/callback?state=good-state-good-state&code=abc' });
  assert.equal(r.statusCode, 400, 'no connector: the same small page, not a 5xx');
  assert.match(r.body, /go back to Suslik/);
});

test('GET /api/v1/connect: more keeps its old fields and gains the connector framework\'s', async () => {
  const { shapeMore, shapeConnector } = await import('../src/connect.js');
  const c = shapeConnector({
    id: 'my-weather', title: 'Weather', kind: 'form', state: 'connected', source: 'custom', on: true, digest: 'a'.repeat(64),
    memory: { on: false, episodes: 3, ready: 1 }, lastRun: { at: 5, ok: true, message: 'ok' }, needsSignin: false,
    auth: [{ kind: 'token', label: 'Token', field: { name: 'token', label: 'Personal token', pattern: '^x$', hint: '', placeholder: '' } }],
    summary: { fetches: ['Reads from a.example.com'], domains: ['a.example.com'], every: 'every hour', stores: [], needs: [{ kind: 'token', label: 'Your token' }], script: { lines: 34 } },
    secretValue: 'leak',
  });
  assert.equal(c.source, 'custom');
  assert.equal(c.on, true);
  assert.deepEqual(c.memory, { on: false, episodes: 3, ready: 1 });
  assert.equal(c.summary.script.lines, 34);
  assert.equal(c.auth[0].field.secret, true);
  assert.ok(!JSON.stringify(c).includes('leak'));
  const old = shapeConnector({ id: 'flights', title: 'Flights', kind: 'keys' });
  assert.equal('source' in old, false, 'an older connector service adds nothing');
  assert.equal('on' in old, false);
  const more = shapeMore({ connectors: [], custom: [], proposals: [{ id: 'p0123456789abcdef', title: 'Weather', state: 'update', at: 9 }, { id: 'bad' }] });
  assert.deepEqual(more.proposals, [{ id: 'p0123456789abcdef', title: 'Weather', state: 'update', at: 9 }]);
  assert.equal('proposals' in shapeMore({ connectors: [] }), false);
});

test('GET /api/v1/connect: one of the owner\'s own modules reaches the apps as a catalog-like row with no way in and no switch', async () => {
  const { shapeMore } = await import('../src/connect.js');
  // as connectors_registry.Registry.owner_entries writes it: `source: owner` is the connector service's word only
  const more = shapeMore({ connectors: [{
    id: 'linkedin', title: 'LinkedIn', blurb: 'The assistant reads and acts on your LinkedIn.', kind: 'form', state: 'connected',
    detail: 'Running · installed by you', reads: 'You installed this module yourself: Suslik neither ships nor updates it.',
    accounts: [], multiple: false, fields: [], steps: [], link: null, needsKeys: [], source: 'owner', auth: [], on: true,
    memory: null, lastRun: { at: 1796007525, ok: true, message: 'check job ok' }, needsSignin: false,
  }] });
  const [row] = more.connectors;
  assert.equal(row.id, 'linkedin');
  assert.equal('source' in row, false, 'the apps read no source as the catalog\'s, never as his own signed connector');
  assert.deepEqual([row.state, row.on, row.detail, row.kind], ['connected', true, 'Running · installed by you', 'form']);
  assert.deepEqual([row.auth, row.fields, row.needsKeys, 'memory' in row], [[], [], [], false]);
  assert.deepEqual(row.lastRun, { at: 1796007525, ok: true, message: 'check job ok' });
});

test('the connector callback address is this server\'s own https name', () => {
  assert.equal(oauthCallback('https://suslik.example.org', ''), 'https://suslik.example.org/api/v1/connect/oauth/callback');
  assert.equal(oauthCallback('https://suslik.example.org', '/app'), 'https://suslik.example.org/app/api/v1/connect/oauth/callback');
  assert.equal(oauthCallback('http://192.168.1.2:8000', ''), '');
});

// The web panel's path: the panel verifies and answers ok with an instruction; this server calls the connector itself,
// only when the panel said ok and the instruction is the one that was signed.
function panelServer (key, mode, { fake, client, notes, logs }) {
  const results = new Map();
  const panel = {
    enabled: true,
    async call (p, { method = 'GET', body = null } = {}) {
      if (p === '/internal/v1/devices') return { status: 200, json: { devices: [{ id: 'x', key: key.pub }] } };
      if (method === 'POST' && p === '/internal/v1/requests') {
        const pl = JSON.parse(body.payload);
        const a = pl.args;
        const head = String(a.digest || '').slice(0, 12);
        const r = mode === 'refuse' ? { state: 'done', ok: false, message: 'this phone is not set up', at: 1 }
          : { state: 'done', ok: true, message: 'Confirmed.', at: 1, connector: { op: pl.op, id: a.id, ...(a.data ? { data: a.data } : { digestHead: mode === 'forged' ? '0'.repeat(12) : head }) } };
        results.set(pl.id, { id: pl.id, ...r });
        return { status: 202, json: { id: pl.id, state: 'waiting' } };
      }
      const m = p.match(/^\/internal\/v1\/requests\/([a-f0-9]+)$/);
      if (m) return { status: 200, json: results.get(m[1]) || { id: m[1], state: 'waiting' } };
      return { status: 404, json: {} };
    },
  };
  return new Secrets({ panel, waitMs: 50, pollMs: 5, sleep: async () => {}, notify: async (u, b) => { notes.push(b); }, log: (l) => logs.push(l),
    applyConnector: (op, args) => connectorOp(client, op, args) });
}

test('panel servers: the gateway applies a connector change only when the panel said ok and its instruction is the signed one', async () => {
  const t = await setup();
  const { fake, key, owner, logs, notes } = t;
  const client = t.connectors.client;
  const id = (await propose(t.botCall)).json().id;
  const digest = fake.proposals.get(id).digest;
  const device = { id: owner.deviceId, name: 'Pixel 9' };
  const approve = (secrets, args) => secrets.submit(device, changeFor(owner, key, 'connector.approve', args).body);
  const approves = () => fake.calls.filter((c) => c.path.endsWith('/approve'));
  // the panel refuses: no call
  await approve(panelServer(key, 'refuse', { fake, client, notes, logs }), { id, digest, secret: PASTED });
  assert.equal(approves().length, 0);
  // a forged instruction (another digest than the signed one): refused, no call
  const forged = await approve(panelServer(key, 'forged', { fake, client, notes, logs }), { id, digest, secret: PASTED });
  assert.equal(forged.ok, false);
  assert.equal(forged.code, 'mismatch');
  assert.equal(approves().length, 0);
  // the panel says ok with the right instruction: the gateway calls the connector with the signed payload's secret
  const ok = await approve(panelServer(key, 'ok', { fake, client, notes, logs }), { id, digest, secret: PASTED });
  assert.equal(ok.ok, true, JSON.stringify(ok));
  assert.equal(approves().length, 1);
  assert.deepEqual(approves()[0].body, { digest, secret: PASTED });
  assert.equal(fake.installed.get('my-weather').secret, PASTED);
  // a stale digest is a 409 from the connector, through the same path
  const id2 = (await propose(t.botCall)).json().id;
  await assert.rejects(approve(panelServer(key, 'ok', { fake, client, notes, logs }), { id: id2, digest: 'f'.repeat(64) }), (e) => e.status === 409 && e.code === 'stale');
  // turn on and delete
  const server = panelServer(key, 'ok', { fake, client, notes, logs });
  assert.equal((await server.submit(device, changeFor(owner, key, 'connector.on', { id: 'my-weather', digest }).body)).ok, true);
  assert.equal((await server.submit(device, changeFor(owner, key, 'connector.delete', { id: 'my-weather', data: 'keep' }).body)).ok, true);
  assert.equal(fake.installed.size, 0);
  assert.ok(!JSON.stringify({ logs, notes }).includes(PASTED), 'the secret is in no log or tripwire');
});

test('panel servers: a change the panel answers late is applied once, when the app polls', async () => {
  const t = await setup();
  const { fake, key, owner, logs, notes } = t;
  const id = (await propose(t.botCall)).json().id;
  const digest = fake.proposals.get(id).digest;
  const server = panelServer(key, 'ok', { fake, client: t.connectors.client, notes, logs });
  const real = server.panel.call.bind(server.panel);
  let hide = true;
  server.panel.call = async (p, o) => { const r = await real(p, o); return hide && /requests\/[a-f0-9]+$/.test(p) ? { status: 200, json: { id: 'x', state: 'waiting' } } : r; };
  const c = changeFor(owner, key, 'connector.approve', { id, digest, secret: PASTED });
  assert.equal((await server.submit({ id: owner.deviceId, name: 'Pixel 9' }, c.body)).state, 'waiting');
  assert.equal(fake.installed.size, 0);
  hide = false;
  assert.equal((await server.state(c.id)).ok, true);
  assert.equal((await server.state(c.id)).ok, true);
  assert.equal(fake.calls.filter((x) => x.path.endsWith('/approve')).length, 1, 'once');
  assert.equal(fake.installed.size, 1);
});

test('a pasted token stays off the panel: the signed payload holds its hash, the token is checked here and kept in memory', async () => {
  const t = await setup();
  const { fake, key, owner, logs, notes } = t;
  const id = (await propose(t.botCall)).json().id;
  const digest = fake.proposals.get(id).digest;
  const device = { id: owner.deviceId, name: 'Pixel 9' };
  const seen = [];
  const server = panelServer(key, 'ok', { fake, client: t.connectors.client, notes, logs });
  const call = server.panel.call.bind(server.panel);
  server.panel.call = async (p, o) => { if (o?.body) seen.push(JSON.stringify(o.body)); return call(p, o); };
  const c = changeFor(owner, key, 'connector.approve', { id, digest, secret: PASTED });
  assert.equal(c.body.secret, PASTED);
  assert.equal(JSON.parse(c.body.payload).args.secretHash, crypto.createHash('sha256').update(PASTED).digest('hex'));
  assert.ok(!c.body.payload.includes(PASTED));
  assert.equal((await server.submit(device, c.body)).ok, true);
  assert.ok(seen.length >= 1 && !seen.join('').includes(PASTED), 'the request to the panel has no token');
  assert.ok(seen.join('').includes('secretHash'));
  assert.equal(fake.installed.get('my-weather').secret, PASTED);
  // a token that is not the hashed one: 400, nothing applied, the connector never called
  const id2 = (await propose(t.botCall)).json().id;
  const before = fake.calls.length;
  const bad = changeFor(owner, key, 'connector.approve', { id: id2, digest: fake.proposals.get(id2).digest, secret: PASTED });
  bad.body.secret = PASTED + 'x';
  await assert.rejects(server.submit(device, bad.body), (e) => e.status === 400 && e.code === 'bad_secret');
  // a token without its hash, a hash without its token, the token inside the payload, a token on another op
  const d2 = fake.proposals.get(id2).digest;
  const noHash = changeFor(owner, key, 'connector.approve', { id: id2, digest: d2 });
  noHash.body.secret = PASTED;
  await assert.rejects(server.submit(device, noHash.body), (e) => e.status === 400);
  const noToken = changeFor(owner, key, 'connector.approve', { id: id2, digest: d2, secret: PASTED });
  delete noToken.body.secret;
  await assert.rejects(server.submit(device, noToken.body), (e) => e.status === 400);
  const inside = changeFor(owner, key, 'connector.approve', { id: id2, digest: d2 });
  const pl = JSON.parse(inside.body.payload);
  pl.args.secret = PASTED;
  inside.body.payload = JSON.stringify(pl);
  inside.body.sig = key.sign(inside.body.payload);
  await assert.rejects(server.submit(device, inside.body), (e) => e.status === 400);
  const other = changeFor(owner, key, 'connector.delete', { id: 'my-weather', data: 'keep' });
  other.body.secret = PASTED;
  await assert.rejects(server.submit(device, other.body), (e) => e.status === 400);
  assert.equal(fake.calls.length, before, 'nothing reached the connector');
  assert.ok(!JSON.stringify({ logs, notes }).includes(PASTED));
});

test('a restart loses what was held: the panel\'s ok is answered as lost, and nothing is applied', async () => {
  const t = await setup();
  const { fake, key, owner, logs, notes } = t;
  const id = (await propose(t.botCall)).json().id;
  const args = { id, digest: fake.proposals.get(id).digest, secret: PASTED };
  const device = { id: owner.deviceId, name: 'Pixel 9' };
  const first = panelServer(key, 'ok', { fake, client: t.connectors.client, notes, logs });
  const real = first.panel.call.bind(first.panel);
  first.panel.call = async (p, o) => (/requests\/[a-f0-9]+$/.test(p) && !o?.body ? { status: 200, json: { id: 'x', state: 'waiting' } } : real(p, o));
  const c = changeFor(owner, key, 'connector.approve', args);
  assert.equal((await first.submit(device, c.body)).state, 'waiting');
  // the gateway restarts: a new Secrets over the same panel holds nothing
  const second = new Secrets({ panel: { enabled: true, call: real }, applyConnector: () => assert.fail('must not apply'), log: () => {} });
  const out = await second.state(c.id);
  assert.equal(out.ok, false);
  assert.equal(out.code, 'lost');
  assert.equal(fake.installed.size, 0);
  // held over ten minutes: the same
  let now = Date.now();
  const slow = new Secrets({ panel: { enabled: true, call: real }, now: () => now, waitMs: 0, applyConnector: () => assert.fail('must not apply'), log: () => {} });
  const c2 = changeFor(owner, key, 'connector.approve', { id, digest: args.digest, secret: PASTED });
  slow.panel = { enabled: true, call: async (p, o) => (!o?.body && /requests\//.test(p) ? { status: 200, json: { id: 'x', state: 'waiting' } } : real(p, o)) };
  await slow.submit(device, c2.body);
  now += 11 * 60_000;
  slow.panel = { enabled: true, call: real };
  assert.equal((await slow.state(c2.id)).code, 'lost');
  assert.equal(slow.held.size, 0);
});

test('log lines never carry the OAuth callback\'s state or code', async () => {
  const { Writable } = await import('node:stream');
  const lines = [];
  const stream = new Writable({ write (chunk, _e, cb) { lines.push(String(chunk)); cb(); } });
  const config = loadConfig({ SUSLIK_PACE_MS: '0', SUSLIK_SECRET_KEY: crypto.randomBytes(32).toString('hex') });
  const db = openDb(':memory:');
  const store = new Store(db);
  const auth = new Auth({ db, config });
  const bridge = new Bridge({ store, oc: new FakeOpenClaw(), config });
  const app = buildServer({ config, auth, bridge, store, log: { level: 'info', stream } });
  for (const kind of ['oauth', 'google']) {
    await app.inject({ url: `/api/v1/connect/${kind}/callback?state=STATE-STATE-STATE-1&code=CODE-SECRET-9` });
  }
  const text = lines.join('');
  assert.match(text, /\/api\/v1\/connect\/oauth\/callback/, 'the request is logged');
  assert.ok(!text.includes('CODE-SECRET-9') && !text.includes('STATE-STATE-STATE-1'));
});

test('limits: the public callback answers 429, the assistant may send ten proposals an hour, a refused Inbox item takes the proposal back', async () => {
  const t = await setup();
  let last;
  for (let i = 0; i < 40; i++) last = await t.app.inject({ url: '/api/v1/connect/oauth/callback?state=good-state-good-state&code=abc' });
  assert.equal(last.statusCode, 429);
  assert.ok(last.headers['retry-after']);
  assert.match(last.body, /<html/);
  const u = await setup();
  u.inbox.limits = { minute: 100, hour: 100 };
  let r;
  for (let i = 0; i < 10; i++) r = await propose(u.botCall);
  assert.equal(r.statusCode, 200, r.body);
  r = await propose(u.botCall);
  assert.equal(r.statusCode, 429);
  assert.equal(u.fake.calls.filter((c) => c.path === '/v1/connectors/proposals' && c.method === 'POST').length, 10);
  // the Inbox refuses (too many notifications): the proposal is rejected, not left waiting unseen
  const v = await setup();
  v.inbox.limits = { minute: 0, hour: 0 };
  const before = v.fake.proposals.size;
  r = await propose(v.botCall);
  assert.notEqual(r.statusCode, 200);
  assert.equal(v.fake.proposals.size, before, 'taken back');
});
