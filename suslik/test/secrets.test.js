// SPDX-License-Identifier: AGPL-3.0-only

// Settings → Secrets (src/secrets.js) against a fake of the web panel's internal API that answers like the panel and its
// host would. Guards: owner only; a change needs a fresh signature by a set-up device key (except the three that take
// power away); signed for this device, once, within 5 minutes; rate limits; no value in any answer, log line or
// notification; and this server reads no file but the panel token.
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
import { Secrets, PanelClient, keyId } from '../src/secrets.js';
import { FakeOpenClaw } from './fake-openclaw.js';
import { normalizeCard } from '../src/cards.js';

const SECRET = Buffer.from('12345678901234567890');
const code = () => totpAt(SECRET, Math.floor(Date.now() / 30_000));
const VALUE = 'sk-test-GATEWAYVALUE-77aa';
const NUMBER = '4242424242424242';
const TOKEN = 'p'.repeat(43);

class DeviceKey {
  constructor () {
    const { publicKey, privateKey } = crypto.generateKeyPairSync('ec', { namedCurve: 'prime256v1' });
    this.priv = privateKey;
    this.pub = publicKey.export({ type: 'spki', format: 'der' }).toString('base64');
  }

  sign (text) { return crypto.sign('sha256', Buffer.from(text, 'utf8'), { key: this.priv, dsaEncoding: 'der' }).toString('base64'); }
}

/** The panel's internal API and its host: stages, then answers each request like selfadmin/appops.py would. */
function fakePanel ({ devices = [], answer = () => ({ ok: true, message: 'Saved.' }) } = {}) {
  const staged = [];
  const results = new Map();
  const json = (status, body) => new Response(JSON.stringify(body), { status, headers: { 'content-type': 'application/json' } });
  const fetchImpl = async (url, opts = {}) => {
    if (opts.headers?.authorization !== `Bearer ${TOKEN}`) return json(401, { error: 'not allowed' });
    const p = new URL(url).pathname;
    if (p === '/internal/v1/secrets') {
      return json(200, {
        generated: 1, panelUrl: 'https://example.org/secure/secrets/', staged: { OPENAI_API_KEY: VALUE },
        secrets: [{ key: 'OPENAI_API_KEY', description: 'OpenAI', required: false, set: true, last4: 'x9Qa', kind: 'secret', restartsAssistant: true,
          format: { hint: '', pattern: '' }, changed: { at: 5, by: 'app:Pixel 9' }, value: VALUE },
        { key: 'BAD KEY', set: true }],
        google: { configured: true, accounts: [{ label: 'personal', email: 'a@example.org', linked: true, linkedAt: 1, tokenKey: 'GOOGLE_REFRESH_TOKEN_PERSONAL', reloginUrl: 'https://example.org/secure/secrets/?oauth=start&label=personal', refresh: VALUE }] },
        slack: { workspaces: [{ label: 'work', linked: true, keys: { userToken: 'SLACK_USER_TOKEN_WORK', token: VALUE } }] },
        apply: { state: 'applied', at: 9, keys: ['OPENAI_API_KEY'], message: 'applied', source: 'app' },
      });
    }
    if (p === '/internal/v1/devices') return json(200, { devices });
    if (p === '/internal/v1/payments') {
      return json(200, { published: true, enabled: true, card: { brand: 'Visa', last4: '4242', exp: '12/39', hasName: true, hasAddress: false, updatedAt: 1, number: NUMBER, cvc: '123' },
        limits: { perPayment: null, monthly: '300.00', currency: 'EUR' }, spent: '0', attempts: [{ at: 1, ref: 'PAY-AAAA', result: 'paid', card: NUMBER }] });
    }
    if (p === '/internal/v1/selfadmin') {
      return json(200, { published: true, enabled: true, locked: false, pending: [{ id: 'a'.repeat(16), sentence: 'run a job', digest: 'd'.repeat(16), hasDiff: true, purchase: { hasShot: false } }], grants: [], history: [] });
    }
    if (p === `/internal/v1/selfadmin/${'a'.repeat(16)}/diff`) return new Response('--- a\n+++ b\n', { status: 200, headers: { 'content-type': 'text/plain' } });
    if (p === '/internal/v1/requests' && opts.method === 'POST') {
      const b = JSON.parse(opts.body);
      const id = JSON.parse(b.payload).id;
      if (results.has(id)) return json(409, { error: 'sent already' });
      staged.push(b);
      const a = answer(b);
      results.set(id, a ? { id, state: 'done', at: 7, ...a } : { id, state: 'waiting' });
      return json(202, { id, state: 'waiting' });
    }
    const m = p.match(/^\/internal\/v1\/requests\/([a-f0-9]+)$/);
    if (m) return json(200, results.get(m[1]) || { id: m[1], state: 'waiting' });
    return json(404, { error: 'not found' });
  };
  return { fetchImpl, staged };
}

