// SPDX-License-Identifier: AGPL-3.0-only

// The owner's current time zone: what his devices report in X-Suslik-Time-Zone, his override in Settings, and what
// the apps are shown (the host's decision in current.json, his override applied at once).
import { test } from 'node:test';
import assert from 'node:assert/strict';
import crypto from 'node:crypto';
import fs from 'node:fs';
import os from 'node:os';
import path from 'node:path';
import { openDb, Store } from '../src/db.js';
import { Auth } from '../src/auth.js';
import { Bridge } from '../src/bridge.js';
import { buildServer, buildBotServer } from '../src/server.js';
import { OwnerZone, validZone } from '../src/owner-zone.js';
import { loadConfig } from './test-config.js';
import { FakeOpenClaw } from './fake-openclaw.js';

async function setup (ctx) {
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), 'suslik-zone-'));
  const config = loadConfig({ SUSLIK_PACE_MS: '0', SUSLIK_SECRET_KEY: crypto.randomBytes(32).toString('hex'), SUSLIK_OWNER_ZONE_DIR: dir, SUSLIK_TIME_ZONE: 'America/Denver' });
  const db = openDb(':memory:');
  const store = new Store(db);
  const auth = new Auth({ db, config });
  const bridge = new Bridge({ store, oc: new FakeOpenClaw(), config });
  let clock = 1_800_000_000;
  const ownerZone = new OwnerZone({ dir, fallback: config.timeZone, now: () => clock });
  const app = buildServer({ config, auth, bridge, store, ownerZone });
  const phone = auth.issueToken('Phone');
  const laptop = auth.issueToken('Laptop');
  ctx.after(() => app.close());
  const call = (who, method, url, payload, zone) => app.inject({
    method, url, payload, headers: { authorization: `Bearer ${who.token}`, ...(zone ? { 'x-suslik-time-zone': zone } : {}) },
  });
  const reports = () => JSON.parse(fs.readFileSync(path.join(dir, 'reports.json'), 'utf8'));
  return { dir, app, db, auth, ownerZone, phone, laptop, call, reports, tick: (s) => { clock += s; }, now: () => clock };
}

test('only region zones count: offsets, UTC, Etc and made-up names do not', () => {
  for (const z of ['Pacific/Auckland', 'America/Argentina/Buenos_Aires', 'America/Port-au-Prince']) assert.ok(validZone(z), z);
  for (const z of ['UTC', 'Etc/GMT+5', 'GMT+01:00', 'Mars/Olympus', '../etc/passwd', '', 'Europe', 42, null]) assert.ok(!validZone(z), String(z));
});

test('a device reports its zone with any request; the same zone is not rewritten on every request', async (ctx) => {
  const t = await setup(ctx);
  await t.call(t.phone, 'GET', '/api/v1/settings', undefined, 'Pacific/Auckland');
  const first = t.reports().devices[t.phone.deviceId];
  assert.equal(first.zone, 'Pacific/Auckland');
  assert.equal(first.since, t.now());
  assert.equal(first.name, 'Phone');
  t.tick(120);
  await t.call(t.phone, 'GET', '/api/v1/settings', undefined, 'Pacific/Auckland');
  assert.equal(t.reports().devices[t.phone.deviceId].at, first.at, 'within the hour: not written again');
  t.tick(3600);
  await t.call(t.phone, 'GET', '/api/v1/settings', undefined, 'Pacific/Auckland');
  const later = t.reports().devices[t.phone.deviceId];
  assert.equal(later.at, t.now(), 'an hour on: written again, so it stays fresh');
  assert.equal(later.since, first.since, 'still the same zone since the first report');
  t.tick(60);
  await t.call(t.phone, 'GET', '/api/v1/settings', undefined, 'America/Denver');
  const moved = t.reports().devices[t.phone.deviceId];
  assert.deepEqual([moved.zone, moved.since], ['America/Denver', t.now()], 'a new zone is written at once, with a new since');
});

test('a bad zone, a test account and a request without the header report nothing', async (ctx) => {
  const t = await setup(ctx);
  await t.call(t.phone, 'GET', '/api/v1/settings', undefined, 'Etc/GMT+3');
  await t.call(t.phone, 'GET', '/api/v1/settings');
  assert.ok(!fs.existsSync(path.join(t.dir, 'reports.json')));
  const testUser = t.db.prepare("INSERT INTO users (name, role) VALUES ('tester', 'test')").run().lastInsertRowid;
  const tester = t.auth.issueToken('Test phone', Number(testUser));
  await t.call(tester, 'GET', '/api/v1/settings', undefined, 'Pacific/Auckland');
  assert.ok(!fs.existsSync(path.join(t.dir, 'reports.json')), 'a test account does not move the owner');
  assert.equal((await t.call(tester, 'PUT', '/api/v1/settings/time-zone', { override: 'Pacific/Auckland' })).statusCode, 403);
});

