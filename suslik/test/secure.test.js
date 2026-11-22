// SPDX-License-Identifier: AGPL-3.0-only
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
import { SecureOps } from '../src/secure.js';
import { FakeOpenClaw } from './fake-openclaw.js';

const SECRET = Buffer.from('12345678901234567890');
const code = () => totpAt(SECRET, Math.floor(Date.now() / 30_000));
const KEY = Buffer.alloc(91, 7).toString('base64');
const SIG = Buffer.alloc(70, 9).toString('base64');

/** The gateway with a host that answers requests like selfadmin/appops.py would (here: always). */
async function setup ({ answer = (req) => ({ ok: true, message: 'Saved.' }), host = true } = {}) {
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), 'suslik-secure-'));
  if (host) {
    fs.mkdirSync(path.join(dir, 'requests'));
    fs.mkdirSync(path.join(dir, 'results'));
    fs.writeFileSync(path.join(dir, 'view.json'), JSON.stringify({ generated: 1, payments: { enabled: true, card: { brand: 'Visa', last4: '4242' } } }));
  }
  const seen = [];
  // The host: consumes request files and writes results, as the systemd unit would.
  const sleep = async () => {
    for (const name of fs.existsSync(path.join(dir, 'requests')) ? fs.readdirSync(path.join(dir, 'requests')) : []) {
      if (!name.endsWith('.json') || name.startsWith('.')) continue;
      const req = JSON.parse(fs.readFileSync(path.join(dir, 'requests', name), 'utf8'));
      fs.rmSync(path.join(dir, 'requests', name));
      seen.push(req);
      const a = answer(req);
      if (a) fs.writeFileSync(path.join(dir, 'results', name), JSON.stringify(a));
    }
    await new Promise((r) => setTimeout(r, 1));
  };
  const secure = new SecureOps({ dir, waitMs: 50, pollMs: 5, sleep });
  const config = loadConfig({ SUSLIK_PACE_MS: '0', SUSLIK_SECRET_KEY: crypto.randomBytes(32).toString('hex') });
  const db = openDb(':memory:');
  const store = new Store(db);
  const auth = new Auth({ db, config });
  auth.setPassword('owner password 123');
  auth.setTotpSecret(SECRET);
  const oc = new FakeOpenClaw();
  const bridge = new Bridge({ store, oc, config });
  const app = buildServer({ config, auth, bridge, store, secure });
  const login = async (payload) => {
    const r = await app.inject({ method: 'POST', url: '/api/v1/auth/login', payload });
    assert.equal(r.statusCode, 200, r.body);
    return { authorization: `Bearer ${r.json().token}` };
  };
  const owner = await login({ password: 'owner password 123', totp: code(), deviceName: 'Pixel 9' });
  const t = auth.createTestUser('tester');
  const tester = await login({ username: 'tester', password: t.password, totp: totpAt(base32Decode(t.totpSecret), Math.floor(Date.now() / 30_000)), deviceName: 'X' });
  return { app, dir, seen, owner, tester };
}

const body = (op = 'pay.limits', args = { monthly: '450' }, extra = {}) => {
  const id = crypto.randomBytes(10).toString('hex');
  return { id, payload: JSON.stringify({ id, op, args, ts: Date.now(), nonce: crypto.randomBytes(16).toString('base64url') }), key: KEY, sig: SIG, ...extra };
};

test('the owner sees the host\'s view and nobody else does', async () => {
  const { app, owner, tester } = await setup();
  const r = await app.inject({ url: '/api/v1/secure', headers: owner });
  assert.equal(r.statusCode, 200);
  assert.deepEqual(r.json().payments.card, { brand: 'Visa', last4: '4242' });
  assert.equal(r.json().available, true);
  assert.equal((await app.inject({ url: '/api/v1/secure', headers: tester })).statusCode, 403);
  assert.equal((await app.inject({ url: '/api/v1/secure' })).statusCode, 401);
  const b = body();
  assert.equal((await app.inject({ method: 'POST', url: '/api/v1/secure/ops', headers: tester, payload: b })).statusCode, 403);
  await app.close();
});

test('a change is carried to the host byte for byte and its answer comes back once', async () => {
  const { app, owner, seen } = await setup();
  const b = body('card.save', { card: { number: '4242 4242 4242 4242', cvc: '314' } });
  const r = await app.inject({ method: 'POST', url: '/api/v1/secure/ops', headers: owner, payload: b });
  assert.equal(r.statusCode, 200, r.body);
  assert.deepEqual(r.json(), { id: b.id, state: 'done', ok: true, message: 'Saved.' });
  assert.equal(seen.length, 1);
  assert.equal(seen[0].payload, b.payload);          // exactly what the phone signed
  assert.equal(seen[0].key, KEY);
  assert.equal(seen[0].sig, SIG);
  assert.equal(typeof seen[0].device, 'number');
  const again = await app.inject({ method: 'POST', url: '/api/v1/secure/ops', headers: owner, payload: b });
  assert.equal(again.json().state, 'done');           // the host is the one that refuses a replay (nonce)
  assert.deepEqual((await app.inject({ url: `/api/v1/secure/ops/${b.id}`, headers: owner })).json(), { id: b.id, state: 'pending' });
  await app.close();
});

test('a slow host: pending, then the answer by id', async () => {
  let hold = true;
  const { app, owner, dir } = await setup({ answer: () => (hold ? null : { ok: false, message: 'not signed' }) });
  const b = body();
  const r = await app.inject({ method: 'POST', url: '/api/v1/secure/ops', headers: owner, payload: b });
  assert.deepEqual(r.json(), { id: b.id, state: 'pending' });
  hold = false;
  fs.writeFileSync(path.join(dir, 'results', `${b.id}.json`), JSON.stringify({ ok: false, message: 'not signed' }));
  const got = await app.inject({ url: `/api/v1/secure/ops/${b.id}`, headers: owner });
  assert.deepEqual(got.json(), { id: b.id, state: 'done', ok: false, message: 'not signed' });
  await app.close();
});

test('only well-formed requests are left for the host', async () => {
  const { app, owner, seen } = await setup();
  const bad = [
    { ...body(), payload: 'not json' },
    { ...body('rm -rf') },
    { ...body(), key: 'x' },
    { ...body(), sig: '<script>' },
    { ...body(), payload: 'x'.repeat(30_000) },
  ];
  const odd = body();
  odd.payload = JSON.stringify({ ...JSON.parse(odd.payload), id: '../../etc' });
  bad.push(odd);
  const upper = body();                                  // a fine file name, but not an id the host makes
  upper.payload = JSON.stringify({ ...JSON.parse(upper.payload), id: 'ABCDEF0123456789ABCD' });
  bad.push(upper);
  for (const b of bad) {
    const r = await app.inject({ method: 'POST', url: '/api/v1/secure/ops', headers: owner, payload: b });
    assert.equal(r.statusCode, 400, JSON.stringify(b).slice(0, 80));
  }
  assert.equal(seen.length, 0);
  assert.equal((await app.inject({ url: '/api/v1/secure/ops/..%2F..%2Fview', headers: owner })).statusCode, 400);
  await app.close();
});

test('without the host: the view says so and changes are refused', async () => {
  const { app, owner } = await setup({ host: false });
  assert.deepEqual((await app.inject({ url: '/api/v1/secure', headers: owner })).json(), { available: false });
  const r = await app.inject({ method: 'POST', url: '/api/v1/secure/ops', headers: owner, payload: body() });
  assert.equal(r.statusCode, 503);
  await app.close();
});
