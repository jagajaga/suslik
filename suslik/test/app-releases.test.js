// SPDX-License-Identifier: AGPL-3.0-only
// The apps' updates come from their GitHub releases (app-releases.js): what is taken, what is refused, and that the
// served files then match what the apps read.
import { test } from 'node:test';
import assert from 'node:assert/strict';
import crypto from 'node:crypto';
import fs from 'node:fs';
import os from 'node:os';
import path from 'node:path';
import { createAppReleases, edVerify, androidMeta, macMeta } from '../src/app-releases.js';
import { appBuilds } from '../src/updates.js';
import { readReleases } from '../src/update-health.js';
import { loadConfig } from './test-config.js';

const sha = (b) => crypto.createHash('sha256').update(b).digest('hex');
const { publicKey, privateKey } = crypto.generateKeyPairSync('ed25519');
const PUB = publicKey.export({ format: 'jwk' }).x;   // base64url of the 32 raw bytes
const PUB64 = Buffer.from(PUB, 'base64url').toString('base64');
const sign = (b) => crypto.sign(null, b, privateKey).toString('base64');

/** A fake GitHub: releases per repository, assets by id; counts requests and checks the token. */
function fakeGitHub () {
  const repos = {};
  const assets = new Map();
  const seen = [];
  let nextId = 1;
  const gh = {
    seen,
    token: null,
    release (repo, tag, files, extra = {}) {
      const list = (repos[repo] ||= []);
      list.unshift({ tag_name: tag, draft: false, prerelease: false, published_at: '2026-12-04T10:00:00Z', ...extra,
        assets: Object.entries(files).map(([name, body]) => { const id = nextId++; assets.set(id, Buffer.from(body)); return { id, name }; }) });
    },
    async fetch (url, opts = {}) {
      const h = opts.headers || {};
      seen.push({ url, auth: h.authorization || null });
      if (gh.token && h.authorization !== `Bearer ${gh.token}`) return new Response('{}', { status: 404 });
      let m = url.match(/\/repos\/([^/]+\/[^/]+)\/releases\?/);
      if (m) {
        // GitHub's pages: drafts and pre-releases count towards them like any release, newest first
        const q = new URL(url).searchParams;
        const per = Math.min(Number(q.get('per_page') || 30), 100);
        const page = Number(q.get('page') || 1);
        const body = JSON.stringify((repos[m[1]] || []).slice((page - 1) * per, page * per));
        const etag = `"${sha(body).slice(0, 16)}"`;
        if (h['if-none-match'] === etag) return new Response(null, { status: 304 });
        return new Response(body, { status: 200, headers: { etag } });
      }
      m = url.match(/\/releases\/assets\/(\d+)$/);
      if (m && assets.has(Number(m[1]))) return new Response(assets.get(Number(m[1])), { status: 200 });
      return new Response('not found', { status: 404 });
    },
  };
  return gh;
}

function setup (env = {}) {
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), 'suslik-rel-'));
  const config = loadConfig({ SUSLIK_APP_DIR: dir, SUSLIK_ANDROID_RELEASES_REPO: 'o/android', SUSLIK_MAC_RELEASES_REPO: 'o/mac',
    SUSLIK_MAC_ED_PUBLIC_KEY: PUB64, SUSLIK_RELEASES_TOKEN_FILE: path.join(dir, 'no-token'), ...env });
  const gh = fakeGitHub();
  const lines = [];
  const ch = { now: 'stable' };
  const rel = createAppReleases({ config, fetchImpl: gh.fetch, log: (l) => lines.push(l), channel: async () => ch.now });
  return { dir, config, gh, rel, lines, ch };
}