async function setup ({ enrolled = true, answer = undefined, url = 'http://panel:8001', now = () => Date.now() } = {}) {
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), 'suslik-secrets-'));
  const tokenFile = path.join(dir, 'secrets-panel.token');
  fs.writeFileSync(tokenFile, TOKEN + '\n');
  const key = new DeviceKey();
  const fake = fakePanel({ devices: enrolled ? [{ id: keyId(key.pub), name: 'Pixel 9', enrolled: 1, key: key.pub }] : [], ...(answer ? { answer } : {}) });
  const notes = [];
  const logs = [];
  const secrets = new Secrets({
    panel: new PanelClient({ url, tokenFile, fetchImpl: fake.fetchImpl }), panelUrl: 'https://example.org/secure/secrets/',
    waitMs: 50, pollMs: 5, sleep: async () => {}, now, notify: async (userId, body) => { notes.push({ userId, body }); return { id: 'n1' }; },
    log: (line) => logs.push(line),
  });
  const config = loadConfig({ SUSLIK_PACE_MS: '0', SUSLIK_SECRET_KEY: crypto.randomBytes(32).toString('hex') });
  const db = openDb(':memory:');
  const store = new Store(db);
  const auth = new Auth({ db, config });
  auth.setPassword('owner password 123');
  auth.setTotpSecret(SECRET);
  const bridge = new Bridge({ store, oc: new FakeOpenClaw(), config });
  const app = buildServer({ config, auth, bridge, store, secrets, requestLog: (line) => logs.push(line) });
  const login = async (payload) => {
    const r = await app.inject({ method: 'POST', url: '/api/v1/auth/login', payload });
    assert.equal(r.statusCode, 200, r.body);
    const token = r.json().token;
    return { authorization: `Bearer ${token}`, deviceId: auth.authenticate(token).id };
  };
  const owner = await login({ password: 'owner password 123', totp: code(), deviceName: 'Pixel 9' });
  const t = auth.createTestUser('tester');
  const tester = await login({ username: 'tester', password: t.password, totp: totpAt(base32Decode(t.totpSecret), Math.floor(Date.now() / 30_000)), deviceName: 'X' });
  const change = (op, args = {}, { signed = true, device = owner.deviceId, ts = now(), nonce = crypto.randomBytes(16).toString('base64url'), signer = key, tamper = null } = {}) => {
    const id = crypto.randomBytes(10).toString('hex');
    let payload = JSON.stringify({ id, op, args, ts, nonce, device });
    const sig = signer.sign(payload);
    if (tamper) payload = tamper(payload);
    return { id, body: { payload, key: key.pub, ...(signed ? { sig } : {}) } };
  };
  const send = (c, headers = owner) => app.inject({ method: 'POST', url: '/api/v1/secrets/changes', headers: { authorization: headers.authorization }, payload: c.body });
  return { app, owner, tester, key, fake, notes, logs, change, send, tokenFile };
}

const hdr = (who) => ({ authorization: who.authorization });

test('only the owner reaches secrets; off when no panel is set up', async () => {
  const { app, owner, tester, change, send } = await setup();
  for (const url of ['/api/v1/secrets', '/api/v1/secrets/payments', '/api/v1/secrets/selfadmin']) {
    const r = await app.inject({ url, headers: hdr(tester) });
    assert.equal(r.statusCode, 403);
    assert.equal(r.json().code, 'owner_only');
    assert.equal((await app.inject({ url })).statusCode, 401);
    assert.equal((await app.inject({ url, headers: hdr(owner) })).statusCode, 200);
  }
  assert.equal((await send(change('pay.off', {}, { signed: false }), tester)).statusCode, 403);
  const off = await setup({ url: '' });
  const r = await off.app.inject({ url: '/api/v1/secrets', headers: hdr(off.owner) });
  assert.equal(r.statusCode, 501);
  assert.equal(r.json().code, 'not_enabled');
});

