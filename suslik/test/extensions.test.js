// SPDX-License-Identifier: AGPL-3.0-only

// The /api/v1/connect/ext family and the fields GET /api/v1/connect gains (src/extensions.js; the one extension
// standard §6), against a fake of the connector service's /v1/ext routes (tests/test_extension_api.py checks the real
// one). Guards: owner only on every route; off without a connector; the overview's new fields only when the connector
// sent them (an older connector: the answer is as before); every extension shaped to
// tests/fixtures/extensions/api/extension.schema.json (the file the apps copy), so a field the connector adds does not
// reach the apps; each route relayed with only what it takes; a value never logged.
import { test } from 'node:test';
import assert from 'node:assert/strict';
import crypto from 'node:crypto';
import fs from 'node:fs';
import os from 'node:os';
import path from 'node:path';
import { fileURLToPath } from 'node:url';
import { openDb, Store } from '../src/db.js';
import { Auth, totpAt, base32Decode } from '../src/auth.js';
import { Bridge } from '../src/bridge.js';
import { buildServer } from '../src/server.js';
import { loadConfig } from './test-config.js';
import { Connect, ConnectClient } from '../src/connect.js';
import { Connectors } from '../src/connectors.js';
import { shapeExtension, shapeOverview, EXTENSION_ROUTES } from '../src/extensions.js';
import { FakeOpenClaw } from './fake-openclaw.js';

const HERE = path.dirname(fileURLToPath(import.meta.url));
const SHAPE = JSON.parse(fs.readFileSync(path.join(HERE, '..', '..', 'tests', 'fixtures', 'extensions', 'api', 'extension.schema.json'), 'utf8'));
const LOGINS = JSON.parse(fs.readFileSync(path.join(HERE, '..', '..', 'tests', 'fixtures', 'extensions', 'api', 'logins.json'), 'utf8'));
const SECRET = Buffer.from('12345678901234567890');
const step = () => Math.floor(Date.now() / 30_000);
const TOKEN = 'c'.repeat(64);
const PASTED = 'xoxp-PASTEDTOKEN-1234567890-abcdefgh';
const PASSWORD = 'hunter2-PASTEDPASSWORD';
const CALLBACK = 'https://bot.example.com/api/v1/connect/oauth/callback';

/** The subset of JSON Schema the shape fixture uses: type, enum, pattern, minimum, required, properties,
 * additionalProperties false, items, anyOf, $ref to # and #/$defs; a type may be a list. */
function problems (value, schema, where = '$') {
  if (schema.$ref) return problems(value, schema.$ref === '#' ? SHAPE : SHAPE.$defs[schema.$ref.split('/').pop()], where);
  if (schema.anyOf) {
    const found = schema.anyOf.map((s) => problems(value, s, where));
    return found.some((f) => !f.length) ? [] : found.sort((a, b) => a.length - b.length)[0];
  }
  const is = { object: (v) => v && typeof v === 'object' && !Array.isArray(v), array: Array.isArray, string: (v) => typeof v === 'string',
    boolean: (v) => typeof v === 'boolean', null: (v) => v === null, integer: Number.isInteger };
  if (schema.type && ![schema.type].flat().some((t) => is[t](value))) return [`${where}: ${JSON.stringify(value)} is not ${schema.type}`];
  const out = [];
  if (schema.enum && !schema.enum.includes(value)) out.push(`${where}: ${value} is not one of ${schema.enum}`);
  if (schema.pattern && !new RegExp(schema.pattern).test(value)) out.push(`${where}: ${value} does not match ${schema.pattern}`);
  if (schema.minimum !== undefined && value !== null && value < schema.minimum) out.push(`${where}: ${value} < ${schema.minimum}`);
  if (schema.type === 'object') {
    for (const k of schema.required || []) if (!(k in value)) out.push(`${where}: ${k} is missing`);
    for (const [k, v] of Object.entries(value)) {
      if (schema.properties?.[k]) out.push(...problems(v, schema.properties[k], `${where}.${k}`));
      else if (schema.additionalProperties === false) out.push(`${where}: ${k} is not in the shape`);
    }
  }
  if (schema.type === 'array') value.forEach((v, i) => out.push(...problems(v, schema.items, `${where}[${i}]`)));
  return out;
}
const assertShape = (value, schema = SHAPE) => assert.deepEqual(problems(value, schema), []);