const apk = (n = 3000) => Buffer.concat([Buffer.from('PK\x03\x04'), crypto.randomBytes(n)]);
function androidRelease (gh, tag, code, body = apk(), over = {}) {
  const meta = { versionCode: code, versionName: tag.slice(1), sha256: sha(body), size: body.length, notes: [`note ${code}`], ...over };
  gh.release('o/android', tag, { 'suslik.apk': body, SHA256SUMS: `${sha(body)}  suslik.apk\n`, 'update.json': JSON.stringify(meta) });
  return body;
}
function macRelease (gh, version, build, body = apk(), over = {}) {
  const meta = { version, build, asset: `Suslik-${version}.zip`, length: body.length, edSignature: sign(body), minimumSystemVersion: '26.0', sha256: sha(body), notes: [`mac ${version}`], ...over };
  gh.release('o/mac', `v${version}`, { [`Suslik-${version}.zip`]: body, 'Suslik.zip': body, 'sparkle.json': JSON.stringify(meta) });
  return body;
}

test('the newest Android release is downloaded, checked and served as version.json + suslik.apk', async () => {
  const { dir, gh, rel } = setup();
  assert.deepEqual(await rel.sync(), { android: 'no release with update.json yet', mac: 'up to date' });
  gh.release('o/android', 'v1.0.0', { 'suslik.apk': apk() });   // from before update.json: ignored
  androidRelease(gh, 'v1.0.1', 5);
  const body = androidRelease(gh, 'v1.0.2', 6);
  const out = await rel.sync();
  assert.equal(out.android, 'published 1.0.2 (6) from v1.0.2');
  const v = JSON.parse(fs.readFileSync(path.join(dir, 'version.json'), 'utf8'));
  assert.deepEqual([v.versionCode, v.versionName, v.sha256, v.size, v.url, v.release], [6, '1.0.2', sha(body), body.length, 'app/suslik.apk', 'v1.0.2']);
  assert.deepEqual(fs.readFileSync(path.join(dir, 'suslik.apk')), body);
  assert.deepEqual(JSON.parse(fs.readFileSync(path.join(dir, 'notes.json'), 'utf8')).android.map((r) => r.notes), [['note 6']]);
  assert.equal(JSON.parse(fs.readFileSync(path.join(dir, 'notes.json'), 'utf8')).android[0].publishedAt, '2026-12-04T10:00:00.000Z',
    'the build\'s date is its GitHub release\'s');
  assert.equal((await rel.sync()).android, 'unchanged', 'an unchanged list (304) downloads nothing');
  assert.deepEqual(fs.readdirSync(dir).filter((n) => n.startsWith('.')), [], 'no temporary file left');
});

test('an APK that is not the file update.json and SHA256SUMS describe is refused, and the served one stays', async () => {
  const { dir, gh, rel } = setup();
  const good = androidRelease(gh, 'v1.0.1', 5);
  await rel.sync();
  gh.release('o/android', 'v1.0.2', { 'suslik.apk': apk(), 'update.json': JSON.stringify({ versionCode: 6, versionName: '1.0.2', sha256: sha(apk()), size: 3004, notes: [] }) });
  assert.match((await rel.sync()).android, /^error: v1\.0\.2: suslik\.apk is not the file update\.json describes/);
  const b = apk();
  gh.release('o/android', 'v1.0.3', { 'suslik.apk': b, SHA256SUMS: `${'0'.repeat(64)}  suslik.apk\n`, 'update.json': JSON.stringify({ versionCode: 7, versionName: '1.0.3', sha256: sha(b), size: b.length }) });
  assert.match((await rel.sync()).android, /SHA256SUMS disagrees/);
  assert.equal(JSON.parse(fs.readFileSync(path.join(dir, 'version.json'), 'utf8')).versionCode, 5);
  assert.deepEqual(fs.readFileSync(path.join(dir, 'suslik.apk')), good);
  assert.deepEqual(fs.readdirSync(dir).filter((n) => n.startsWith('.')), [], 'no temporary file left');
  // Settings ▸ Updates says the check failed (apps.android.problem), never the raw error
  assert.equal(appBuilds(dir).android.problem, 'check_failed');
  assert.ok(!fs.readFileSync(path.join(dir, 'problems.json'), 'utf8').includes('SHA256'));
});