test('the overview, payments and approvals carry names, last 4 and hints, never a value or a card number', async () => {
  const { app, owner, key } = await setup();
  const o = await app.inject({ url: '/api/v1/secrets', headers: hdr(owner) });
  assert.equal(o.statusCode, 200);
  assert.equal(o.headers['cache-control'], 'no-store');
  const v = o.json();
  assert.deepEqual(v.secrets, [{ key: 'OPENAI_API_KEY', label: '', description: 'OpenAI', required: false, set: true, last4: 'x9Qa', kind: 'secret', restartsAssistant: true,
    format: { hint: '', pattern: '' }, changed: { at: 5, by: 'app:Pixel 9' } }]);
  assert.deepEqual(v.devices, [{ id: keyId(key.pub), name: 'Pixel 9', enrolled: 1 }]);
  assert.equal(v.google.accounts[0].reloginUrl, 'https://example.org/secure/secrets/?oauth=start&label=personal');
  assert.deepEqual(v.slack.workspaces[0].keys, { userToken: 'SLACK_USER_TOKEN_WORK' });
  assert.equal(v.stepUp.windowSec, 300);
  assert.deepEqual(v.thisDevice, { id: owner.deviceId, name: 'Pixel 9' });
  assert.ok(!o.body.includes(VALUE) && !o.body.includes(key.pub), 'no value, no public key');
  const p = await app.inject({ url: '/api/v1/secrets/payments', headers: hdr(owner) });
  assert.deepEqual(p.json().card, { brand: 'Visa', last4: '4242', exp: '12/39', hasName: true, hasAddress: false, updatedAt: 1 });
  assert.ok(!p.body.includes(NUMBER) && !p.body.includes('"123"'));
  const s = (await app.inject({ url: '/api/v1/secrets/selfadmin', headers: hdr(owner) })).json();
  assert.equal(s.pending[0].diffUrl, `/api/v1/secrets/selfadmin/${'a'.repeat(16)}/diff`);
  assert.equal(s.pending[0].shotUrl, null);
  const d = await app.inject({ url: `/api/v1/secrets/selfadmin/${'a'.repeat(16)}/diff`, headers: hdr(owner) });
  assert.equal(d.body, '--- a\n+++ b\n');
  assert.equal((await app.inject({ url: `/api/v1/secrets/selfadmin/${'b'.repeat(16)}/shot`, headers: hdr(owner) })).statusCode, 404);
  assert.equal((await app.inject({ url: '/api/v1/secrets/selfadmin/..%2F..%2Fx/diff', headers: hdr(owner) })).statusCode, 404);
});

test('a signed change is carried to the panel with this device, answered, and the owner is told without the value', async () => {
  const { owner, change, send, fake, notes, logs } = await setup();
  const c = change('secret.set', { key: 'OPENAI_API_KEY', value: VALUE });
  const r = await send(c);
  assert.equal(r.statusCode, 200, r.body);
  assert.deepEqual(r.json(), { id: c.id, state: 'done', ok: true, message: 'Saved.', at: 7 });
  assert.equal(fake.staged.length, 1);
  assert.equal(fake.staged[0].device, owner.deviceId);
  assert.equal(fake.staged[0].device_name, 'Pixel 9');
  assert.equal(fake.staged[0].payload, c.body.payload, 'carried byte for byte (the host checks the signature again)');
  assert.equal(notes.length, 1);
  assert.equal(notes[0].body.title, '🔐 OPENAI_API_KEY was set');
  assert.equal(notes[0].body.card.kind, 'buttons');
  assert.doesNotThrow(() => normalizeCard(notes[0].body.card), 'the inbox takes the card');
  assert.ok(notes[0].body.body.includes('Pixel 9') && notes[0].body.body.includes('devices forget'));
  assert.ok(!JSON.stringify(notes).includes(VALUE), 'no value in the notification');
  assert.ok(logs.length && !logs.join('\n').includes(VALUE), 'no value in any log line');
});