/** An extension as the connector service answers it, plus fields that must not reach the apps. */
function sample (over = {}) {
  return {
    id: 'chatapp', title: 'Chat app account', blurb: 'Your chats, backed up daily.', icon: { sf: 'paperplane', material: 'send' },
    source: 'builtin', account: null, order: 5, facets: ['runs', 'memory', 'backup'], state: 'connected', detail: 'Last copy 12:04',
    on: true, needs: [{ key: 'CHAT_API_ID', label: 'Chat app id' }],
    signin: { ways: [{ kind: 'device-link', label: 'Link Suslik as a device', steps: ['Scan the code.'], fields: [] }], login: null },
    accounts: [{ label: 'personal', name: 'Ann Example' }],
    stores: [{ what: 'Chat app session', sealed: true }, { what: 'Your chat history', sealed: false }],
    runs: [{ id: 'backup', role: 'copy', lastRun: { at: 1764331440, ok: true }, next: 1764417600 }],
    memory: { source: 'chatapp', on: true, episodes: 41210, ready: 0 },
    backup: { on: true, schedule: 'daily', last: { at: 1764303000, ok: true }, destinations: [] },
    settings: [{ key: 'CHAT_EXPORT_SELF_ID', label: 'Your chat app user id', type: 'digits', value: '4242' }],
    actions: ['off', 'copy-now'],
    place: 'catalog', image: 'chat-backup', path: '/home/example/state', secret: 'leak',      // never passed on
    ...over,
  };
}

function overviewOf () {
  return {
    extensions: [sample(), sample({ id: 'my-steps', source: 'custom', facets: ['fetch', 'memory'], runs: [], backup: null, settings: [], actions: ['off'] })],
    accounts: [{ id: 'mailco', title: 'Mail Co', state: 'off', accounts: [], extensions: [], tokens: 'leak' }],
    destinations: [{ id: 'disk', title: "This server's disk", blurb: 'Backups on this disk.', icon: null, state: 'off', fields: [] }],
    backup: { keyExported: false, offServer: true, last: null, path: '/var/lib/example' },
  };
}

const QUEUED = { state: 'queued', since: 1764331000, at: null, result: null, reason: null };
const CHECKED = { state: 'done', since: 1764331000, at: 1764331002, result: { count: 2, unit: 'address' }, reason: null };

/** The connector's HTTP side, answering like scripts/connector.py. */
function fakeConnector ({ withExtensions = true } = {}) {
  const calls = [];
  const json = (status, body) => new Response(JSON.stringify(body), { status, headers: { 'content-type': 'application/json' } });
  const fetchImpl = async (url, opts = {}) => {
    const p = new URL(url).pathname;
    const body = opts.body ? JSON.parse(opts.body) : undefined;
    calls.push({ method: opts.method, path: p, body });
    if (opts.headers?.authorization !== `Bearer ${TOKEN}`) return json(401, { error: 'unauthorized', code: 'unauthorized' });
    if (p === '/v1/state') {
      return json(200, { keys: {}, catalog: [], modules: [], busy: null, switched: {}, logins: {}, google: { accounts: [] },
        whatsapp: {}, telegram: {}, bot: {}, tailnet: {}, ...(withExtensions ? overviewOf() : {}) });
    }
    const m = p.match(/^\/v1\/ext\/([a-z][a-z0-9-]*)(\/.*)?$/);
    if (!m) return json(404, { error: 'not found', code: 'not_found' });
    const [, id, rest = ''] = m;
    if (id === 'nope') return json(404, { error: 'No such extension', code: 'unknown' });
    if (rest === '/signin' && body?.way === 'device-link') return json(501, { error: 'Linking as a device is not built yet', code: 'not_enabled' });
    if (id === 'files' && opts.method === 'GET') return json(200, sample({ id, signin: { ways: [{ kind: 'oauth2', client: 'rclone', label: 'Sign in', steps: [], fields: [] }], login: null } }));
    if (id === 'files' && rest === '/signin') {
      return json(200, sample({ id, state: 'connecting', signin: { ways: [], login: { kind: 'oauth2', state: 'open_url', detail: 'Allow it', fields: [], url: 'https://www.dropbox.com/oauth2/authorize?state=x',
        catch: ['http://localhost:53682/', 'https://evil.example/'], input: { name: 'redirect', label: 'The address', secret: true } } } }));
    }
    if (rest === '/signin' && opts.method === 'GET' && id === 'linker') return json(200, { ways: [], login: { ...LOGINS.valid[2], secret: 'leak' } });
    if (rest === '/signin' && opts.method === 'GET') return json(200, { ways: sample().signin.ways, login: { kind: 'form', state: 'input', detail: 'Enter the code', fields: [], secret: 'leak' } });
    if (rest.startsWith('/run/')) return json(200, { ok: true, job: 'telegram-backup', path: '/home/example', ...QUEUED });
    if (rest.startsWith('/signin/setup/')) return json(200, { ...CHECKED, path: '/home/example' });
    return json(200, { ...sample({ id }), ...(rest === '' && opts.method === 'GET' ? { summary: { fetches: [], domains: [], every: '', stores: [], needs: [], script: null } } : {}) });
  };
  return { fetchImpl, calls };
}