test('Settings shows the host decision; his override applies at once and clears back to automatic', async (ctx) => {
  const t = await setup(ctx);
  let r = (await t.call(t.phone, 'GET', '/api/v1/settings/time-zone')).json();
  assert.deepEqual([r.zone, r.source, r.override], ['America/Denver', 'server', null], 'before the host decided: the server zone');
  fs.writeFileSync(path.join(t.dir, 'current.json'), JSON.stringify({
    zone: 'Pacific/Auckland', source: 'device', device: { id: t.phone.deviceId, name: 'Phone' }, since: 5, checked_at: 9,
    automatic: { zone: 'Pacific/Auckland', source: 'device', device: { id: t.phone.deviceId, name: 'Phone' }, since: 5 },
  }));
  r = (await t.call(t.phone, 'GET', '/api/v1/settings/time-zone')).json();
  assert.deepEqual([r.zone, r.source, r.device, r.since], ['Pacific/Auckland', 'device', { id: t.phone.deviceId, name: 'Phone' }, 5]);
  for (const bad of [{}, { override: 7 }, { override: 'Mars/Olympus' }, { override: 'UTC' }]) {
    assert.equal((await t.call(t.phone, 'PUT', '/api/v1/settings/time-zone', bad)).statusCode, 400, JSON.stringify(bad));
  }
  r = (await t.call(t.laptop, 'PUT', '/api/v1/settings/time-zone', { override: 'America/Denver' })).json();
  assert.deepEqual([r.zone, r.source, r.override, r.automatic.zone, r.automatic.source], ['America/Denver', 'manual', 'America/Denver', 'Pacific/Auckland', 'device']);
  assert.equal(t.reports().override.by, `app:${t.laptop.deviceId}`);
  r = (await t.call(t.laptop, 'PUT', '/api/v1/settings/time-zone', { override: null })).json();
  assert.deepEqual([r.zone, r.source, r.override], ['Pacific/Auckland', 'device', null]);
});

test('removing a device forgets its report', async (ctx) => {
  const t = await setup(ctx);
  await t.call(t.laptop, 'GET', '/api/v1/settings', undefined, 'Pacific/Auckland');
  assert.ok(t.reports().devices[t.laptop.deviceId]);
  assert.equal((await t.call(t.phone, 'DELETE', `/api/v1/devices/${t.laptop.deviceId}`)).statusCode, 200);
  assert.equal(t.reports().devices[t.laptop.deviceId], undefined);
});

test('the bot reads the same zone and source on its own listener, with its secret, and cannot set it', async (ctx) => {
  const t = await setup(ctx);
  const bot = buildBotServer({ inbox: null, token: 'bot-secret', deliver: async () => {}, ownerZone: t.ownerZone });
  ctx.after(() => bot.close());
  const read = (auth = 'Bearer bot-secret') => bot.inject({ method: 'GET', url: '/internal/time-zone', headers: auth ? { authorization: auth } : {} });
  const app = async () => (await t.call(t.phone, 'GET', '/api/v1/settings/time-zone')).json();
  assert.equal((await read(null)).statusCode, 401);
  assert.equal((await read('Bearer wrong-secr')).statusCode, 401);
  let r = await read();
  assert.equal(r.statusCode, 200);
  assert.deepEqual([r.json().zone, r.json().source], ['America/Denver', 'server'], 'before the host decided: the server zone');
  fs.writeFileSync(path.join(t.dir, 'current.json'), JSON.stringify({
    checked_at: 9, automatic: { zone: 'Pacific/Auckland', source: 'device', device: { id: t.phone.deviceId, name: 'Phone' }, since: 5 },
  }));
  r = (await read()).json();
  assert.deepEqual([r.zone, r.source, r.device, r.since], ['Pacific/Auckland', 'device', { id: t.phone.deviceId, name: 'Phone' }, 5]);
  assert.deepEqual(r, await app(), 'the same answer as the apps get');
  await t.call(t.laptop, 'PUT', '/api/v1/settings/time-zone', { override: 'Asia/Tokyo' });
  r = (await read()).json();
  assert.deepEqual([r.zone, r.source, r.override, r.automatic.zone], ['Asia/Tokyo', 'manual', 'Asia/Tokyo', 'Pacific/Auckland'], 'his override at once');
  assert.deepEqual(r, await app());
  for (const method of ['PUT', 'POST', 'DELETE']) {
    const w = await bot.inject({ method, url: '/internal/time-zone', headers: { authorization: 'Bearer bot-secret' }, payload: { override: 'Europe/Lisbon' } });
    assert.equal(w.statusCode, 404, `${method}: read only`);
  }
  assert.equal(t.reports().override.zone, 'Asia/Tokyo', 'the bot changed nothing');
  const bare = buildBotServer({ inbox: null, token: 'bot-secret', deliver: async () => {} });
  ctx.after(() => bare.close());
  assert.equal((await bare.inject({ method: 'GET', url: '/internal/time-zone', headers: { authorization: 'Bearer bot-secret' } })).statusCode, 501);
});
