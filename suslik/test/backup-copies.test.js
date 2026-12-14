// SPDX-License-Identifier: AGPL-3.0-only

// The copies of the backup, the owner's own add-ons, on the gateway (src/connect.js copies, the
// signed backup.copy.* in src/secrets.js and connectorOp; src/extensions.js shapeCopy), against a fake of the connector
// service (scripts/copies_page.py; tests/test_backup_copies.py checks the real one). Guards: turning a copy on, pausing
// and removing one that was on go only through a signed change naming exactly that copy (and for on, what he saw); the
// assistant's route can only make one; a redirect address or token is in no log line or notification. All invented.
import { test } from 'node:test';
import assert from 'node:assert/strict';
import crypto from 'node:crypto';
import fs from 'node:fs';
import os from 'node:os';
import path from 'node:path';
import { openDb, Store } from '../src/db.js';
import { Auth, totpAt } from '../src/auth.js';
import { Bridge } from '../src/bridge.js';
import { buildServer } from '../src/server.js';
import { loadConfig } from './test-config.js';
import { Secrets } from '../src/secrets.js';
import { Connect, ConnectClient, LocalPanel, connectorOp, connectorInstruction } from '../src/connect.js';
import { shapeOverview, shapeCopy } from '../src/extensions.js';
import { FakeOpenClaw } from './fake-openclaw.js';

const SECRET = Buffer.from('12345678901234567890');
const TOKEN = 'c'.repeat(64);
const CODE = 'invented-oauth-code-77';
const STATE = 'Invented_State-1234';
const REDIRECT = `http://localhost:53682/?state=${STATE}&code=${CODE}`;

class DeviceKey {
  constructor () {
    const { publicKey, privateKey } = crypto.generateKeyPairSync('ec', { namedCurve: 'prime256v1' });
    this.priv = privateKey;
    this.pub = publicKey.export({ type: 'spki', format: 'der' }).toString('base64');
  }

  sign (text) { return crypto.sign('sha256', Buffer.from(text, 'utf8'), { key: this.priv, dsaEncoding: 'der' }).toString('base64'); }
}

function changeFor (who, key, op, args = {}, secret) {
  const id = crypto.randomBytes(10).toString('hex');
  const payload = JSON.stringify({ id, op, args, ts: Date.now(), nonce: crypto.randomBytes(16).toString('base64url'), device: who.deviceId });
  return { id, body: { payload, key: key.pub, sig: key.sign(payload), ...(secret !== undefined ? { secret } : {}) } };
}

/** The connector service's copies routes, in memory. */
function fakeConnector () {
  const calls = [];
  const copy = (over = {}) => ({
    id: 'my-copy-dropbox', kind: 'dropbox', title: 'Dropbox', label: 'Second copy: Dropbox', place: 'Dropbox ▸ Suslik backup copy',
    account: null, madeBy: 'app', state: 'needs_signin', detail: 'Not on yet: sign in to Dropbox, then turn it on.',
    lastRun: null, lastOk: null, running: null, copyNowAfter: null, signin: { login: null }, head: null,
    grant: 'Dropbox will ask you to allow rclone.', actions: ['signin', 'remove'], signed: [], ...over,
  });
  const json = (status, body) => new Response(JSON.stringify(body), { status, headers: { 'content-type': 'application/json' } });
  const fetchImpl = async (url, opts = {}) => {
    const p = new URL(url).pathname;
    const body = opts.body ? JSON.parse(opts.body) : {};
    calls.push({ method: opts.method, p, body });
    if (p === '/v1/backup/copies' && opts.method === 'POST') return json(200, copy({ madeBy: body.by }));
    if (p === '/v1/backup/copies' && opts.method === 'GET') return json(200, { copies: [copy({ account: 'jane.doe@example.org', state: 'on' })] });
    if (p === '/v1/backup/copies/my-copy-dropbox/signin') {
      return json(200, copy({ state: 'signing_in', signin: { login: { kind: 'oauth2', state: 'open_url', detail: 'Allow it.', url: `https://www.dropbox.com/oauth2/authorize?state=${STATE}`, catch: ['http://localhost:53682/', 'http://127.0.0.1:53682/', 'http://evil.example/'], input: { name: 'redirect', label: 'The address', secret: true } } } }));
    }
    if (p === '/v1/backup/copies/my-copy-dropbox/signin/input') return json(200, copy({ state: 'checking' }));
    if (p === '/v1/backup/copies/my-copy-dropbox/signed/on') return json(200, { message: 'Dropbox is on. The first copy starts now.' });
    if (p === '/v1/backup/copies/my-copy-dropbox/signed/pause') return json(200, { message: 'Paused.' });
    if (p === '/v1/backup/copies/my-copy-dropbox/signed/delete') return json(200, { message: 'Removed.' });
    if (p === '/v1/backup/copies/my-copy-dropbox' && opts.method === 'DELETE') return json(400, { error: 'Removing a copy that was on is a signed change.', code: 'signed_required' });
    if (p === '/v1/backup/copies/my-copy-dropbox/now') return json(202, { started: true, since: 1764900000 });
    return json(404, { error: 'not found', code: 'not_found' });
  };
  return { fetchImpl, calls };
}