async function setup ({ url = 'http://suslik-connect:8001', withExtensions = true, callback = CALLBACK } = {}) {
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), 'suslik-extensions-'));
  const tokenFile = path.join(dir, 'connect.token');
  fs.writeFileSync(tokenFile, TOKEN + '\n');
  const fake = fakeConnector({ withExtensions });
  const client = new ConnectClient({ url, tokenFile, fetchImpl: fake.fetchImpl });
  const logs = [];
  const connect = new Connect({ client, log: (l) => logs.push(l) });
  const connectors = new Connectors({ client, callback, dataDir: dir, log: (l) => logs.push(l) });
  const config = loadConfig({ SUSLIK_PACE_MS: '0', SUSLIK_SECRET_KEY: crypto.randomBytes(32).toString('hex') });
  const db = openDb(':memory:');
  const store = new Store(db);
  const auth = new Auth({ db, config });
  auth.setPassword('owner password 123');
  auth.setTotpSecret(SECRET);
  const bridge = new Bridge({ store, oc: new FakeOpenClaw(), config });
  const app = buildServer({ config, auth, bridge, store, connect, connectors, requestLog: (line) => logs.push(line) });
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
  return { app, owner, tester, fake, logs, call };
}

const ROUTES = [
  ['GET', '/api/v1/connect/ext/chatapp'], ['PUT', '/api/v1/connect/ext/chatapp', { on: false }],
  ['POST', '/api/v1/connect/ext/chatapp/signin', { way: 'token', values: { token: PASTED } }], ['GET', '/api/v1/connect/ext/chatapp/signin'],
  ['DELETE', '/api/v1/connect/ext/chatapp/signin'], ['POST', '/api/v1/connect/ext/chatapp/signin/input', { values: { code: '123456' } }],
  ['POST', '/api/v1/connect/ext/chatapp/signin/setup/client', {}], ['DELETE', '/api/v1/connect/ext/chatapp/accounts/personal'],
  ['POST', '/api/v1/connect/ext/chatapp/run/backup', {}],
];

test('every route is the owner\'s; off without a connector', async () => {
  assert.equal(EXTENSION_ROUTES.length, ROUTES.length, 'each route of extensions.js is checked here');
  const { app, call, tester, fake } = await setup();
  for (const [method, u, body] of ROUTES) {
    assert.equal((await app.inject({ method, url: u })).statusCode, 401, `${method} ${u} without a session`);
    const r = await call(method, u, body, tester);
    assert.equal(r.statusCode, 403, `${method} ${u}`);
    assert.equal(r.json().code, 'owner_only');
  }
  assert.equal(fake.calls.filter((c) => c.path.startsWith('/v1/ext')).length, 0, 'nothing reached the connector');
  const off = await setup({ url: '' });
  for (const [method, u, body] of ROUTES) {
    const r = await off.call(method, u, body);
    assert.equal(r.statusCode, 501, `${method} ${u}`);
    assert.equal(r.json().code, 'not_enabled');
  }
});