test('a server never goes back to an older Android build than it serves', async () => {
  const { dir, gh, rel } = setup();
  fs.writeFileSync(path.join(dir, 'version.json'), JSON.stringify({ versionCode: 9, versionName: '2.0.0', sha256: 'a'.repeat(64) }));
  androidRelease(gh, 'v1.0.2', 6);
  assert.match((await rel.sync()).android, /^kept 2\.0\.0: newer than v1\.0\.2/);
  assert.equal(JSON.parse(fs.readFileSync(path.join(dir, 'version.json'), 'utf8')).versionCode, 9);
});

test('Mac releases become the appcast: newest five, signature checked against the pinned key, existing builds kept', async () => {
  const { dir, config, gh, rel } = setup();
  fs.mkdirSync(path.join(dir, 'mac'));
  // A build the server already had (from before releases were read): kept until five newer ones push it out.
  fs.writeFileSync(path.join(dir, 'mac', 'Suslik-0.9_1.zip'), 'PK');
  fs.writeFileSync(path.join(dir, 'mac', 'builds.json'), JSON.stringify([{ version: '0.9', build: 1, file: 'Suslik-0.9_1.zip', length: 2, edSignature: 'A'.repeat(88), minimumSystemVersion: '26.0', sha256: sha('PK'), pubDate: 'Tue, 01 Dec 2026 10:00:00 GMT' }]));
  const b2 = macRelease(gh, '1.0.0', 20261204100000);
  const out = await rel.sync();
  assert.equal(out.mac, 'published 1.0.0 (20261204100000)');
  const x = fs.readFileSync(path.join(dir, 'mac', 'appcast.xml'), 'utf8');
  assert.deepEqual([...x.matchAll(/<sparkle:version>(\d+)</g)].map((m) => Number(m[1])), [20261204100000, 1]);
  assert.ok(x.includes(`<enclosure url="${config.publicOrigin}${config.basePath}/app/mac/Suslik-1.0.0_20261204100000.zip" length="${b2.length}" type="application/octet-stream" sparkle:edSignature="${sign(b2)}"/>`), x);
  assert.deepEqual(fs.readFileSync(path.join(dir, 'mac', 'Suslik-1.0.0_20261204100000.zip')), b2);
  for (let i = 1; i <= 5; i++) macRelease(gh, `1.0.${i}`, 20261204100000 + i);
  await rel.sync();
  const kept = JSON.parse(fs.readFileSync(path.join(dir, 'mac', 'builds.json'), 'utf8')).map((b) => b.version);
  assert.deepEqual(kept, ['1.0.5', '1.0.4', '1.0.3', '1.0.2', '1.0.1']);
  assert.deepEqual(fs.readdirSync(path.join(dir, 'mac')).filter((n) => n.endsWith('.zip')).sort(), ['1', '2', '3', '4', '5'].map((i) => `Suslik-1.0.${i}_2026120410000${i}.zip`));
  assert.equal(JSON.parse(fs.readFileSync(path.join(dir, 'notes.json'), 'utf8')).mac[0].notes[0], 'mac 1.0.5');
  assert.equal(JSON.parse(fs.readFileSync(path.join(dir, 'notes.json'), 'utf8')).mac[0].publishedAt, '2026-12-04T10:00:00.000Z');
});

test('a Mac zip signed with another key, or not the bytes sparkle.json describes, is refused; the others still come in', async () => {
  const { dir, gh, rel } = setup();
  const other = crypto.generateKeyPairSync('ed25519').privateKey;
  const b = apk();
  macRelease(gh, '1.0.0', 100);
  macRelease(gh, '1.0.1', 101, b, { edSignature: crypto.sign(null, b, other).toString('base64') });
  macRelease(gh, '1.0.2', 102, apk(), { sha256: 'f'.repeat(64) });
  const out = await rel.sync();
  assert.match(out.mac, /v1\.0\.1: Suslik-1\.0\.1\.zip: the EdDSA signature does not verify with the pinned Sparkle key/);
  assert.match(out.mac, /v1\.0\.2: Suslik-1\.0\.2\.zip: SHA-256 differs/);
  assert.match(out.mac, /\(published 1\.0\.0\)$/);
  assert.deepEqual(JSON.parse(fs.readFileSync(path.join(dir, 'mac', 'builds.json'), 'utf8')).map((b) => b.build), [100]);
  assert.deepEqual(fs.readdirSync(path.join(dir, 'mac')).filter((n) => n.startsWith('.')), []);
});

