// SPDX-License-Identifier: AGPL-3.0-only
import { test } from 'node:test';
import assert from 'node:assert/strict';
import crypto from 'node:crypto';
import http from 'node:http';
import { openDb, Store } from '../src/db.js';
import { Auth } from '../src/auth.js';
import { AutheliaClient } from '../src/authelia.js';
import { Bridge } from '../src/bridge.js';
import { buildServer } from '../src/server.js';
import { loadConfig } from './test-config.js';
import { FakeOpenClaw } from './fake-openclaw.js';

// Minimal stand-in for Authelia 4.39's portal API (cookie session, two factors).
function fakeAuthelia (users) {
  const sessions = new Map();
  const seen = [];
  const server = http.createServer((req, res) => {
    let body = '';
    req.on('data', (c) => { body += c; });
    req.on('end', () => {
      seen.push({ url: req.url, headers: req.headers, body: body ? JSON.parse(body) : null });
      const sid = /authelia_session=([^;]+)/.exec(req.headers.cookie || '')?.[1];
      const send = (code, json, cookie) => {
        res.writeHead(code, { 'content-type': 'application/json', ...(cookie ? { 'set-cookie': `authelia_session=${cookie}; Path=/; Domain=suslik.example.com; Secure; HttpOnly` } : {}) });
        res.end(JSON.stringify(json));
      };
      const b = body ? JSON.parse(body) : {};
      if (req.headers['x-forwarded-host'] !== 'suslik.example.com' || req.headers['x-forwarded-proto'] !== 'https') return send(400, { status: 'KO' });
      if (req.url === '/authelia/api/firstfactor') {
        const u = users[b.username];
        if (!u || u.password !== b.password) return send(401, { status: 'KO', message: 'Authentication failed. Check your credentials.' });
        const id = crypto.randomUUID();
        sessions.set(id, { username: b.username, level: 1 });
        return send(200, { status: 'OK' }, id);
      }
      const s = sid && sessions.get(sid);
      if (req.url === '/authelia/api/secondfactor/totp') {
        if (!s || users[s.username].totp !== b.token) return send(403, { status: 'KO', message: 'Authentication failed, please retry later.' });
        s.level = 2;
        return send(200, { status: 'OK' });
      }
      if (req.url === '/authelia/api/state') return send(200, { status: 'OK', data: { username: s?.username || '', authentication_level: s?.level || 0 } });
      if (req.url === '/authelia/api/logout') { sessions.delete(sid); return send(200, { status: 'OK' }); }
      send(404, {});
    });
  });
  return new Promise((r) => server.listen(0, '127.0.0.1', () => r({ server, seen, sessions, url: `http://127.0.0.1:${server.address().port}/authelia` })));
}

test('the owner signs in with his Authelia account; other Authelia users and wrong factors are refused', async () => {
  const fa = await fakeAuthelia({
    alice: { password: 'owner-pass', totp: '123456' },
    maya: { password: 'guest-pass', totp: '654321' },
  });
  const config = loadConfig({ SUSLIK_PACE_MS: '0', SUSLIK_SECRET_KEY: crypto.randomBytes(32).toString('hex'), AUTHELIA_URL: fa.url, AUTHELIA_ALLOWED_USERS: 'alice', AUTHELIA_HOST: 'suslik.example.com' });
  const db = openDb(':memory:');
  const store = new Store(db);
  const auth = new Auth({ db, config });
  const oc = new FakeOpenClaw();
  const bridge = new Bridge({ store, oc, config });
  const authelia = new AutheliaClient({ url: config.authelia.url, host: config.authelia.host });
  const app = buildServer({ config, auth, bridge, store, authelia });
  oc.connect();
  const login = (payload) => app.inject({ method: 'POST', url: '/api/v1/auth/login', payload, remoteAddress: '198.51.100.9' });

  assert.equal((await app.inject({ url: '/healthz' })).json().login, 'authelia');
  let r = await login({ username: 'alice', password: 'nope', totp: '123456' });
  assert.equal(r.statusCode, 401);
  assert.deepEqual(r.json(), { error: 'Wrong username, password or code' });
  r = await login({ username: 'alice', password: 'owner-pass', totp: '000000' });
  assert.equal(r.statusCode, 401);
  const calls = fa.seen.length;
  r = await login({ username: 'maya', password: 'guest-pass', totp: '654321' });
  assert.equal(r.statusCode, 401, 'only the allow-listed Authelia user may enter');
  assert.equal(fa.seen.length, calls, 'others are refused without even asking Authelia');

  r = await login({ username: 'alice', password: 'owner-pass', totp: '123456', deviceName: 'Galaxy' });
  // (wrong attempts above count towards the per-address limit only)
  assert.equal(r.statusCode, 200, r.body);
  const { token } = r.json();
  const me = (await app.inject({ url: '/api/v1/me', headers: { authorization: `Bearer ${token}` } })).json();
  assert.equal(me.user.id, 1, 'Authelia owner maps to the Suslik owner');
  assert.equal(me.device.name, 'Galaxy');
  assert.equal(fa.sessions.size, 0, 'the probe session is logged out');
  const first = fa.seen.find((s) => s.url === '/authelia/api/firstfactor');
  assert.equal(first.headers['x-forwarded-for'], '198.51.100.9', 'Authelia sees the real client for its ban rules');
  await app.close();
  fa.server.closeAllConnections();
  fa.server.close();
});

test('Authelia being down is reported as such, not as a wrong password', async () => {
  const c = new AutheliaClient({ url: 'http://127.0.0.1:1/authelia', host: 'suslik.example.com', timeoutMs: 2000 });
  await assert.rejects(c.verify({ username: 'x', password: 'y', totp: '1' }), (e) => e.status === 502);
});

test('no Authelia user is allowed unless the deployment names one', () => {
  assert.deepEqual(loadConfig({}).authelia.allowedUsers, []);
  assert.deepEqual(loadConfig({ AUTHELIA_ALLOWED_USERS: 'alice, maya ' }).authelia.allowedUsers, ['alice', 'maya']);
});