test('the overview gains the extensions only when the connector sends them', async () => {
  const old = await setup({ withExtensions: false });
  const before = (await old.call('GET', '/api/v1/connect')).json();
  for (const k of ['extensions', 'accounts', 'destinations', 'backup']) assert.equal(k in before, false, k);
  assert.ok(Array.isArray(before.connections) && 'busy' in before);
  const { call } = await setup();
  const r = await call('GET', '/api/v1/connect');
  assert.equal(r.statusCode, 200);
  const v = r.json();
  assert.deepEqual(Object.keys(v).filter((k) => !['connections', 'busy', 'more'].includes(k)).sort(), ['accounts', 'backup', 'destinations', 'extensions']);
  assert.deepEqual(v.connections, before.connections, 'the old fields stay as they are');
  assertShape({ extensions: v.extensions, accounts: v.accounts, destinations: v.destinations, backup: v.backup }, SHAPE.$defs.overview);
  assert.deepEqual(v.extensions.map((e) => e.id), ['chatapp', 'my-steps']);
  for (const leak of ['"place"', '"image"', '/home/example', '/var/lib', 'leak', '"tokens"']) assert.ok(!r.body.includes(leak), leak);
});

test('one extension is shaped to the fixture, with its summary', async () => {
  const { call } = await setup();
  const r = await call('GET', '/api/v1/connect/ext/chatapp');
  assert.equal(r.statusCode, 200);
  assertShape(r.json());
  assert.ok(r.json().summary);
  assert.equal(r.headers['cache-control'], 'private, no-cache', 'one extension is a cached read, as the overview');
  const s = await call('GET', '/api/v1/connect/ext/chatapp/signin');
  assert.equal(s.headers['cache-control'], 'no-store', 'a running sign-in is never kept');
  assert.equal(s.headers.etag, undefined);
  assert.equal(shapeExtension({ id: '../x' }), null);
  assert.equal(shapeExtension(sample({ state: 'weird' })).state, 'off', 'a state the schema does not have is not passed on');
  assert.deepEqual(shapeExtension(sample({ facets: ['runs', 'teleport'] })).facets, ['runs']);
  assertShape(shapeExtension(sample({ signin: { ways: [{ kind: 'oauth2', label: 'x', steps: [], fields: [] }], login: { kind: 'oauth2', state: 'open_url', detail: '', fields: [], url: 'http://plain.example' } } })));
});

test('a way passes on its keys, its owner client and its setup checks, and nothing else', () => {
  const ways = [
    { kind: 'keys', label: '', steps: ['Set it in Settings.'], fields: [], keys: ['FIREFLIES_API_KEY', 'bad key', 5], value: 'leak' },
    { kind: 'oauth2', label: 'Sign in with Mail Co', steps: [], fields: [], client: 'owner', checks: [{ name: 'client', label: 'The OAuth client' }, { name: 'redirects', label: 'Redirects' }, { name: 'Bad_Check', label: 'x' }, { name: 'apis', label: '' }, 'apis'] },
    { kind: 'oauth2', label: 'Sign in', steps: [], fields: [], client: 'anyone', checks: 'client' },
    { kind: 'token', label: 'Use a token', steps: [], fields: [], keys: ['A_KEY'], client: 'owner', checks: [{ name: 'client', label: 'C' }] },
  ];
  const out = shapeExtension(sample({ signin: { ways, login: null } }));
  assertShape(out);
  assert.deepEqual(out.signin.ways, [
    { kind: 'keys', label: '', steps: ['Set it in Settings.'], fields: [], keys: ['FIREFLIES_API_KEY'] },
    { kind: 'oauth2', label: 'Sign in with Mail Co', steps: [], fields: [], client: 'owner', checks: [{ name: 'client', label: 'The OAuth client' }, { name: 'redirects', label: 'Redirects' }] },
    { kind: 'oauth2', label: 'Sign in', steps: [], fields: [] },
    { kind: 'token', label: 'Use a token', steps: [], fields: [] },
  ], 'keys only on a keys way, client and checks only on an oauth2 way, each only when valid');
});

