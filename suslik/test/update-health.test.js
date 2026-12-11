// SPDX-License-Identifier: AGPL-3.0-only
// A signed-in app that stops updating is said, not left silent (src/update-health.js): the release index, the "stuck"
// rule judged on the device's own report, the `devices` of GET /api/v1/updates, and the Inbox item said once.
import { test } from 'node:test';
import assert from 'node:assert/strict';
import fs from 'node:fs';
import os from 'node:os';
import path from 'node:path';
import { openDb } from '../src/db.js';
import { Inbox } from '../src/inbox.js';
import { registerUpdates } from '../src/updates.js';
import { cleanDiagnostics } from '../src/diagnostics.js';
import {
  compareVersions, recordReleases, readReleases, standing, deviceUpdates, checkUpdateHealth, behindNotice, platformOf, duration,
} from '../src/update-health.js';

const H = 3600;
const T0 = 1_800_000_000;   // the first newer release
const iso = (s) => new Date(s * 1000).toISOString();

/** Mac releases 2.1.135 .. 2.1.(135 + n), one an hour from T0 - 1 h (2.1.135 itself). */
function macIndex (dir, n) {
  const list = [];
  for (let i = 0; i <= n; i++) list.push({ tag_name: `v2.1.${135 + i}`, published_at: iso(T0 + (i - 1) * H) });
  recordReleases(dir, 'mac', list);
}

function fixture () {
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), 'update-health-'));
  const db = openDb(':memory:');
  const inbox = new Inbox({ db, limits: { minute: 100, hour: 1000 } });
  const notified = [];
  const notify = async (userId, body) => { notified.push(body); return inbox.create(userId, body); };
  const device = (name, report, at) => {
    const id = db.prepare('INSERT INTO devices (user_id, name, token_hash, created_at, last_seen_at, diagnostics, diagnostics_at) VALUES (1, ?, ?, 0, 0, ?, ?)')
      .run(name, `h-${name}`, report ? JSON.stringify(report) : '', at ?? 0).lastInsertRowid;
    return Number(id);
  };
  const report = (id, r, at) => db.prepare('UPDATE devices SET diagnostics = ?, diagnostics_at = ? WHERE id = ?').run(JSON.stringify(r), at, id);
  return { dir, db, inbox, notified, notify, device, report };
}
const mac = (v, extra = {}) => ({ appVersionName: v, appVersionCode: 20261204000000, model: 'Mac', files: { platform: 'macOS' }, ...extra });
const phone = (v) => ({ appVersionName: v, appVersionCode: 97597502, androidSdk: 35 });

test('versions compare by their numbers', () => {
  assert.equal(compareVersions('2.1.10', '2.1.9'), 1);
  assert.equal(compareVersions('v2.1.135', '2.1.135'), 0);
  assert.equal(compareVersions('2.1', '2.1.0'), 0);
  assert.equal(compareVersions('2.1.135-debug', '2.1.136'), -1);
});

test('the release index keeps every installable release once, at its first publication, newest first', () => {
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), 'update-health-'));
  recordReleases(dir, 'mac', [{ tag_name: 'v2.1.9', published_at: iso(T0) }, { tag_name: 'emulator-apk-spike', published_at: iso(T0) },
    { tag_name: 'v2.1.10', published_at: 'never' }, { tag_name: 'v2.1.11', published_at: iso(T0 + H) }]);
  // Published again later (the repository moved): it was out since the first time.
  recordReleases(dir, 'mac', [{ tag_name: 'v2.1.9', published_at: iso(T0 + 9 * H) }, { tag_name: 'v2.1.12', published_at: iso(T0 + 2 * H) }]);
  recordReleases(dir, 'ios', [{ tag_name: 'v9.9.9', published_at: iso(T0) }]);
  assert.deepEqual(readReleases(dir), { android: [], mac: [
    { version: '2.1.12', publishedAt: T0 + 2 * H }, { version: '2.1.11', publishedAt: T0 + H }, { version: '2.1.9', publishedAt: T0 }] });
});