test('drafts are never taken, nor pre-releases on the stable channel', async () => {
  const { dir, gh, rel } = setup();
  const b = apk();
  gh.release('o/android', 'v9.9.9', { 'suslik.apk': b, 'update.json': JSON.stringify({ versionCode: 99, versionName: '9.9.9', sha256: sha(b), size: b.length }) }, { draft: true });
  gh.release('o/android', 'v9.9.8', { 'suslik.apk': b, 'update.json': JSON.stringify({ versionCode: 98, versionName: '9.9.8', sha256: sha(b), size: b.length }) }, { prerelease: true });
  assert.equal((await rel.sync()).android, 'no release with update.json yet');
  assert.equal(fs.existsSync(path.join(dir, 'version.json')), false);
});

test('a read token is sent only when configured (private releases); none by default', async () => {
  const { gh, rel } = setup();
  await rel.sync();
  assert.ok(gh.seen.length && gh.seen.every((r) => r.auth === null));
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), 'suslik-tok-'));
  fs.writeFileSync(path.join(dir, 'releases-token'), 'tok-123\n', { mode: 0o600 });
  const s2 = setup({ SUSLIK_RELEASES_TOKEN_FILE: path.join(dir, 'releases-token') });
  s2.gh.token = 'tok-123';
  androidRelease(s2.gh, 'v1.0.0', 1);
  assert.equal((await s2.rel.sync()).android, 'published 1.0.0 (1) from v1.0.0');
});

test('off, or an app with no repository, reads nothing', async () => {
  const { gh, rel } = setup({ SUSLIK_MAC_RELEASES_REPO: '' });
  assert.deepEqual(Object.keys(await rel.sync()), ['android']);
  assert.ok(gh.seen.every((r) => r.url.includes('/o/android/')));
  const off = setup({ SUSLIK_APP_RELEASES: 'off' });
  off.rel.start()();
  assert.equal(off.gh.seen.length, 0);
});

test('the metadata checks and the signature check refuse what they should', () => {
  const b = apk();
  assert.ok(edVerify(PUB64, b, sign(b)));
  assert.ok(!edVerify(PUB64, apk(), sign(b)));
  assert.ok(!edVerify('short', b, sign(b)));
  assert.throws(() => androidMeta({ versionCode: 1, versionName: '1/../2', sha256: sha(b), size: 5000 }), /versionName/);
  assert.throws(() => androidMeta({ versionCode: 0, versionName: '1', sha256: sha(b), size: 5000 }), /versionCode/);
  assert.throws(() => macMeta({ version: '1', build: 1, asset: '../x.zip', length: 1, edSignature: sign(b), sha256: sha(b) }), /asset/);
  assert.throws(() => macMeta({ version: '1', build: 1, asset: 'x.zip', length: 1, edSignature: 'x', sha256: sha(b) }), /edSignature/);
  assert.equal(macMeta({ version: '1', build: 1, asset: 'x.zip', length: 1, edSignature: sign(b), sha256: sha(b) }).minimumSystemVersion, '26.0');
});

/** CI's draft releases (emulator APKs, captures) on top of the list, as in suslik-android, December 2026. */
function ciDrafts (gh, repo, n) {
  for (let i = 0; i < n; i++) gh.release(repo, `emulator-apk-branch-${i}`, { 'suslik-emulator.apk': 'x' }, { draft: true, published_at: null });
}