test('a change needs a fresh signature by a set-up key; only three changes that take power away go without', async () => {
  const { change, send, fake, notes } = await setup();
  let r = await send(change('secret.set', { key: 'OPENAI_API_KEY', value: VALUE }, { signed: false }));
  assert.equal(r.statusCode, 401);
  assert.equal(r.json().code, 'step_up_required');
  r = await send(change('pay.limits', { monthly: '50' }, { tamper: (p) => p.replace('"50"', '"5000"') }));
  assert.equal(r.json().code, 'step_up_invalid');
  r = await send(change('card.save', { card: { number: NUMBER } }, { signer: new DeviceKey() }));
  assert.equal(r.json().code, 'step_up_invalid');
  assert.equal(fake.staged.length, 0, 'nothing reached the panel');
  assert.equal(notes.length, 1, 'the owner was warned once');
  assert.ok(!JSON.stringify(notes).includes(NUMBER));
  for (const op of ['pay.off', 'approval.deny', 'selfadmin.lock']) {
    r = await send(change(op, op === 'approval.deny' ? { id: 'a'.repeat(16) } : {}, { signed: false }));
    assert.equal(r.statusCode, 200, `${op}: ${r.body}`);
  }
  assert.equal(fake.staged.length, 3);
});

test('a key that was never set up cannot change anything, and setting one up needs its own signature and a code', async () => {
  const { change, send, fake } = await setup({ enrolled: false });
  let r = await send(change('secret.set', { key: 'OPENAI_API_KEY', value: VALUE }));
  assert.equal(r.json().code, 'device_not_enrolled');
  r = await send(change('device.enroll', { name: 'Pixel 9' }));
  assert.equal(r.json().code, 'bad_request');
  r = await send(change('device.enroll', { name: 'Pixel 9', code: '123456' }, { signer: new DeviceKey() }));
  assert.equal(r.json().code, 'step_up_invalid');
  r = await send(change('device.enroll', { name: 'Pixel 9', code: '123456' }));
  assert.equal(r.statusCode, 200);
  assert.equal(fake.staged.length, 1);
});

test('signed for this device, once, within five minutes', async () => {
  const { change, send, owner } = await setup();
  let r = await send(change('pay.on', {}, { device: owner.deviceId + 1 }));
  assert.equal(r.statusCode, 403);
  assert.equal(r.json().code, 'wrong_device');
  r = await send(change('pay.on', {}, { ts: Date.now() - 6 * 60_000 }));
  assert.equal(r.json().code, 'step_up_expired');
  const once = change('pay.on', {}, { nonce: 'n'.repeat(22) });
  assert.equal((await send(once)).statusCode, 200);
  r = await send(change('pay.on', {}, { nonce: 'n'.repeat(22) }));
  assert.equal(r.statusCode, 409);
  assert.equal(r.json().code, 'replayed');
  r = await send(change('no.such', {}));
  assert.equal(r.json().code, 'unknown_op');
});

test('rate limits: ten changes a minute, three set-ups in 15 minutes, ten refused signatures an hour', async () => {
  let t = Date.now();
  const { change, send } = await setup({ now: () => t });
  for (let i = 0; i < 10; i++) assert.equal((await send(change('pay.on'))).statusCode, 200, `change ${i}`);
  const r = await send(change('pay.on'));
  assert.equal(r.statusCode, 429);
  assert.equal(r.json().code, 'rate_limited');
  assert.ok(Number(r.headers['retry-after']) > 0);
  t += 61_000;
  assert.equal((await send(change('pay.on'))).statusCode, 200);
  for (let i = 0; i < 3; i++) await send(change('device.enroll', { name: 'x', code: '123456' }));
  assert.equal((await send(change('device.enroll', { name: 'x', code: '123456' }))).json().code, 'rate_limited');
  t += 3_600_000;
  for (let i = 0; i < 10; i++) {
    t += 10_000;                     // spread out: the per-minute limit on changes is not what stops the next one
    assert.equal((await send(change('pay.on', {}, { signed: false }))).statusCode, 401);
  }
  t += 10_000;
  const blocked = await send(change('pay.on'));
  assert.equal(blocked.statusCode, 429, 'even a good signature waits after ten refused ones');
  assert.match(blocked.json().error, /refused/);
});