async function setup (opts = {}) {
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), 'suslik-backup-page-'));
  const tokenFile = path.join(dir, 'connect.token');
  fs.writeFileSync(tokenFile, TOKEN + '\n');
  const fake = fakeConnector(opts);
  const client = new ConnectClient({ url: 'http://suslik-connect:8001', tokenFile, fetchImpl: fake.fetchImpl });
  const notes = [];
  const logs = [];
  const notify = async (userId, body) => { notes.push(body); };
  const connect = new Connect({ client, notify, log: (l) => logs.push(l) });
  const config = loadConfig({ SUSLIK_PACE_MS: '0', SUSLIK_SECRET_KEY: crypto.randomBytes(32).toString('hex') });
  const db = openDb(':memory:');
  const store = new Store(db);
  // One instant for the whole setup: the codes below and the server's check of them read the same clock. Read from the
  // wall clock at each use, a 30 s step could pass between taking the first code and its sign-in on a busy CI box, and
  // the server's window (its step and one either side) had moved past it: 401, "Wrong password or code" (main, 14 Dec,
  // run 49265603346, at load 180).
  const now = Date.now();
  const auth = new Auth({ db, config, clock: () => now });
  auth.setPassword('owner password 123');
  auth.setTotpSecret(SECRET);
  const panel = new LocalPanel({ client, auth, dataDir: dir, log: (l) => logs.push(l) });
  const secrets = new Secrets({ panel, waitMs: 50, pollMs: 5, sleep: async () => {}, notify, log: (l) => logs.push(l), forget: () => 'x', applyConnector: (op, args) => connectorOp(client, op, args) });
  const bridge = new Bridge({ store, oc: new FakeOpenClaw(), config });
  const app = buildServer({ config, auth, bridge, store, secrets, connect, requestLog: (line) => logs.push(line) });
  let code = Math.floor(now / 30_000) - 2;   // three uses, each its own code within the window: step - 1, step, step + 1
  const login = async (deviceName) => {
    code += 1;          // each sign-in spends its own authenticator code
    const r = await app.inject({ method: 'POST', url: '/api/v1/auth/login', payload: { password: 'owner password 123', totp: totpAt(SECRET, code), deviceName } });
    assert.equal(r.statusCode, 200, r.body);
    const token = r.json().token;
    return { authorization: `Bearer ${token}`, deviceId: auth.authenticate(token).id };
  };
  const phone = await login('Pixel 9');
  const laptop = await login('MacBook');
  // The frozen clock lets no other code in: one outside its window and the one just spent are refused.
  for (const stale of [Math.floor(now / 30_000) + 3, code]) {   // ahead of the window, so only the window refuses it
    const r = await app.inject({ method: 'POST', url: '/api/v1/auth/login', payload: { password: 'owner password 123', totp: totpAt(SECRET, stale), deviceName: 'X' } });
    assert.equal(r.statusCode, 401, `code of step ${stale} refused`);
  }
  const call = (method, u, payload, who = phone, headers = {}) => app.inject({ method, url: u, headers: { authorization: who.authorization, ...headers }, ...(payload !== undefined ? { payload } : {}) });
  const key = new DeviceKey();
  code += 1;
  const enrol = await call('POST', '/api/v1/secrets/changes', changeFor(phone, key, 'device.enroll', { name: 'Pixel 9', code: totpAt(SECRET, code) }).body);
  assert.equal(enrol.json().ok, true, enrol.body);
  return { app, phone, laptop, key, fake, notes, logs, call, dir, secrets, db };
}