test('an embedded-web way passes on its page and its cookie, only when both are valid and only on that kind', () => {
  const web = { kind: 'embedded-web', label: 'Sign in', steps: [], fields: [], url: 'https://login.example.com/start', cookie: 'session_id' };
  const ways = [web, { ...web, url: 'http://login.example.com' }, { ...web, cookie: 'bad cookie' },
    { kind: 'token', label: 'Use a token', steps: [], fields: [], url: 'https://x.example.com/', cookie: 'sid' }];
  const out = shapeExtension(sample({ signin: { ways, login: null } }));
  assertShape(out);
  assert.deepEqual(out.signin.ways, [web,
    { kind: 'embedded-web', label: 'Sign in', steps: [], fields: [] },
    { kind: 'embedded-web', label: 'Sign in', steps: [], fields: [] },
    { kind: 'token', label: 'Use a token', steps: [], fields: [] }]);
});

test('the reads line and the https link are passed on when the connector sends them', () => {
  const out = shapeExtension(sample({ reads: 'Reads your notes.', link: { title: 'Open the app', url: 'https://example.com/app', extra: 1 } }));
  assertShape(out);
  assert.equal(out.reads, 'Reads your notes.');
  assert.deepEqual(out.link, { title: 'Open the app', url: 'https://example.com/app' });
  const none = shapeExtension(sample({ reads: '', link: { title: 'x', url: 'http://plain.example' } }));
  assert.ok(!('reads' in none) && !('link' in none), 'absent, not empty; an http link is dropped');
  assert.ok(!('reads' in shapeExtension(sample())) && !('link' in shapeExtension(sample())));
});

test('a sign-in\'s progress is passed on in the shape of each state: qr, input, done', async () => {
  const ext = (login) => shapeExtension(sample({ signin: { ways: [], login } }));
  for (const login of LOGINS.valid) {
    assertShape(login, SHAPE.$defs.login);
    assert.deepEqual(ext(login).signin.login, login, login.state);
  }
  for (const login of LOGINS.invalid) {
    assert.notDeepEqual(problems(login, SHAPE.$defs.login), [], JSON.stringify(login));
    const out = ext(login);
    assertShape(out);
    assert.notDeepEqual(out.signin.login, login);
  }
  const qr = (rows) => ext({ kind: 'device-link', state: 'qr', detail: '', fields: [], qr: { size: rows.length, rows } }).signin.login;
  assert.equal(qr(['101', '010']).qr, undefined, 'a QR that is not square is not passed on');
  assert.equal(qr(['10', '01']).qr.size, 2);
  const late = ext({ kind: 'device-link', state: 'done', detail: '', fields: [], qr: { size: 2, rows: ['10', '01'] }, link: 'chat://login?token=abcdefgh', input: { name: 'code', label: 'Code', secret: false } });
  assert.deepEqual(late.signin.login, { kind: 'device-link', state: 'done', detail: '', fields: [] }, 'qr and link belong to qr, input to input');
  const { call } = await setup();
  const r = await call('GET', '/api/v1/connect/ext/linker/signin');
  assert.equal(r.statusCode, 200);
  assert.deepEqual(r.json(), { ways: [], login: LOGINS.valid[2] });
});

