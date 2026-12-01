// SPDX-License-Identifier: AGPL-3.0-only
import { test } from 'node:test';
import assert from 'node:assert/strict';
import crypto from 'node:crypto';
import fs from 'node:fs';
import os from 'node:os';
import path from 'node:path';
import { DatabaseSync } from 'node:sqlite';
import { ApnsSender, FcmSender, PushService, apnsMessage, isApnsToken, loadApnsKey, loadServiceAccount } from '../src/push.js';

const { privateKey, publicKey } = crypto.generateKeyPairSync('rsa', { modulusLength: 2048 });
const KEY = {
  type: 'service_account', project_id: 'suslik-test', client_email: 'push@suslik-test.iam.gserviceaccount.com',
  private_key: privateKey.export({ type: 'pkcs8', format: 'pem' }), token_uri: 'https://oauth2.example/token',
};

/** Fake Google: checks the JWT signature, hands out tokens, answers sends from a script. */
function fakeGoogle (script = []) {
  const calls = { token: 0, sends: [] };
  const res = (status, body, headers = {}) => ({ ok: status < 300, status, json: async () => body, headers: { get: (h) => headers[h.toLowerCase()] ?? null } });
  const fetch = async (url, init) => {
    if (url === KEY.token_uri) {
      calls.token++;
      const jwt = new URLSearchParams(init.body).get('assertion');
      const [h, c, sig] = jwt.split('.');
      assert.ok(crypto.verify('RSA-SHA256', Buffer.from(`${h}.${c}`), publicKey, Buffer.from(sig, 'base64url')), 'JWT signed with the key');
      const claims = JSON.parse(Buffer.from(c, 'base64url'));
      assert.equal(claims.iss, KEY.client_email);
      assert.equal(claims.scope, 'https://www.googleapis.com/auth/firebase.messaging');
      return res(200, { access_token: `at-${calls.token}`, expires_in: 3600 });
    }
    assert.equal(url, 'https://fcm.googleapis.com/v1/projects/suslik-test/messages:send');
    calls.sends.push({ auth: init.headers.authorization, body: JSON.parse(init.body) });
    const next = script.shift() || [200, {}];
    return res(...next);
  };
  return { fetch, calls };
}

const noSleep = [];
const sleep = async (ms) => { noSleep.push(ms); };

test('sends a high-priority data-only message with a cached access token', async () => {
  const g = fakeGoogle();
  let now = 1_000_000;
  const s = new FcmSender({ key: KEY, fetch: g.fetch, clock: () => now, sleep });
  assert.equal(await s.send('tok', { kind: 'message', chatId: '5', messageId: '9' }), 'sent');
  now += 30 * 60_000;
  assert.equal(await s.send('tok', { kind: 'read', chatId: '5' }), 'sent');
  assert.equal(g.calls.token, 1, 'token reused while valid');
  now += 31 * 60_000;
  await s.send('tok', { kind: 'read', chatId: '5' });
  assert.equal(g.calls.token, 2, 'refreshed a minute before expiry');
  const m = g.calls.sends[0].body.message;
  assert.deepEqual(m, { token: 'tok', data: { kind: 'message', chatId: '5', messageId: '9' }, android: { priority: 'HIGH', ttl: '3600s' } });
  assert.equal(m.notification, undefined, 'no visible notification payload');
});

test('dead tokens are reported, 401 refreshes once, 5xx/429 retry with backoff', async () => {
  let g = fakeGoogle([[404, { error: { status: 'NOT_FOUND', details: [{ errorCode: 'UNREGISTERED' }] } }]]);
  assert.equal(await new FcmSender({ key: KEY, fetch: g.fetch, sleep }).send('t', {}), 'dead');

  g = fakeGoogle([[401, { error: { status: 'UNAUTHENTICATED' } }], [200, {}]]);
  assert.equal(await new FcmSender({ key: KEY, fetch: g.fetch, sleep }).send('t', {}), 'sent');
  assert.equal(g.calls.token, 2);

  noSleep.length = 0;
  g = fakeGoogle([[503, {}], [429, {}, { 'retry-after': '7' }], [200, {}]]);
  assert.equal(await new FcmSender({ key: KEY, fetch: g.fetch, sleep }).send('t', {}), 'sent');
  assert.deepEqual(noSleep, [500, 7000]);

  g = fakeGoogle([[500, {}], [500, {}], [500, {}], [500, {}]]);
  await assert.rejects(new FcmSender({ key: KEY, fetch: g.fetch, sleep }).send('t', {}), /fcm send failed: 500/);
  assert.equal(g.calls.sends.length, 4);

  g = fakeGoogle([[400, { error: { status: 'FAILED_PRECONDITION' } }]]);
  await assert.rejects(new FcmSender({ key: KEY, fetch: g.fetch, sleep }).send('t', {}), /400/);
  assert.equal(g.calls.sends.length, 1, 'other client errors are not retried');
});