test('the newest Android release is found behind pages of CI drafts and pre-releases, and only as far as needed', async () => {
  const { dir, gh, rel } = setup({ SUSLIK_MAC_RELEASES_REPO: '' });
  ciDrafts(gh, 'o/android', 150);   // older ones: a fourth page, never read
  androidRelease(gh, 'v2.1.98', 98);
  const body = androidRelease(gh, 'v2.1.101', 101);
  ciDrafts(gh, 'o/android', 230);   // the first two pages of 100 hold no release that is out
  gh.release('o/android', 'v2.2.0-rc1', { 'suslik.apk': apk() }, { prerelease: true });
  assert.equal((await rel.sync()).android, 'published 2.1.101 (101) from v2.1.101');
  assert.deepEqual(fs.readFileSync(path.join(dir, 'suslik.apk')), body);
  const lists = gh.seen.filter((r) => r.url.includes('/releases?'));
  assert.deepEqual(lists.map((r) => new URL(r.url).searchParams.get('page')), ['1', '2', '3'], 'stops at the page with the release');
  gh.seen.length = 0;
  assert.equal((await rel.sync()).android, 'unchanged', 'unchanged pages (304) download nothing');
  assert.equal(gh.seen.length, 3);
  ciDrafts(gh, 'o/android', 1);   // a new draft shifts every page: read again, nothing new to take
  assert.equal((await rel.sync()).android, 'up to date (2.1.101)');
});

test('Mac builds are found behind pages of CI drafts too: the newest five', async () => {
  const { dir, gh, rel } = setup({ SUSLIK_ANDROID_RELEASES_REPO: '' });
  for (let i = 1; i <= 6; i++) { macRelease(gh, `1.0.${i}`, 100 + i); ciDrafts(gh, 'o/mac', 40); }
  await rel.sync();
  assert.deepEqual(JSON.parse(fs.readFileSync(path.join(dir, 'mac', 'builds.json'), 'utf8')).map((b) => b.build), [106, 105, 104, 103, 102]);
});

test('a list of nothing but drafts is read for at most ten pages', async () => {
  const { gh, rel } = setup({ SUSLIK_MAC_RELEASES_REPO: '' });
  androidRelease(gh, 'v1.0.0', 1);
  ciDrafts(gh, 'o/android', 1000);
  assert.equal((await rel.sync()).android, 'no release with update.json yet');
  assert.equal(gh.seen.filter((r) => r.url.includes('/releases?')).length, 10);
});

test('every installable release seen is kept in the release index, beyond the five builds served', async () => {
  const { dir, gh, rel } = setup();
  for (let i = 1; i <= 7; i++) macRelease(gh, `1.0.${i}`, 20261204100000 + i);
  gh.release('o/mac', 'captures-some-branch', { 'x.png': 'x' });   // not an app release
  androidRelease(gh, 'v2.0.1', 11);
  androidRelease(gh, 'v2.0.2', 12);
  await rel.sync();
  const index = readReleases(dir);
  assert.deepEqual(index.mac.map((r) => r.version), ['1.0.7', '1.0.6', '1.0.5', '1.0.4', '1.0.3', '1.0.2', '1.0.1']);
  assert.deepEqual(index.android.map((r) => r.version), ['2.0.2', '2.0.1']);
  assert.equal(index.mac[0].publishedAt, Date.parse('2026-12-04T10:00:00Z') / 1000);
});

test('an upstream server takes the pre-releases too; switching back keeps what it serves (never goes back)', async () => {
  const { dir, gh, rel, ch } = setup();
  androidRelease(gh, 'v2.1.1', 11);
  const pre = apk();
  gh.release('o/android', 'v2.1.2', { 'suslik.apk': pre, 'update.json': JSON.stringify({ versionCode: 12, versionName: '2.1.2', sha256: sha(pre), size: pre.length }) }, { prerelease: true });
  await rel.sync();
  assert.equal(JSON.parse(fs.readFileSync(path.join(dir, 'version.json'))).versionCode, 11, 'stable: the full release');
  ch.now = 'upstream';
  await rel.sync();
  assert.equal(JSON.parse(fs.readFileSync(path.join(dir, 'version.json'))).versionCode, 12, 'upstream: the pre-release, at once');
  ch.now = 'stable';
  assert.match((await rel.sync()).android, /kept 2\.1\.2/);
  ch.now = null;   // a connector that does not answer keeps the channel
  assert.notEqual((await rel.sync()).android, undefined);
});