test('each route goes to its connector route with only what it takes', async () => {
  const { call, fake, owner } = await setup();
  const relayed = async (method, u, body) => {
    const n = fake.calls.length;
    const r = await call(method, u, body);
    assert.equal(r.statusCode, 200, `${method} ${u}: ${r.body}`);
    return [r, fake.calls.slice(n).find((c) => c.path.startsWith('/v1/ext'))];
  };
  let [r, c] = await relayed('PUT', '/api/v1/connect/ext/chatapp', { on: false, digest: 'x' });
  assert.deepEqual([c.method, c.path, c.body], ['PUT', '/v1/ext/chatapp', { on: false }]);
  assertShape(r.json());
  [, c] = await relayed('PUT', '/api/v1/connect/ext/chatapp', { settings: { CHAT_EXPORT_SELF_ID: '42' } });
  assert.deepEqual(c.body, { settings: { CHAT_EXPORT_SELF_ID: '42' } });
  [, c] = await relayed('PUT', '/api/v1/connect/ext/chatapp', { memory: { on: true } });
  assert.deepEqual(c.body, { memory: { on: true } });
  [, c] = await relayed('POST', '/api/v1/connect/ext/oura/signin', { way: 'oauth2', label: 'home', values: { token: PASTED }, device: 'other', redirect: 'https://evil.example.net/' });
  assert.deepEqual([c.method, c.path], ['POST', '/v1/ext/oura/signin']);
  assert.deepEqual(c.body, { way: 'oauth2', label: 'home', values: { token: PASTED }, device: String(owner.deviceId), redirect: CALLBACK }, 'the device and the callback are this server\'s');
  [r, c] = await relayed('GET', '/api/v1/connect/ext/garmin/signin');
  assert.deepEqual(r.json(), { ways: sample().signin.ways, login: { kind: 'form', state: 'input', detail: 'Enter the code', fields: [] } });
  [, c] = await relayed('DELETE', '/api/v1/connect/ext/garmin/signin');
  assert.deepEqual([c.method, c.path], ['DELETE', '/v1/ext/garmin/signin']);
  [, c] = await relayed('POST', '/api/v1/connect/ext/garmin/signin/input', { values: { code: '123456' }, extra: 1 });
  assert.deepEqual(c.body, { values: { code: '123456' } });
  [r, c] = await relayed('POST', '/api/v1/connect/ext/mailco/signin/setup/redirects', {});
  assert.deepEqual([c.method, c.path, r.json()], ['POST', '/v1/ext/mailco/signin/setup/redirects', { ok: true, ...CHECKED }], 'the check\'s own answer, and nothing else of the connector\'s body');
  [, c] = await relayed('DELETE', '/api/v1/connect/ext/slack/accounts/work');
  assert.deepEqual([c.method, c.path], ['DELETE', '/v1/ext/slack/accounts/work']);
  [r, c] = await relayed('POST', '/api/v1/connect/ext/chatapp/run/backup', {});
  assert.deepEqual([c.method, c.path, r.json()], ['POST', '/v1/ext/chatapp/run/backup', { ok: true, ...QUEUED }]);
});

test('bad requests stop here; the connector\'s refusals come back as they are', async () => {
  const { call, fake } = await setup();
  const n = fake.calls.length;
  for (const [method, u, body] of [
    ['GET', '/api/v1/connect/ext/Bad_Id'], ['PUT', '/api/v1/connect/ext/chatapp', {}], ['PUT', '/api/v1/connect/ext/chatapp', { on: 'yes' }],
    ['PUT', '/api/v1/connect/ext/chatapp', { settings: { bad: 'x' } }], ['PUT', '/api/v1/connect/ext/chatapp', { on: false, memory: { on: true } }],
    ['POST', '/api/v1/connect/ext/Bad_Id/signin', { way: 'token' }], ['PUT', '/api/v1/connect/ext/chatapp', { settings: { KEY: 5 } }],
    ['POST', '/api/v1/connect/ext/chatapp/signin', { values: {} }], ['POST', '/api/v1/connect/ext/chatapp/signin', { way: 'token', values: { token: 5 } }],
    ['POST', '/api/v1/connect/ext/chatapp/signin/setup/Bad', {}], ['DELETE', '/api/v1/connect/ext/chatapp/accounts/Bad-Label'],
    ['POST', '/api/v1/connect/ext/chatapp/run/Bad_Run', {}],
  ]) {
    const r = await call(method, u, body);
    assert.ok([400, 404].includes(r.statusCode), `${method} ${u}: ${r.statusCode}`);
  }
  assert.equal(fake.calls.length, n, 'nothing reached the connector');
  let r = await call('POST', '/api/v1/connect/ext/chatapp/signin', { way: 'device-link' });
  assert.equal(r.statusCode, 501);
  assert.equal(r.json().code, 'not_enabled');
  r = await call('GET', '/api/v1/connect/ext/nope');
  assert.equal(r.statusCode, 404);
  assert.equal(r.json().code, 'unknown');
  const none = await setup({ callback: '' });
  r = await none.call('POST', '/api/v1/connect/ext/oura/signin', { way: 'oauth2' });
  assert.equal(r.json().code, 'no_callback');
});