test('stuck only on what the device itself reported: more than two newer releases, or one out for more than a day', () => {
  const rel = (n, step = H) => Array.from({ length: n }, (_, i) => ({ version: `2.1.${136 + i}`, publishedAt: T0 + i * step })).reverse();
  assert.deepEqual(standing({ version: '2.1.138', reportedAt: T0 + 9 * H, releases: rel(3) }), { latest: '2.1.138', behind: 0, behindSince: null, state: 'current' });
  // Two newer, both seen, an hour old: behind, not stuck (its next check may simply not have run yet).
  assert.equal(standing({ version: '2.1.136', reportedAt: T0 + 2 * H, releases: rel(3) }).state, 'behind');
  // Three newer seen at its report: stuck.
  assert.deepEqual(standing({ version: '2.1.135', reportedAt: T0 + 2 * H, releases: rel(3) }), { latest: '2.1.138', behind: 3, behindSince: T0, state: 'stuck' });
  // Many newer, but it has not reported since they came out: it may be switched off, so only behind.
  assert.deepEqual(standing({ version: '2.1.135', reportedAt: T0 - 1, releases: rel(34) }), { latest: '2.1.169', behind: 34, behindSince: T0, state: 'behind' });
  // One newer release, out for 24 h at its report: behind; a minute more: stuck.
  assert.equal(standing({ version: '2.1.135', reportedAt: T0 + 24 * H, releases: rel(1) }).state, 'behind');
  assert.equal(standing({ version: '2.1.135', reportedAt: T0 + 24 * H + 60, releases: rel(1) }).state, 'stuck');
  // No version, or no releases known: unknown.
  assert.equal(standing({ version: null, reportedAt: T0, releases: rel(3) }).state, 'unknown');
  assert.equal(standing({ version: '2.1.135', reportedAt: T0, releases: [] }).state, 'unknown');
});

test('each device is matched to its own app; the asking device is marked; an iPhone is never judged', () => {
  const f = fixture();
  macIndex(f.dir, 34);
  recordReleases(f.dir, 'android', [{ tag_name: 'v2.1.114', published_at: iso(T0) }]);
  const m = f.device('MacBook Pro', mac('2.1.135', { updates: { checkedAt: T0 + 30 * H, problem: 'The update could not be installed.', pending: false } }), T0 + 33 * H);
  const p = f.device('Pixel', phone('2.1.114'), T0 + H);
  const i = f.device('iPhone', { appVersionName: '1.0', files: { platform: 'iOS' } }, T0 + H);
  const n = f.device('Old', null, 0);
  f.db.prepare('INSERT INTO devices (user_id, name, token_hash, created_at, last_seen_at, revoked_at) VALUES (1, ?, ?, 0, 0, 1)').run('Gone', 'h-gone');
  const all = deviceUpdates(f.db, 1, f.dir, { selfId: m });
  assert.deepEqual(all.map((d) => d.name).sort(), ['MacBook Pro', 'Old', 'Pixel', 'iPhone'], 'a signed-out device is left out');
  const by = Object.fromEntries(all.map((d) => [d.id, d]));
  assert.deepEqual(by[m], { id: m, name: 'MacBook Pro', platform: 'mac', self: true, version: '2.1.135', build: 20261204000000, reportedAt: T0 + 33 * H,
    latest: '2.1.169', behind: 34, behindSince: T0, state: 'stuck',
    update: { checkedAt: T0 + 30 * H, problem: 'The update could not be installed.', pending: false, available: null } });
  assert.deepEqual([by[p].platform, by[p].self, by[p].state], ['android', false, 'current']);
  assert.deepEqual([by[i].platform, by[i].state, by[i].latest], ['ios', 'unknown', null]);
  assert.deepEqual([by[n].platform, by[n].state, by[n].version], [null, 'unknown', null]);
  assert.equal(platformOf({ androidSdk: 34 }), 'android');
});

test('GET /api/v1/updates lists the devices, the asking one marked', async () => {
  const f = fixture();
  macIndex(f.dir, 3);
  const m = f.device('MacBook Pro', mac('2.1.135'), T0 + 5 * H);
  let handler;
  registerUpdates({ get: (_p, h) => { handler = h; }, post: () => {}, put: () => {} }, { connect: null, appDir: f.dir, db: f.db });
  const reply = { header () { return this; }, code () { return this; }, send (b) { return b; } };
  const out = await handler({ device: { id: m, user_id: 1 } }, reply);
  assert.deepEqual(out.devices.map((d) => [d.name, d.self, d.state, d.behind]), [['MacBook Pro', true, 'stuck', 3]]);
});

test('the app\'s own update check is kept from its report', () => {
  const d = cleanDiagnostics({ appVersionName: '2.1.135', updates: { checkedAt: T0, problem: 'No network', pending: true, available: '2.1.172', nested: { x: 1 } } });
  assert.deepEqual(d.updates, { checkedAt: T0, problem: 'No network', pending: true, available: '2.1.172' });
});