const everywhere = (t) => [JSON.stringify(t.notes), t.logs.join('\n'), fs.readdirSync(t.dir).map((f) => fs.readFileSync(path.join(t.dir, f), 'utf8')).join('\n')].join('\n');

test('a copy is signed in to and its redirect passed on once, in the copy\'s shape', async () => {
  const t = await setup();
  let r = await t.call('POST', '/api/v1/connect/backup/copies', { kind: 'dropbox' });
  assert.equal(r.statusCode, 404, 'a copy is added as an add-on, through a proposal');
  r = await t.call('POST', '/api/v1/connect/backup/copies/my-copy-dropbox/signin', {});
  const login = r.json().signin.login;
  assert.deepEqual(login.catch, ['http://localhost:53682/', 'http://127.0.0.1:53682/'], 'only rclone\'s own addresses');
  r = await t.call('POST', '/api/v1/connect/backup/copies/my-copy-dropbox/signin/input', { values: { redirect: REDIRECT } });
  assert.equal(r.json().state, 'checking');
  assert.deepEqual(t.fake.calls.at(-1).body, { values: { redirect: REDIRECT } });
  for (const bad of [{ values: { redirect: 5 } }, { values: { redirect: REDIRECT, more: 'x' } }, {}]) {
    r = await t.call('POST', '/api/v1/connect/backup/copies/my-copy-dropbox/signin/input', bad);
    assert.equal(r.statusCode, 400);
  }
  r = await t.call('POST', '/api/v1/connect/backup/copies/..%2Fx/signin', {});
  assert.equal(r.statusCode, 404);
  assert.ok(!everywhere(t).includes(CODE), 'the code is in no log line or notification');
});

test('no unsigned route turns a copy on, pauses it or removes one that was on', async () => {
  const t = await setup();
  for (const [m, u, b] of [['PUT', '/api/v1/connect/backup/copies/my-copy-dropbox', { on: false }],
    ['PUT', '/api/v1/connect/backup/copies/my-copy-dropbox', { paused: true }],
    ['PUT', '/api/v1/connect/backup/copies/my-copy-dropbox', { on: true, folder: 'x' }],
    ['POST', '/api/v1/connect/backup/copies/my-copy-dropbox/signed/on', { head: 'a'.repeat(12) }],
    ['POST', '/api/v1/connect/backup/copies/my-copy-dropbox/on', {}]]) {
    const r = await t.call(m, u, b);
    assert.ok([400, 404].includes(r.statusCode), `${m} ${u} ${r.statusCode}`);
  }
  assert.ok(!t.fake.calls.some((c) => c.p.includes('/signed/')), 'the signed routes were never called');
  const r = await t.call('DELETE', '/api/v1/connect/backup/copies/my-copy-dropbox');
  assert.equal(r.statusCode, 404, 'a copy is removed as an add-on (connector.delete)');
});