test("a sign-in with rclone's client needs no public address: the device takes the answer, only at rclone's own address", async () => {
  const { call, fake } = await setup({ callback: '' });
  const r = await call('POST', '/api/v1/connect/ext/files/signin', { way: 'oauth2' });
  assert.equal(r.statusCode, 200, r.body);
  assertShape(r.json());
  assert.deepEqual(r.json().signin.login.catch, ['http://localhost:53682/']);
  assert.deepEqual(r.json().signin.login.input, { name: 'redirect', label: 'The address', secret: true });
  assert.deepEqual(fake.calls.at(-1).body, { way: 'oauth2' });
  assert.equal((await call('GET', '/api/v1/connect/ext/files')).json().signin.ways[0].client, 'rclone');
});

test('nothing logged holds a value', async () => {
  const { call, logs } = await setup();
  await call('POST', '/api/v1/connect/ext/slack/signin', { way: 'token', label: 'work', values: { token: PASTED } });
  await call('POST', '/api/v1/connect/ext/garmin/signin', { way: 'form', values: { email: 'ann@example.com', password: PASSWORD } });
  await call('POST', '/api/v1/connect/ext/garmin/signin/input', { values: { code: '987654' } });
  await call('PUT', '/api/v1/connect/ext/chatapp', { settings: { CHAT_EXPORT_SELF_ID: '555777' } });
  assert.ok(logs.some((l) => /extensions: slack sign-in/.test(l)), logs.join('\n'));
  await call('POST', '/api/v1/connect/ext/Bad_Id_' + 'x'.repeat(5) + '/signin', { way: 'token' });
  assert.ok(!logs.some((l) => l.startsWith('extensions:') && l.includes('Bad_Id_')), 'an id is checked before it is logged');
  for (const value of [PASTED, PASSWORD, '987654', '555777', 'ann@example.com']) assert.ok(!logs.join('\n').includes(value), value);
});

test('the backup summary passes on the proof, and an older connector never reads as "no problem"', () => {
  const old = shapeOverview({ backup: { keyExported: false, offServer: true, last: null } }).backup;
  assert.equal(old.problem, 'unknown');
  assert.deepEqual(old.vaultKey, { state: 'unknown', lostAt: null, inBackup: null, exported: false });
  assert.equal(old.verified, null);
  assertShape(old, SHAPE.$defs.backupOverview);
  const now = shapeOverview({ backup: {
    keyExported: false, offServer: true, last: { at: 5, ok: true }, problem: null,
    verified: { at: 1764471600, snapshotAt: '2026-11-30T03:00:00Z', snapshotId: 'ab12', repository: 'leak' },
    vaultKey: { state: 'lost', lostAt: 1764400000, inBackup: false, exported: true, previous: 'leak' },
  } }).backup;
  assert.deepEqual(now.verified, { at: 1764471600, snapshotAt: '2026-11-30T03:00:00Z' });
  assert.deepEqual([now.problem, now.vaultKey], [null, { state: 'lost', lostAt: 1764400000, inBackup: false, exported: true }]);
  assertShape(now, SHAPE.$defs.backupOverview);
  const odd = shapeOverview({ backup: { problem: 'all good', vaultKey: { state: 'fine', inBackup: 'yes' }, verified: { at: '1' } } }).backup;
  assert.deepEqual([odd.problem, odd.vaultKey.state, odd.vaultKey.inBackup, odd.verified], ['unknown', 'unknown', null, null]);
});

test('every way a run ends keeps the shape the apps copy (lastRun: done, partial, skipped, failed, an older server\'s)', () => {
  const T = 1796000000;
  for (const lastRun of [
    { at: T, ok: true, state: 'done', reason: null, result: { count: 7, unit: 'chat' } },
    { at: T, ok: true, state: 'done', reason: null, result: null },
    { at: T, ok: false, state: 'partial', reason: 'One feed did not answer.', result: { count: 2, unit: 'item' } },
    { at: T, ok: true, state: 'skipped', reason: 'The backup is paused: resume it first.', result: null },
    { at: T, ok: false, state: 'failed', reason: 'It stopped with an error.', result: null },
    { at: T, ok: true },
  ]) {
    const got = shapeExtension({ id: 'chatapp', runs: [{ id: 'backup', role: 'copy', lastRun, now: null, next: null }] }).runs[0].lastRun;
    assertShape(got, SHAPE.$defs.lastRun);
  }
});