test('a stuck device is said once in the Inbox, in plain words, and taken back when it catches up', async () => {
  const f = fixture();
  macIndex(f.dir, 34);
  const m = f.device('MacBook Pro', mac('2.1.135'), T0 + 72 * H);
  const p = f.device('Pixel', phone('2.1.114'), T0);
  const now = T0 + 75 * H;
  assert.deepEqual(await checkUpdateHealth({ ...f, appDir: f.dir, now }), [m]);
  const [item] = f.inbox.list(1).items;
  assert.equal(item.title, 'MacBook Pro is 34 versions behind');
  assert.equal(item.body, 'It runs Suslik 2.1.135; the newest is 2.1.169. Newer versions have been out for 3 days. Open Suslik on that Mac and choose Install the update (Settings ▸ Updates), or download the newest version and drag it to Applications.');
  assert.deepEqual([item.kind, item.target], ['health', 'suslik://settings/updates']);
  assert.ok(!/stuck/i.test(item.title + item.body), 'never the word "stuck"');
  // Said once: not again on the next check, nor after he dismissed it.
  assert.deepEqual(await checkUpdateHealth({ ...f, appDir: f.dir, now: now + H }), []);
  f.inbox.dismiss(1, item.id);
  assert.deepEqual(await checkUpdateHealth({ ...f, appDir: f.dir, now: now + 30 * H }), []);
  assert.equal(f.notified.length, 1);
  void p;
  // It updated, but stops again on a newer version: a new item, and the old one goes.
  f.report(m, mac('2.1.150'), T0 + 80 * H);
  const f2 = await checkUpdateHealth({ ...f, appDir: f.dir, now: T0 + 80 * H });
  assert.deepEqual(f2, [m]);
  const items = f.inbox.list(1).items;
  assert.deepEqual(items.map((x) => x.title), ['MacBook Pro is 19 versions behind']);
  // Caught up: what was said is taken back.
  f.report(m, mac('2.1.169'), T0 + 81 * H);
  await checkUpdateHealth({ ...f, appDir: f.dir, now: T0 + 81 * H });
  assert.deepEqual(f.inbox.list(1).items, []);
});

test('a device that is only behind, or not judged, is never put in the Inbox', async () => {
  const f = fixture();
  macIndex(f.dir, 34);
  f.device('Asleep Mac', mac('2.1.135'), T0 - 10);     // not seen since the newer releases came out
  f.device('Fresh Mac', mac('2.1.168'), T0 + 34 * H);   // one behind, out for an hour
  f.device('iPhone', { appVersionName: '0.1', files: { platform: 'iOS' } }, T0 + 99 * H);
  assert.deepEqual(await checkUpdateHealth({ ...f, appDir: f.dir, now: T0 + 99 * H }), []);
  assert.equal(f.notified.length, 0);
});

test('the words: one version, hours under two days, and a phone told to open its own app', () => {
  assert.equal(duration(30 * 60), '1 hour');
  assert.equal(duration(47 * H), '47 hours');
  assert.equal(duration(49 * H), '2 days');
  const n = behindNotice({ id: 7, name: 'Pixel', platform: 'android', version: '2.1.100', latest: '2.1.101', behind: 1, behindSince: T0, update: { problem: 'No space left.' } }, T0 + 30 * H);
  assert.equal(n.title, 'Pixel is 1 version behind');
  assert.equal(n.body, 'It runs Suslik 2.1.100; the newest is 2.1.101. Newer versions have been out for 30 hours. It says: No space left. Open Suslik on that phone and install the update (Settings ▸ Updates).');
  assert.equal(n.dedupeKey, 'app-behind:7:2.1.100');
});

test('a device stuck again on a newer version replaces the item about the older one', async () => {
  const f = fixture();
  macIndex(f.dir, 34);
  const m = f.device('MacBook Pro', mac('2.1.135'), T0 + 72 * H);
  await checkUpdateHealth({ ...f, appDir: f.dir, now: T0 + 72 * H });
  f.report(m, mac('2.1.150'), T0 + 80 * H);
  await checkUpdateHealth({ ...f, appDir: f.dir, now: T0 + 80 * H });
  assert.deepEqual(f.inbox.list(1).items.map((x) => x.title), ['MacBook Pro is 19 versions behind']);
});
