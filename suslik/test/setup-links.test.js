// SPDX-License-Identifier: AGPL-3.0-only

// The setup page's one-time "Sign in with Google" (src/setup-links.js, connect.js registerGoogleSetupLink): minted on the
// internal port for the setup driver, spent once by the browser it is opened in, which goes on to Google's consent with
// this server's own callback; never the setup code, never logged, a refusal says where in the app to go instead.
import { test } from 'node:test';
import assert from 'node:assert/strict';
import crypto from 'node:crypto';
import fs from 'node:fs';
import os from 'node:os';
import path from 'node:path';
import { openDb, Store } from '../src/db.js';
import { Auth } from '../src/auth.js';
import { Bridge } from '../src/bridge.js';
import { buildServer, buildInternalServer } from '../src/server.js';
import { loadConfig } from './test-config.js';
import { Connect, ConnectClient, SETUP_GOOGLE_LABEL } from '../src/connect.js';
import { SetupLinks, SETUP_LINK_TTL_S } from '../src/setup-links.js';
import { FakeOpenClaw } from './fake-openclaw.js';

const CALLBACK = 'https://k7m2qx-203-0-113-7.sslip.io/api/v1/connect/google/callback';
const CONSENT = 'https://accounts.google.com/o/oauth2/v2/auth?client_id=1234-x.apps.googleusercontent.com&state=s';

function setup ({ refuse = null, url = CONSENT } = {}) {
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), 'suslik-setup-links-'));
  const tokenFile = path.join(dir, 'connect.token');
  fs.writeFileSync(tokenFile, 'c'.repeat(64) + '\n');
  const calls = [];
  const fetchImpl = async (u, opts) => {
    const body = opts.body ? JSON.parse(opts.body) : undefined;
    calls.push({ method: opts.method, path: new URL(u).pathname, body });
    if (refuse) return new Response(JSON.stringify(refuse), { status: 400, headers: { 'content-type': 'application/json' } });
    return new Response(JSON.stringify({ id: 'google', state: 'open_url', url, message: 'Approve in your browser', at: 5 }), { headers: { 'content-type': 'application/json' } });
  };
  const client = new ConnectClient({ url: 'http://suslik-connect:8001', tokenFile, fetchImpl });
  const connect = new Connect({ client, callback: CALLBACK });
  const config = loadConfig({ SUSLIK_PACE_MS: '0', SUSLIK_SECRET_KEY: crypto.randomBytes(32).toString('hex') });
  const db = openDb(':memory:');
  const clock = { now: 1_800_000_000_000 };
  const setupLinks = new SetupLinks({ db, clock: () => clock.now });
  const auth = new Auth({ db, config });
  const store = new Store(db);
  const bridge = new Bridge({ store, oc: new FakeOpenClaw(), config });
  const logs = [];
  const app = buildServer({ config, auth, bridge, store, connect, setupLinks, requestLog: (line) => logs.push(line) });
  const internal = buildInternalServer({ auth, bridge: null, setupLinks });
  return { app, internal, calls, clock, logs, setupLinks };
}

test('the setup driver mints a link on the internal port: a 43-character token, an hour, only its hash kept', async () => {
  const { internal, clock, setupLinks } = setup();
  const r = await internal.inject({ method: 'POST', url: '/internal/setup/link', payload: {} });
  assert.equal(r.statusCode, 200);
  const { token, expires } = r.json();
  assert.match(token, /^[A-Za-z0-9_-]{43}$/, 'what scripts/setup_boot.py SETUP_LINK_TOKEN takes');
  assert.equal(expires, clock.now / 1000 + SETUP_LINK_TTL_S);
  assert.equal(JSON.stringify(setupLinks.db.prepare('SELECT * FROM setup_links').all()).includes(token), false);
  const none = buildInternalServer({ auth: null, bridge: null });
  assert.equal((await none.inject({ method: 'POST', url: '/internal/setup/link', payload: {} })).statusCode, 501);
});

test('the link starts Link account with this server\'s callback and the parts chosen, then goes on to Google, once', async () => {
  const { app, calls, setupLinks, logs } = setup();
  const { token } = setupLinks.mint('google');
  const r = await app.inject({ url: `/api/v1/connect/google/from-setup?t=${token}&parts=gmail,calendar,drive,x` });
  assert.equal(r.statusCode, 302);
  assert.equal(r.headers.location, CONSENT);
  assert.equal(r.headers['referrer-policy'], 'no-referrer');
  assert.equal(r.headers['cache-control'], 'no-store');
  assert.deepEqual(calls, [{ method: 'POST', path: '/v1/logins/google', body: { label: SETUP_GOOGLE_LABEL, redirectUri: CALLBACK, parts: ['gmail', 'calendar'] } }]);
  const again = await app.inject({ url: `/api/v1/connect/google/from-setup?t=${token}` });
  assert.equal(again.statusCode, 400);
  assert.match(again.body, /This link has been used/);
  assert.match(again.body, /href="suslik:\/\/settings\/google-setup"/);
  assert.equal(calls.length, 1, 'a spent link reaches nothing');
  assert.ok(!logs.join('\n').includes(token), 'the token is not in the request log');
});

test('no parts asked: all three, as the apps\' default', async () => {
  const { app, calls, setupLinks } = setup();
  const { token } = setupLinks.mint();
  await app.inject({ url: `/api/v1/connect/google/from-setup?t=${token}` });
  assert.deepEqual(calls[0].body, { label: SETUP_GOOGLE_LABEL, redirectUri: CALLBACK });
});

test('a link that is not one, or out of time, reaches nothing', async () => {
  const { app, calls, setupLinks, clock } = setup();
  for (const t of ['', 'x', 'A'.repeat(43), 'A'.repeat(44), '../../etc']) {
    const r = await app.inject({ url: `/api/v1/connect/google/from-setup?t=${encodeURIComponent(t)}` });
    assert.equal(r.statusCode, 400, t);
  }
  const { token } = setupLinks.mint();
  clock.now += SETUP_LINK_TTL_S * 1000;
  assert.equal((await app.inject({ url: `/api/v1/connect/google/from-setup?t=${token}` })).statusCode, 400);
  assert.equal(calls.length, 0);
});

test('a refusal (the address not in the client yet) says so, and keeps the link for another try', async () => {
  const words = 'Google doesn\'t accept this server\'s address yet. Open Settings ▸ Connections ▸ Google: it shows the address to add to your Google client, then try again';
  const { app, setupLinks } = setup({ refuse: { error: words, code: 'redirect_missing' } });
  const { token } = setupLinks.mint();
  const r = await app.inject({ url: `/api/v1/connect/google/from-setup?t=${token}` });
  assert.equal(r.statusCode, 400);
  assert.match(r.headers['content-security-policy'], /default-src 'none'/);
  assert.ok(r.body.includes('Google doesn&#39;t accept') || r.body.includes("Google doesn't accept"), r.body);
  assert.equal(setupLinks.valid(token, 'google'), true, 'not spent');
});

test('a sign-in that does not lead to Google\'s own page is not followed', async () => {
  const { app, setupLinks } = setup({ url: 'https://evil.example/auth' });
  const { token } = setupLinks.mint();
  const r = await app.inject({ url: `/api/v1/connect/google/from-setup?t=${token}` });
  assert.equal(r.statusCode, 400);
  assert.equal(r.headers.location, undefined);
});