test('the signed changes reach the connector only signed, naming exactly what he saw', async () => {
  const t = await setup();
  let c = changeFor(t.phone, t.key, 'backup.copy.on', { id: 'my-copy-dropbox', head: 'abcdef012345' });
  let r = await t.call('POST', '/api/v1/secrets/changes', c.body);
  assert.equal(r.json().ok, true, r.body);
  assert.equal(r.json().message, 'Dropbox is on. The first copy starts now.');
  assert.deepEqual(t.fake.calls.at(-1), { method: 'POST', p: '/v1/backup/copies/my-copy-dropbox/signed/on', body: { head: 'abcdef012345' } });
  c = changeFor(t.phone, t.key, 'backup.copy.pause', { id: 'my-copy-dropbox' });
  r = await t.call('POST', '/api/v1/secrets/changes', c.body);
  assert.equal(r.json().ok, true, r.body);
  assert.deepEqual(t.fake.calls.at(-1), { method: 'POST', p: '/v1/backup/copies/my-copy-dropbox/signed/pause', body: {} });
  c = changeFor(t.phone, t.key, 'backup.copy.delete', { id: 'my-copy-dropbox' });
  r = await t.call('POST', '/api/v1/secrets/changes', c.body);
  assert.notEqual(r.json().ok, true, 'removing is the add-on\'s connector.delete');
  const before = t.fake.calls.length;
  for (const args of [{ id: 'my-copy-dropbox' }, { id: 'my-copy-dropbox', head: 'ABCDEF012345' }, { id: '../x', head: 'abcdef012345' },
    { id: 'my-copy-dropbox', head: 'abcdef012345', extra: 1 }]) {
    c = changeFor(t.phone, t.key, 'backup.copy.on', args);
    r = await t.call('POST', '/api/v1/secrets/changes', c.body);
    assert.notEqual(r.json().ok, true, JSON.stringify(args));
  }
  assert.equal(t.fake.calls.length, before, 'a malformed change reaches nothing');
});

test('the host\'s instruction and this server\'s agree for the copies (selfadmin/connectapi.py)', () => {
  assert.deepEqual(connectorInstruction('backup.copy.on', { id: 'my-copy-drive-2', head: '0123456789ab' }), { op: 'backup.copy.on', id: 'my-copy-drive-2', head: '0123456789ab' });
  assert.throws(() => connectorInstruction('backup.copy.on', { id: 'my-copy-drive' }));
  assert.throws(() => connectorInstruction('backup.copy.on', { id: 'my-copy-drive-1', head: '0123456789ab' }));
});

test('a copy\'s shape drops what is not in it, and a sign-in address that is not the provider\'s', () => {
  const base = { id: 'my-copy-dropbox', kind: 'dropbox', title: 'Dropbox', state: 'signing_in', actions: ['signin', 'remove', 'hack'], signed: ['remove', 'on'], error: 'rclone /secret' };
  const good = shapeCopy({ ...base, signin: { login: { state: 'open_url', url: `https://www.dropbox.com/oauth2/authorize?state=${STATE}`, catch: ['http://localhost:53682/', 'http://x/'], input: { label: 'L' } } } });
  assert.deepEqual(good.actions, ['signin', 'remove']);
  assert.deepEqual(good.signed, ['remove'], 'only actions it has');
  assert.deepEqual(good.signin.login.catch, ['http://localhost:53682/']);
  assert.ok(!JSON.stringify(good).includes('rclone /secret'));
  for (const url of ['http://www.dropbox.com/oauth2/authorize', 'https://evil.example/oauth2/authorize', 'javascript:alert(1)']) {
    assert.equal(shapeCopy({ ...base, signin: { login: { state: 'open_url', url } } }).signin.login, null, url);
  }
  assert.equal(shapeCopy({ ...base, id: 'dropbox' }), null);
  assert.equal(shapeCopy({ ...base, state: 'weird' }).state, 'failed');
  const ov = shapeOverview({ backup: { keyExported: false, offServer: true, copies: [base, { id: 'x' }], canAddCopy: true, copyKinds: [{ kind: 'dropbox', title: 'Dropbox' }, { kind: 's3', title: 'S3' }] } }).backup;
  assert.equal(ov.copies.length, 1);
  assert.deepEqual(ov.copyKinds, [{ kind: 'dropbox', title: 'Dropbox' }]);
  assert.equal(shapeOverview({ backup: { keyExported: false, offServer: true } }).backup.copies, undefined, 'an older connector: none offered');
});