function db () {
  const d = new DatabaseSync(':memory:');
  d.exec('CREATE TABLE devices (id INTEGER PRIMARY KEY, user_id INTEGER, revoked_at INTEGER)');
  d.exec('INSERT INTO devices VALUES (1, 1, NULL), (2, 1, NULL), (3, 1, 5), (4, 2, NULL)');
  return d;
}

test('wakes only signed-in, offline devices of that user, and drops dead tokens', async () => {
  const sent = [];
  const sender = { send: async (token, data) => { sent.push([token, data]); return token === 'dead' ? 'dead' : 'sent'; } };
  const live = new Set([2]);
  const p = new PushService({ db: db(), sender, isLive: (id) => live.has(id) });
  p.register(1, 'a'); p.register(2, 'b'); p.register(3, 'c'); p.register(4, 'd');
  assert.equal(await p.wake(1, { kind: 'message', chatId: 5, messageId: 9 }), 1);
  assert.deepEqual(sent, [['a', { kind: 'message', chatId: '5', messageId: '9' }]], 'live device 2, revoked 3, other user 4 skipped; values are strings');

  sent.length = 0;
  live.clear();
  assert.equal(await p.wake(1, { kind: 'read', chatId: 5 }, { excludeDeviceId: 1 }), 1);
  assert.deepEqual(sent.map((s) => s[0]), ['b']);

  p.register(1, 'dead');
  await p.wake(1, { kind: 'x' });
  assert.equal(p.hasToken(1), false, 'dead token removed');
  p.register(2, 'b2'); p.register(1, 'b2');
  assert.equal(p.hasToken(2), false, 'a token moves with its installation');
});

test('a finished, fresh assistant message wakes once; streaming, user and history rows do not', async () => {
  const sent = [];
  const now = 2_000_000_000_000;
  const p = new PushService({ db: db(), sender: { send: async (t, d) => { sent.push(d); return 'sent'; } }, clock: () => now });
  p.register(1, 'a');
  const at = now / 1000;
  await p.onMessage({ chatId: 5, id: 9, role: 'assistant', streaming: true, date: at }, 1);
  await p.onMessage({ chatId: 5, id: 8, role: 'user', streaming: false, date: at }, 1);
  await p.onMessage({ chatId: 5, id: 7, role: 'assistant', streaming: false, date: at - 3600 }, 1);
  await p.onMessage({ chatId: 5, id: 9, role: 'assistant', streaming: false, date: at, text: 'secret words' }, 1);
  await p.onMessage({ chatId: 5, id: 9, role: 'assistant', streaming: false, date: at }, 1);
  assert.deepEqual(sent, [{ kind: 'message', chatId: '5', messageId: '9' }]);
  assert.ok(!JSON.stringify(sent).includes('secret'), 'no message text leaves for Google');
});

test('no sender, no pushes; key discovery needs a real service-account file', async () => {
  const p = new PushService({ db: db() });
  p.register(1, 'a');
  assert.equal(p.enabled, false);
  assert.equal(await p.wake(1, { kind: 'message' }), 0);

  const dir = fs.mkdtempSync(path.join(os.tmpdir(), 'fcm-'));
  assert.equal(loadServiceAccount(dir), null);
  fs.writeFileSync(path.join(dir, 'google-services.json'), '{}');
  fs.writeFileSync(path.join(dir, 'firebase-service-account.json'), JSON.stringify(KEY));
  assert.equal(loadServiceAccount(dir).project_id, 'suslik-test');
  fs.writeFileSync(path.join(dir, 'firebase-service-account.json'), '{"type":"other"}');
  assert.equal(loadServiceAccount(dir), null);
  fs.rmSync(dir, { recursive: true });
});

test('tokenFor returns the stored token of a device', () => {
  const p = new PushService({ db: db() });
  p.register(1, 'tok-1');
  assert.equal(p.tokenFor(1), 'tok-1');
  assert.equal(p.tokenFor(2), null);
});

