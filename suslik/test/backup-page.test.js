// SPDX-License-Identifier: AGPL-3.0-only

// The Backups page's gateway side: Back up now (src/connect.js), the backup key's two signed changes (src/secrets.js,
// src/connect.js connectorOp / LocalPanel) and the rule that an export's answer is never kept (src/idempotency.js),
// against a fake of the connector service (scripts/backup_page.py; tests/test_backup_page.py checks the real one).
// Guards: the key reaches only the device that signed, once; it is in no log line, notification, kept answer, settled
// answer or error; the typed groups never go into the signed payload. Every key here is invented.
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
import { Connect, ConnectClient, LocalPanel, connectorOp } from '../src/connect.js';
import { shapeOverview } from '../src/extensions.js';
import { FakeOpenClaw } from './fake-openclaw.js';

const SECRET = Buffer.from('12345678901234567890');
const TOKEN = 'c'.repeat(64);
const KEY = 'Inv3nted-BackupKey-' + 'q7'.repeat(20) + '-end';
const GROUPS = KEY.match(/.{1,8}/g);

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

/** The connector service's backup routes, in memory: one look per signed id, the groups checked. */
function fakeConnector ({ exportError = null } = {}) {
  const calls = [];
  const spent = new Set();
  let running = false;
  let lastStart = 0;
  const json = (status, body) => new Response(JSON.stringify(body), { status, headers: { 'content-type': 'application/json' } });
  const fetchImpl = async (url, opts = {}) => {
    const p = new URL(url).pathname;
    const body = opts.body ? JSON.parse(opts.body) : {};
    calls.push({ method: opts.method, p, body });
    if (p === '/v1/backup/key/export') {
      if (exportError) return json(exportError.status, exportError.body);
      if (spent.has(body.request)) return json(409, { error: 'This request was used already. Confirm a new one.', code: 'replayed' });
      spent.add(body.request);
      return json(200, { key: KEY, groups: GROUPS });
    }
    if (p === '/v1/backup/key/confirm') {
      const typed = JSON.parse(body.typed);
      const ok = Object.keys(typed).length === 3 && Object.entries(typed).every(([n, g]) => GROUPS[Number(n) - 1] === g);
      return ok ? json(200, { confirmed: true, at: 1764900000 }) : json(400, { error: 'Those groups don\'t match the backup key.', code: 'wrong_group' });
    }
    if (p === '/v1/backup/destination') {
      if (body.accessKey === 'WRONGACCESS') return json(422, { error: 'The storage did not accept these keys (InvalidAccessKeyId).', code: 'refused' });
      return json(200, { ok: true, message: `Backups now go to Hetzner Object Storage, bucket ${body.bucket || 'suslik-backup-abcdefghij'}. The first backup there has started.` });
    }
    if (p === '/v1/backup/now') {
      if (running) return json(409, { error: 'A backup is running now.', code: 'running' });
      if (lastStart) return json(429, { error: 'A backup was started less than an hour ago.', code: 'too_soon', retryAfterSec: 1800 });
      lastStart = 1764900000;
      return json(202, { started: true, since: lastStart });
    }
    return json(404, { error: 'not found', code: 'not_found' });
  };
  return { fetchImpl, calls, spent, setRunning: (v) => { running = v; } };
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

test('a key export answers the key to the device that signed it, once, and keeps it nowhere', async () => {
  const t = await setup();
  const c = changeFor(t.phone, t.key, 'backup.key.export');
  const r = await t.call('POST', '/api/v1/secrets/changes', c.body, t.phone, { 'idempotency-key': crypto.randomUUID() });
  assert.equal(r.statusCode, 200, r.body);
  assert.equal(r.json().key, KEY);
  assert.equal(r.json().ok, true);
  assert.ok(!r.json().message.includes(KEY));
  assert.deepEqual(t.fake.calls.filter((x) => x.p === '/v1/backup/key/export').map((x) => x.body), [{ request: c.id }], 'the signed id, once');
  // asked again, by the signer or another device: the rest of the answer, never the key
  for (const who of [t.phone, t.laptop]) {
    const again = await t.call('GET', `/api/v1/secrets/changes/${c.id}`, undefined, who);
    assert.equal(again.statusCode, 200);
    assert.equal(again.json().key, undefined);
    assert.ok(!again.body.includes(KEY));
  }
  assert.ok(!everywhere(t).includes(KEY), 'not in a notification, log line or the panel\'s results file');
  assert.ok(!GROUPS.some((g) => everywhere(t).includes(g)));
  assert.ok(t.notes.some((n) => n.title === '🔐 The backup key was requested'));
  assert.ok(!/shown|is your/i.test(JSON.stringify(t.notes)), 'no notification says the key was shown');
});

test('a retry of an export with the same Idempotency-Key runs nothing and gets no key', async () => {
  const t = await setup();
  const c = changeFor(t.phone, t.key, 'backup.key.export');
  const idem = crypto.randomUUID();
  const first = await t.call('POST', '/api/v1/secrets/changes', c.body, t.phone, { 'idempotency-key': idem });
  assert.equal(first.json().key, KEY);
  for (const who of [t.phone, t.laptop]) {
    const again = await t.call('POST', '/api/v1/secrets/changes', c.body, who, { 'idempotency-key': idem });
    assert.equal(again.statusCode, 409);
    assert.equal(again.json().code, 'answer_not_kept');
    assert.ok(!again.body.includes(KEY));
  }
  assert.equal(t.fake.spent.size, 1);
  const rows = t.db.prepare('SELECT body FROM idempotency_keys').all().map((x) => Buffer.from(x.body ?? '').toString('utf8'));
  assert.ok(rows.length && !rows.some((x) => x.includes(KEY)), 'the database keeps a fixed answer, never the key');
  // another change on the same route is kept as before
  const other = changeFor(t.phone, t.key, 'backup.key.confirm', {}, JSON.stringify({ 1: GROUPS[0], 4: GROUPS[3], 7: GROUPS[6] }));
  const k2 = crypto.randomUUID();
  const ok = await t.call('POST', '/api/v1/secrets/changes', other.body, t.phone, { 'idempotency-key': k2 });
  assert.equal(ok.json().ok, true, ok.body);
  const replay = await t.call('POST', '/api/v1/secrets/changes', other.body, t.phone, { 'idempotency-key': k2 });
  assert.equal(replay.headers['idempotent-replayed'], 'true');
  assert.deepEqual(replay.json(), ok.json());
});

test('an export the host answered late goes only to the signing device', async () => {
  const t = await setup();
  t.secrets.waitMs = 0;            // the host answers after the request returned
  const c = changeFor(t.phone, t.key, 'backup.key.export');
  const r = await t.call('POST', '/api/v1/secrets/changes', c.body);
  assert.equal(r.json().state, 'waiting');
  const other = await t.call('GET', `/api/v1/secrets/changes/${c.id}`, undefined, t.laptop);
  assert.deepEqual(other.json(), { id: c.id, state: 'waiting' });
  assert.equal(t.fake.spent.size, 0, 'another device asking uses nothing up');
  const mine = await t.call('GET', `/api/v1/secrets/changes/${c.id}`);
  assert.equal(mine.json().key, KEY);
  const later = await t.call('GET', `/api/v1/secrets/changes/${c.id}`);
  assert.equal(later.json().key, undefined);
});

test('a refused export says a fixed sentence, never the connector\'s text', async () => {
  const t = await setup({ exportError: { status: 409, body: { error: `cannot read ${KEY}`, code: 'not_text' } } });
  const r = await t.call('POST', '/api/v1/secrets/changes', changeFor(t.phone, t.key, 'backup.key.export').body);
  assert.equal(r.json().ok, false);
  assert.equal(r.json().code, 'not_text');
  assert.ok(!r.body.includes(KEY) && !everywhere(t).includes(KEY));
  const odd = await setup({ exportError: { status: 418, body: { error: `odd ${KEY}`, code: 'teapot' } } });
  const r2 = await odd.call('POST', '/api/v1/secrets/changes', changeFor(odd.phone, odd.key, 'backup.key.export').body);
  assert.equal(r2.json().code, 'failed');
  assert.ok(!r2.body.includes(KEY) && !everywhere(odd).includes(KEY));
});

test('the key\'s changes take no arguments; the typed groups go beside the payload and nowhere else', async () => {
  const t = await setup();
  for (const [op, args] of [['backup.key.export', { request: 'ab'.repeat(8) }], ['backup.key.confirm', { typed: GROUPS[0] }]]) {
    const r = await t.call('POST', '/api/v1/secrets/changes', changeFor(t.phone, t.key, op, args).body);
    assert.equal(r.statusCode, 400, op);
  }
  const notTyped = await t.call('POST', '/api/v1/secrets/changes', changeFor(t.phone, t.key, 'backup.key.export', {}, 'x').body);
  assert.equal(notTyped.statusCode, 400, 'an export takes nothing beside it');
  const wrong = await t.call('POST', '/api/v1/secrets/changes', changeFor(t.phone, t.key, 'backup.key.confirm', {}, JSON.stringify({ 1: 'zzzzzzzz', 4: GROUPS[3], 7: GROUPS[6] })).body);
  assert.equal(wrong.json().ok, false);
  assert.equal(wrong.json().code, 'wrong_group');
  const right = await t.call('POST', '/api/v1/secrets/changes', changeFor(t.phone, t.key, 'backup.key.confirm', {}, JSON.stringify({ 2: GROUPS[1], 5: GROUPS[4], 8: GROUPS[7] })).body);
  assert.equal(right.json().ok, true, right.body);
  assert.equal(right.json().message, 'Backup key confirmed.');
  assert.ok(!GROUPS.some((g) => everywhere(t).includes(g)), 'no typed group in a log line, notification or results file');
});

test('the gateway asks the connector for the key only with a signed change\'s id', async () => {
  const fake = fakeConnector();
  const client = new ConnectClient({ url: 'http://suslik-connect:8001', tokenFile: '/nonexistent', fetchImpl: fake.fetchImpl });
  for (const request of [undefined, '', '../x', 'AB'.repeat(8), 'ab'.repeat(20)]) {
    await assert.rejects(connectorOp(client, 'backup.key.export', { request }), (e) => e.code === 'bad_request');
  }
  assert.equal(fake.calls.length, 0);
  assert.equal((await connectorOp(client, 'backup.key.export', { request: 'ab'.repeat(8) })).key, KEY);
});

test('Back up now: 202 started, then the connector\'s plain refusals with Retry-After', async () => {
  const t = await setup();
  let r = await t.call('POST', '/api/v1/connect/backup/now', {});
  assert.equal(r.statusCode, 202, r.body);
  assert.deepEqual(r.json(), { started: true, since: 1764900000 });
  r = await t.call('POST', '/api/v1/connect/backup/now', {});
  assert.equal(r.statusCode, 429);
  assert.equal(r.json().code, 'too_soon');
  assert.equal(r.headers['retry-after'], '1800');
  t.fake.setRunning(true);
  r = await t.call('POST', '/api/v1/connect/backup/now', {});
  assert.equal(r.statusCode, 409);
  assert.equal(r.json().code, 'running');
});

test('the summary passes the page\'s fields and drops what is not in the shape', () => {
  const b = shapeOverview({ backup: {
    keyExported: false, offServer: true, last: { at: 5, ok: false, result: 'partial' }, problem: null, verified: null, vaultKey: {},
    restore: { at: 7, ok: true, log: 'leak' }, mirror: { state: 'refused', lastOk: 3, lastFailed: false, error: 'rclone /path' },
    running: { since: 9, pid: 1 }, canBackUpNow: true, backUpNowAfter: 99, canConfirmKey: true, keyProblem: 'weird', keyConfirmed: true, keyConfirmedAt: 11, key: KEY,
  } }).backup;
  assert.deepEqual(b.last, { at: 5, ok: false, result: 'partial' });
  assert.deepEqual(b.restore, { at: 7, ok: true });
  assert.deepEqual(b.mirror, { state: 'refused', lastOk: 3, lastFailed: false });
  assert.deepEqual(b.running, { since: 9 });
  assert.equal(b.keyProblem, null);
  assert.equal(b.keyConfirmedAt, 11);
  assert.ok(!JSON.stringify(b).includes(KEY) && !JSON.stringify(b).includes('leak') && !JSON.stringify(b).includes('rclone'));
  const old = shapeOverview({ backup: { keyExported: false, offServer: true, last: { at: 5, ok: true } } }).backup;
  assert.equal(old.canBackUpNow, false);
  assert.equal(old.canConfirmKey, false);
  assert.deepEqual(old.last, { at: 5, ok: true, result: 'ok' });
});


// Change where backups go: the signed change backup.destination, the secret key beside the payload and its hash inside
const DEST_SECRET = 'invented/secret+0123456789abcdef';
const destArgs = (over = {}) => ({ endpoint: 'fsn1.your-objectstorage.com', bucket: '', accessKey: 'INVENTEDACCESS01',
  secretHash: crypto.createHash('sha256').update(DEST_SECRET, 'utf8').digest('hex'), ...over });

test('a new place for backups: the secret key goes to the connector only, beside the signed payload', async () => {
  const t = await setup();
  const c = changeFor(t.phone, t.key, 'backup.destination', destArgs(), DEST_SECRET);
  assert.ok(!c.body.payload.includes(DEST_SECRET), 'never inside what is signed');
  const r = await t.call('POST', '/api/v1/secrets/changes', c.body);
  assert.equal(r.statusCode, 200, r.body);
  assert.equal(r.json().ok, true, r.body);
  assert.match(r.json().message, /^Backups now go to Hetzner Object Storage, bucket suslik-backup-abcdefghij/);
  const sent = t.fake.calls.filter((x) => x.p === '/v1/backup/destination').map((x) => x.body);
  assert.deepEqual(sent, [{ endpoint: 'fsn1.your-objectstorage.com', bucket: '', accessKey: 'INVENTEDACCESS01', secretKey: DEST_SECRET }]);
  assert.ok(!everywhere(t).includes(DEST_SECRET), 'not in a notification, log line or the panel\'s results file');
  assert.ok(t.notes.some((n) => n.title === '🔐 Where backups go was changed'), JSON.stringify(t.notes));
  const again = await t.call('GET', `/api/v1/secrets/changes/${c.id}`, undefined, t.laptop);
  assert.ok(!again.body.includes(DEST_SECRET));
});

test('a new place: the storage\'s refusal comes back as the connector\'s code and words', async () => {
  const t = await setup();
  const c = changeFor(t.phone, t.key, 'backup.destination', destArgs({ accessKey: 'WRONGACCESS' }), DEST_SECRET);
  const r = await t.call('POST', '/api/v1/secrets/changes', c.body);
  assert.equal(r.json().ok, false, r.body);
  assert.equal(r.json().code, 'refused');
  assert.match(r.json().message, /did not accept these keys/);
  assert.ok(!r.body.includes(DEST_SECRET));
});

test('a new place: a secret that is not the signed hash, inside the payload, or a bad value changes nothing', async () => {
  const t = await setup();
  const cases = [
    [changeFor(t.phone, t.key, 'backup.destination', destArgs(), 'another-secret-12345').body, 400, 'bad_secret'],
    [changeFor(t.phone, t.key, 'backup.destination', { ...destArgs(), secret: DEST_SECRET }, DEST_SECRET).body, 400, 'bad_request'],
    [changeFor(t.phone, t.key, 'backup.destination', destArgs()).body, 400, 'bad_secret'],
  ];
  for (const [body, status, code] of cases) {
    const r = await t.call('POST', '/api/v1/secrets/changes', body);
    assert.equal(r.statusCode, status, r.body);
    assert.equal(r.json().code, code, r.body);
  }
  for (const over of [{ endpoint: 'https://fsn1.your-objectstorage.com' }, { bucket: 'Bad_Bucket' }, { accessKey: 'has space' }]) {
    const r = await t.call('POST', '/api/v1/secrets/changes', changeFor(t.phone, t.key, 'backup.destination', destArgs(over), DEST_SECRET).body);
    assert.equal(r.json().ok, false, r.body);
  }
  assert.equal(t.fake.calls.filter((x) => x.p === '/v1/backup/destination').length, 0);
});

test('the summary passes where backups go, and only in its shape', () => {
  const base = { keyExported: false, offServer: true, last: null, verified: null, problem: null, vaultKey: {} };
  const shape = (destination, can) => shapeOverview({ backup: { ...base, destination, canChangeDestination: can } }).backup;
  assert.deepEqual(shape({ kind: 's3', provider: 'hetzner', host: 'fsn1.your-objectstorage.com', bucket: 'b-1', extra: 1 }, true),
    { ...shape(null, true), destination: { kind: 's3', provider: 'hetzner', host: 'fsn1.your-objectstorage.com', bucket: 'b-1' } });
  assert.equal(shape({ kind: 's3', provider: 'mars', host: 'h.example.com', bucket: 'b-1' }).destination.provider, 'other');
  assert.deepEqual(shape({ kind: 'disk', path: '/srv' }).destination, { kind: 'disk' });
  for (const bad of [{ kind: 's3', host: 'https://x.example.com', bucket: 'b-1' }, { kind: 's3', host: 'h.example.com', bucket: 'B' }, 'x', { kind: 'cloud' }]) {
    assert.equal(shape(bad).destination, null, JSON.stringify(bad));
  }
  assert.equal(shape(null, 'yes').canChangeDestination, false);
  assert.equal(shapeOverview({ backup: base }).backup.canChangeDestination, false, 'an older connector: no button');
});

test('the gateway and the host name a signed place by the same head', async () => {
  const { destInstruction } = await import('../src/connect.js');
  // selfadmin/connectapi.py dest_instruction gives the same for these invented values (tests/test_backup_page.py)
  assert.deepEqual(destInstruction(destArgs()), { op: 'backup.destination', destHead: 'b42d5a0711a0' });
});

test('the summary passes a storage box as kind and host only', () => {
  const base = { keyExported: false, offServer: true, last: null, verified: null, problem: null, vaultKey: {} };
  const shape = (destination) => shapeOverview({ backup: { ...base, destination } }).backup.destination;
  assert.deepEqual(shape({ kind: 'storagebox', host: 'u123456.your-storagebox.de', user: 'u123456' }), { kind: 'storagebox', host: 'u123456.your-storagebox.de' });
  assert.equal(shape({ kind: 'storagebox', host: 'not a host' }), null);
});

test('a place made by hand passes its label only', () => {
  const base = { keyExported: false, offServer: true, last: null, verified: null, problem: null, vaultKey: {} };
  const shape = (destination) => shapeOverview({ backup: { ...base, destination } }).backup.destination;
  assert.deepEqual(shape({ kind: 'remote', label: 'Dropbox', token: 'x' }), { kind: 'remote', label: 'Dropbox' });
  assert.deepEqual(shape({ kind: 'remote', label: '  ' }), { kind: 'remote' });
  assert.equal(shape({ kind: 'remote', label: 'x'.repeat(200) }).label.length, 80);
});