function expAndroidRelease (gh, tag, code, body = apk(), opts = { prerelease: true }) {
  const meta = { versionCode: code, versionName: tag.replace(/^exp-/, ''), sha256: sha(body), size: body.length, notes: [`exp ${code}`] };
  gh.release('o/android', tag, { 'suslik-exp.apk': body, SHA256SUMS: `${sha(body)}  suslik-exp.apk\n`, 'update-exp.json': JSON.stringify(meta) }, opts);
  return body;
}
function expMacRelease (gh, version, build, body = apk()) {
  const meta = { version, build, asset: `SuslikExp-${version}_${build}.zip`, length: body.length, edSignature: sign(body), minimumSystemVersion: '26.0', sha256: sha(body), notes: [] };
  gh.release('o/mac', `exp-${version}`, { [`SuslikExp-${version}_${build}.zip`]: body, 'sparkle-exp.json': JSON.stringify(meta) }, { prerelease: true });
  return body;
}

test('an experimental instance serves only the exp- releases, by their own asset names, whatever the channel says', async () => {
  const { dir, gh, rel, ch } = setup({ SUSLIK_APP_CHANNEL: 'experimental' });
  ch.now = 'stable';                        // the update channel has no say here
  androidRelease(gh, 'v2.1.5', 15);         // the normal app's, newer and a full release: never taken
  const body = expAndroidRelease(gh, 'exp-2.1.4', 14);
  macRelease(gh, '2.1.5', 20261210000005);
  expMacRelease(gh, '2.1.4', 20261210000004);
  expAndroidRelease(gh, 'v2.1.8', 18);    // the experimental names under another tag: not an experimental release
  gh.release('o/android', 'exp-2.1.6', { 'suslik.apk': apk(), 'update.json': JSON.stringify({ versionCode: 16, versionName: '2.1.6', sha256: '0'.repeat(64), size: 3004 }) }, { prerelease: true });
  const out = await rel.sync();
  assert.match(out.android, /published 2\.1\.4 \(14\) from exp-2\.1\.4/);
  assert.equal(JSON.parse(fs.readFileSync(path.join(dir, 'version.json'))).versionCode, 14);
  assert.deepEqual(fs.readFileSync(path.join(dir, 'suslik.apk')), body);
  const builds = JSON.parse(fs.readFileSync(path.join(dir, 'mac', 'builds.json')));
  assert.deepEqual(builds.map((b) => b.build), [20261210000004]);
});

test('a normal server never takes an experimental build, on either channel', async () => {
  const { dir, gh, rel, ch } = setup();
  androidRelease(gh, 'v2.1.1', 11);
  expAndroidRelease(gh, 'exp-2.1.9', 19);
  expMacRelease(gh, '2.1.9', 20261210000009);
  for (const now of ['stable', 'upstream']) {
    ch.now = now;
    const out = await rel.sync();
    assert.equal(JSON.parse(fs.readFileSync(path.join(dir, 'version.json'))).versionCode, 11, now);
    assert.equal(out.mac === 'unchanged' || /up to date/.test(out.mac), true, now);
    assert.equal(fs.existsSync(path.join(dir, 'mac', 'builds.json')), false, now);
  }
});

test('an experimental APK that is not what update-exp.json and SHA256SUMS say is refused', async () => {
  const { gh, rel } = setup({ SUSLIK_APP_CHANNEL: 'experimental' });
  const b = apk();
  gh.release('o/android', 'exp-2.1.7', { 'suslik-exp.apk': b, SHA256SUMS: `${'0'.repeat(64)}  suslik-exp.apk\n`, 'update-exp.json': JSON.stringify({ versionCode: 17, versionName: '2.1.7', sha256: sha(b), size: b.length }) }, { prerelease: true });
  assert.match((await rel.sync()).android, /error: exp-2\.1\.7: SHA256SUMS disagrees with update-exp\.json/);
});