// ---- Apple push ----

const ec = crypto.generateKeyPairSync('ec', { namedCurve: 'prime256v1' });
const APNS = { pem: ec.privateKey.export({ type: 'pkcs8', format: 'pem' }), keyId: 'ABCDE12345', teamId: 'TEAM123456', topic: 'me.jagajaga.suslik.ios', sandbox: false };
const TOKEN = 'a'.repeat(64);

/** Fake Apple: checks the provider JWT, records requests, answers from a script of [status, reason?]. */
function fakeApple (script = []) {
  const calls = [];
  const request = async ({ path: p, headers, body }) => {
    const jwt = headers.authorization.replace(/^bearer /, '');
    const [h, c, sig] = jwt.split('.');
    assert.ok(crypto.verify('sha256', Buffer.from(`${h}.${c}`), { key: ec.publicKey, dsaEncoding: 'ieee-p1363' }, Buffer.from(sig, 'base64url')), 'ES256 signed');
    assert.deepEqual(JSON.parse(Buffer.from(h, 'base64url')), { alg: 'ES256', kid: 'ABCDE12345' });
    assert.equal(JSON.parse(Buffer.from(c, 'base64url')).iss, 'TEAM123456');
    calls.push({ path: p, headers, body: JSON.parse(body), jwt });
    const [status, reason] = script.shift() || [200];
    if (status === 'throw') throw new Error('socket hang up');
    return { status, text: reason ? JSON.stringify({ reason }) : '' };
  };
  return { request, calls };
}

test('apple: a reply is a fixed-words alert with the ids, collapsed per chat; read/deleted/inbox are silent', async () => {
  const a = fakeApple();
  const s = new ApnsSender({ key: APNS, request: a.request, sleep });
  assert.equal(await s.send(TOKEN, { kind: 'message', chatId: '5', messageId: '9' }), 'sent');
  const m = a.calls[0];
  assert.equal(m.path, `/3/device/${TOKEN}`);
  assert.equal(m.headers['apns-topic'], 'me.jagajaga.suslik.ios');
  assert.equal(m.headers['apns-push-type'], 'alert');
  assert.equal(m.headers['apns-priority'], '10');
  assert.equal(m.headers['apns-collapse-id'], 'chat-5');
  assert.deepEqual(m.body, { aps: { alert: { title: 'Suslik', body: 'New reply' }, sound: 'default', 'thread-id': 'chat-5', category: 'suslik.reply' }, kind: 'message', chatId: '5', messageId: '9' });

  for (const kind of ['read', 'deleted', 'inbox']) {
    const x = apnsMessage({ kind, chatId: '5' });
    assert.equal(x.pushType, 'background', kind);
    assert.equal(x.priority, 5, kind);
    assert.deepEqual(x.payload.aps, { 'content-available': 1 }, kind);
  }
  assert.equal(apnsMessage({ kind: 'test', sentAt: '1' }).payload.aps.alert.body, 'Test notification: Apple push works');
  assert.equal(apnsMessage({ kind: 'test' }).collapseId, undefined);
});

test('apple: the provider token is reused for 50 minutes and renewed once when Apple says it expired', async () => {
  let now = 1_000_000;
  const a = fakeApple([[200], [200], [403, 'ExpiredProviderToken'], [200]]);
  const s = new ApnsSender({ key: APNS, request: a.request, clock: () => now, sleep });
  await s.send(TOKEN, { kind: 'message', chatId: '1' });
  now += 49 * 60_000;
  await s.send(TOKEN, { kind: 'message', chatId: '1' });
  assert.equal(a.calls[0].jwt, a.calls[1].jwt);
  now += 2 * 60_000;
  assert.equal(await s.send(TOKEN, { kind: 'message', chatId: '1' }), 'sent');
  assert.notEqual(a.calls[2].jwt, a.calls[1].jwt, 'renewed after 50 minutes');
  assert.notEqual(a.calls[3].jwt, a.calls[2].jwt, 'renewed again on ExpiredProviderToken');
});