test('the state of a change and its apply, reduced to the documented fields', async () => {
  const { app, owner, change, send } = await setup({
    answer: () => ({ ok: true, message: 'Saved.', apply: { state: 'applying', keys: ['OPENAI_API_KEY', 'bad key'], at: 8, message: 'm', value: VALUE } }),
  });
  const c = change('secret.set', { key: 'OPENAI_API_KEY', value: VALUE });
  const sent = (await send(c)).json();
  assert.deepEqual(sent.apply, { state: 'applying', keys: ['OPENAI_API_KEY'], at: 8, message: 'm' });
  const again = await app.inject({ url: `/api/v1/secrets/changes/${c.id}`, headers: hdr(owner) });
  assert.deepEqual(again.json(), sent);
  assert.ok(!again.body.includes(VALUE));
  assert.equal((await app.inject({ url: '/api/v1/secrets/changes/xyz', headers: hdr(owner) })).statusCode, 400);
});

test('a change the host has not answered yet is reported waiting, and the owner is still told', async () => {
  const { change, send, notes } = await setup({ answer: () => null });
  const r = (await send(change('pay.on'))).json();
  assert.equal(r.state, 'waiting');
  assert.ok(notes[0].body.body.includes('waiting for the server'));
});

test('this server reads no file but the panel token: not secrets.env, not the panel\'s staged values', async () => {
  const { app, owner, change, send, tokenFile } = await setup();
  const read = [];
  const orig = { readFileSync: fs.readFileSync, openSync: fs.openSync, createReadStream: fs.createReadStream, promises: fs.promises.readFile };
  fs.readFileSync = function (p, ...a) { read.push(String(p)); return orig.readFileSync.call(this, p, ...a); };
  fs.openSync = function (p, ...a) { read.push(String(p)); return orig.openSync.call(this, p, ...a); };
  fs.createReadStream = function (p, ...a) { read.push(String(p)); return orig.createReadStream.call(this, p, ...a); };
  fs.promises.readFile = function (p, ...a) { read.push(String(p)); return orig.promises.call(this, p, ...a); };
  try {
    await app.inject({ url: '/api/v1/secrets', headers: hdr(owner) });
    await app.inject({ url: '/api/v1/secrets/payments', headers: hdr(owner) });
    await send(change('secret.set', { key: 'OPENAI_API_KEY', value: VALUE }));
  } finally {
    Object.assign(fs, { readFileSync: orig.readFileSync, openSync: orig.openSync, createReadStream: orig.createReadStream });
    fs.promises.readFile = orig.promises;
  }
  assert.ok(read.length > 0);
  assert.deepEqual([...new Set(read)], [tokenFile]);
  for (const f of fs.readdirSync(new URL('../src/', import.meta.url))) {
    const src = fs.readFileSync(new URL(`../src/${f}`, import.meta.url), 'utf8');
    assert.ok(!/['"`][^'"`\n]*(secrets\.env|staged\.json|app-staged-secrets|secrets-panel\/data)/.test(src), `${f} opens a secrets file`);
  }
});

test('a waiting request becomes one Inbox item that opens the approval page, and leaves when it is decided', async () => {
  const p = { id: '0ff7e796b60aed74af4c', verb: 'code.apply', sentence: 'add a change', reason: 'You asked', expires: 2000, summary: { title: 'store naps', diffstat: '+78 -0', tests: 'passed' } };
  let pending = [p, { ...p, id: 'aaaaaaaaaaaaaaaaaaaa', expires: 900 }];
  const secrets = new Secrets({ panel: { enabled: true, call: async () => ({ status: 200, json: { published: true, pending } }) }, now: () => 1000_000 });
  const posted = [];
  const gone = [];
  const run = () => secrets.announce({ post: async (item) => { posted.push(item); return { id: 'n1' }; }, dismiss: async (id) => { gone.push(id); } });
  await run();
  await run();
  assert.equal(posted.length, 1, 'once, and never an expired one');
  assert.equal(posted[0].title, 'Approve: store naps');
  assert.equal(posted[0].target, 'suslik://settings/secrets');
  assert.equal(posted[0].expiresAt, 2000);
  assert.match(posted[0].body, /\+78 -0 lines · tests passed[\s\S]*You asked/);
  pending = [];
  await run();
  assert.deepEqual(gone, ['n1']);
});