test('apple: gone tokens are dead, 429/5xx/network retry with backoff, other errors throw at once', async () => {
  for (const answer of [[410, 'Unregistered'], [400, 'BadDeviceToken'], [400, 'DeviceTokenNotForTopic']]) {
    assert.equal(await new ApnsSender({ key: APNS, request: fakeApple([answer]).request, sleep }).send(TOKEN, { kind: 'message' }), 'dead', answer[1]);
  }
  noSleep.length = 0;
  let a = fakeApple([[503], ['throw'], [200]]);
  assert.equal(await new ApnsSender({ key: APNS, request: a.request, sleep }).send(TOKEN, { kind: 'message' }), 'sent');
  assert.deepEqual(noSleep, [500, 2000]);
  a = fakeApple([[429, 'TooManyRequests'], [429], [429]]);
  await assert.rejects(new ApnsSender({ key: APNS, request: a.request, sleep }).send(TOKEN, { kind: 'message' }), /apns send failed: 429/);
  assert.equal(a.calls.length, 3);
  a = fakeApple([[403, 'InvalidProviderToken']]);
  await assert.rejects(new ApnsSender({ key: APNS, request: a.request, sleep }).send(TOKEN, { kind: 'message' }), /403 InvalidProviderToken/);
  assert.equal(a.calls.length, 1, 'a bad key is not retried');
});

test('apple: off until the key file, key id and team id are all there', () => {
  assert.deepEqual(loadApnsKey({}), { key: null, problem: null });
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), 'apns-'));
  const file = path.join(dir, 'AuthKey.p8');
  assert.match(loadApnsKey({ keyFile: file, keyId: 'ABCDE12345', teamId: 'TEAM123456' }).problem, /cannot be read/);
  fs.writeFileSync(file, KEY.private_key);
  assert.match(loadApnsKey({ keyFile: file, keyId: 'ABCDE12345', teamId: 'TEAM123456' }).problem, /not an APNs/, 'an RSA key is not one');
  fs.writeFileSync(file, APNS.pem);
  assert.match(loadApnsKey({ keyFile: file, teamId: 'TEAM123456' }).problem, /SUSLIK_APNS_KEY_ID/);
  assert.match(loadApnsKey({ keyFile: file, keyId: 'abcde12345', teamId: 'x' }).problem, /SUSLIK_APNS_TEAM_ID/);
  const { key, problem } = loadApnsKey({ keyFile: file, keyId: 'abcde12345', teamId: 'team123456', sandbox: true });
  assert.equal(problem, null);
  assert.deepEqual({ ...key, pem: undefined }, { pem: undefined, keyId: 'ABCDE12345', teamId: 'TEAM123456', topic: 'me.jagajaga.suslik.ios', sandbox: true });
  assert.equal(new ApnsSender({ key }).origin, 'https://api.sandbox.push.apple.com');
  assert.equal(new ApnsSender({ key: APNS }).origin, 'https://api.push.apple.com');
  fs.rmSync(dir, { recursive: true });
  assert.ok(isApnsToken(TOKEN) && !isApnsToken('xyz') && !isApnsToken('a'.repeat(63)) && !isApnsToken(42));
});

test('each device is woken through its own provider; a provider that is off skips its devices', async () => {
  const sent = [];
  const mk = (name, deadToken) => ({ send: async (t, d) => { sent.push([name, t, d.kind]); return t === deadToken ? 'dead' : 'sent'; } });
  let p = new PushService({ db: db(), sender: mk('fcm'), apns: mk('apns', 'gone') });
  p.register(1, 'android'); p.register(2, TOKEN, 'apns');
  assert.equal(p.enabled && p.providerEnabled('apns') && p.providerEnabled('fcm'), true);
  assert.equal(await p.wake(1, { kind: 'message', chatId: 5 }), 2);
  assert.deepEqual(sent.sort(), [['apns', TOKEN, 'message'], ['fcm', 'android', 'message']]);
  p.register(2, 'gone', 'apns');
  await p.wake(1, { kind: 'read', chatId: 5 });
  assert.equal(p.hasToken(2), false, 'a dead apple token is dropped');
  assert.equal(p.providerFor(1), 'fcm');

  sent.length = 0;
  p = new PushService({ db: db(), sender: mk('fcm') });
  p.register(1, 'android'); p.register(2, TOKEN, 'apns');
  assert.equal(await p.wake(1, { kind: 'message', chatId: 5 }), 1);
  assert.deepEqual(sent, [['fcm', 'android', 'message']], 'no apple sender: the iPhone is skipped, quietly');
  assert.equal(await p.sendTo(2, { kind: 'test' }), null);
  assert.equal(p.hasToken(2), true, 'kept for when the key arrives');
});
