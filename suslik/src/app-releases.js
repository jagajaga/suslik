// SPDX-License-Identifier: AGPL-3.0-only

// The apps' updates come from the apps' public GitHub releases, for every server alike: this server reads them at
// start and every few minutes, checks what it downloads, and serves it to its own apps from /app/ (the APK and
// version.json for Android, the zips and the Sparkle appcast for the Mac). Nothing is ever pushed to a server.
//
//   Android (suslik-android): the newest release with `update.json` {versionCode, versionName, sha256, size, notes}
//     and `suslik.apk`. The APK must have that size and SHA-256, and SHA256SUMS (when the release has one) must agree.
//     Android itself refuses an update signed by another key than the installed app's.
//   Mac (suslik-mac): the newest releases (up to MAC_KEEP) with `sparkle.json` {version, build, asset, length,
//     edSignature, minimumSystemVersion, sha256, notes}. The zip must have that length and SHA-256, and its EdDSA
//     signature must verify with the pinned Sparkle key (SUSLIK_MAC_ED_PUBLIC_KEY), as the app itself will check.
//
// Channel: a stable server reads full releases only; an upstream one (UPDATE_CHANNEL=upstream, docs/UPDATES.md
// "Channels") reads the pre-releases too, which every build of main publishes. `channel()` says which, at every check.
// An experimental instance (SUSLIK_APP_CHANNEL=experimental, docs/CHANNELS.md) serves the separate "Suslik Exp" apps:
// it reads only the pre-releases tagged `exp-…`, and only their own asset names (`update-exp.json` and `suslik-exp.apk`,
// `sparkle-exp.json`), which no other server reads, so an experimental build never reaches a normal app.
//
// Settings: SUSLIK_APP_RELEASES=off turns it off; SUSLIK_ANDROID_RELEASES_REPO / SUSLIK_MAC_RELEASES_REPO name the
// repositories (owner/name, empty = that app off); SUSLIK_RELEASES_TOKEN(_FILE) is a read-only token for releases
// that are not public; SUSLIK_APP_RELEASES_EVERY_S the interval. GitHub sees this server's address and nothing else.
import crypto from 'node:crypto';
import fs from 'node:fs';
import path from 'node:path';
import { Readable } from 'node:stream';
import { pipeline } from 'node:stream/promises';
import { MAC_KEEP, ZIP_NAME, renderAppcast } from './mac-updates.js';
import { APP_PROBLEMS_FILE, recordAppNotes } from './updates.js';
import { recordReleases } from './update-health.js';

const MAX_META = 64 * 1024;
const MAX_APK = 512 * 1024 * 1024;
const MAX_ZIP = 1024 * 1024 * 1024;
const HEX64 = /^[0-9a-f]{64}$/;
const VERSION = /^[\w.+-]{1,40}$/;
const SIGNATURE = /^[A-Za-z0-9+/]{40,200}={0,2}$/;
const MACOS = /^\d+(\.\d+){0,2}$/;
const RELEASE_PAGE = 100;    // releases per page of GitHub's list (its maximum)
const RELEASE_PAGES = 10;    // at most this many pages per check
/** The release assets an app's builds are read from: the normal apps', or the experimental apps' (docs/CHANNELS.md). */
export const ASSETS = {
  normal: { androidMeta: 'update.json', apk: 'suslik.apk', mac: 'sparkle.json' },
  experimental: { androidMeta: 'update-exp.json', apk: 'suslik-exp.apk', mac: 'sparkle-exp.json' },
};
const EXPERIMENTAL_TAG = /^exp-[\w.+-]+$/;

const writeAtomic = (file, data) => {
  const tmp = path.join(path.dirname(file), `.${path.basename(file)}.${process.pid}.tmp`);
  fs.writeFileSync(tmp, data, { mode: 0o644 });
  fs.renameSync(tmp, file);
};
const readJson = (file) => { try { return JSON.parse(fs.readFileSync(file, 'utf8')); } catch { return null; } };
const notesOf = (n) => (Array.isArray(n) ? n.filter((l) => typeof l === 'string') : []);

/** Checks `update.json` of an Android release; returns the fields kept, or throws. */
export function androidMeta (m) {
  if (!m || typeof m !== 'object') throw new Error('update.json is not an object');
  const { versionCode, versionName, sha256, size } = m;
  if (!Number.isSafeInteger(versionCode) || versionCode <= 0) throw new Error('update.json: bad versionCode');
  if (typeof versionName !== 'string' || !VERSION.test(versionName)) throw new Error('update.json: bad versionName');
  if (typeof sha256 !== 'string' || !HEX64.test(sha256)) throw new Error('update.json: bad sha256');
  if (!Number.isSafeInteger(size) || size < 1024 || size > MAX_APK) throw new Error('update.json: bad size');
  return { versionCode, versionName, sha256, size, notes: notesOf(m.notes) };
}

/** Checks `sparkle.json` of a Mac release; returns the fields kept, or throws. */
export function macMeta (m) {
  if (!m || typeof m !== 'object') throw new Error('sparkle.json is not an object');
  const { version, build, asset, length, edSignature, sha256 } = m;
  const minimumSystemVersion = m.minimumSystemVersion ?? '26.0';
  if (typeof version !== 'string' || !/^[\w.]{1,40}$/.test(version)) throw new Error('sparkle.json: bad version');
  if (!Number.isSafeInteger(build) || build <= 0) throw new Error('sparkle.json: bad build');
  if (typeof asset !== 'string' || !/^[\w.-]{1,100}\.zip$/.test(asset)) throw new Error('sparkle.json: bad asset');
  if (!Number.isSafeInteger(length) || length <= 0 || length > MAX_ZIP) throw new Error('sparkle.json: bad length');
  if (typeof edSignature !== 'string' || !SIGNATURE.test(edSignature)) throw new Error('sparkle.json: bad edSignature');
  if (typeof sha256 !== 'string' || !HEX64.test(sha256)) throw new Error('sparkle.json: bad sha256');
  if (typeof minimumSystemVersion !== 'string' || !MACOS.test(minimumSystemVersion)) throw new Error('sparkle.json: bad minimumSystemVersion');
  return { version, build, asset, length, edSignature, sha256, minimumSystemVersion, notes: notesOf(m.notes) };
}

/** Whether `signature` (base64) is a valid Ed25519 signature of `data` under `publicKey` (base64 of the 32 raw bytes,
 *  Sparkle's SUPublicEDKey). */
export function edVerify (publicKey, data, signature) {
  const raw = Buffer.from(String(publicKey || ''), 'base64');
  if (raw.length !== 32) return false;
  try {
    const key = crypto.createPublicKey({ key: { kty: 'OKP', crv: 'Ed25519', x: raw.toString('base64url') }, format: 'jwk' });
    return crypto.verify(null, data, key, Buffer.from(signature, 'base64'));
  } catch { return false; }
}

/** Puts a checked APK (at `tmp`, removed or moved) in place: the APK first, then the manifest that points at it, so a
 *  client never sees a version without its file. */
export function storeAndroid (appDir, meta, tmp, { publishedAt = new Date().toISOString(), release = null } = {}) {
  fs.mkdirSync(appDir, { recursive: true });
  fs.renameSync(tmp, path.join(appDir, 'suslik.apk'));
  const manifest = { versionCode: meta.versionCode, versionName: meta.versionName, sha256: meta.sha256, size: meta.size,
    publishedAt, url: 'app/suslik.apk', ...(release ? { release } : {}) };
  writeAtomic(path.join(appDir, 'version.json'), JSON.stringify(manifest));
  recordAppNotes(appDir, 'android', { version: meta.versionName, build: meta.versionCode, notes: meta.notes, publishedAt });
  return manifest;
}

/** Adds checked Mac builds ({...macMeta, tmp, pubDate}) and rewrites the build list and the appcast: zips first, then
 *  the appcast that points at them; the newest MAC_KEEP are kept, older zips removed. */
export function storeMac (appDir, builds, base) {
  const dir = path.join(appDir, 'mac');
  fs.mkdirSync(dir, { recursive: true });
  let list = readJson(path.join(dir, 'builds.json'));
  if (!Array.isArray(list)) list = [];
  for (const b of builds) {
    const entry = { version: b.version, build: b.build, file: `Suslik-${b.version}_${b.build}.zip`, length: b.length,
      edSignature: b.edSignature, minimumSystemVersion: b.minimumSystemVersion, sha256: b.sha256, pubDate: b.pubDate };
    fs.renameSync(b.tmp, path.join(dir, entry.file));
    list = [entry, ...list.filter((x) => x.build !== b.build)];
  }
  const kept = list.sort((a, b) => b.build - a.build).slice(0, MAC_KEEP);
  writeAtomic(path.join(dir, 'builds.json'), JSON.stringify(kept, null, 2));
  writeAtomic(path.join(dir, 'appcast.xml'), renderAppcast(kept, base));
  const keep = new Set(kept.map((b) => b.file));
  for (const name of fs.readdirSync(dir)) if (ZIP_NAME.test(name) && !keep.has(name)) fs.rmSync(path.join(dir, name), { force: true });
  // Oldest first, so the newest build's notes end up first.
  for (const b of [...builds].sort((x, y) => x.build - y.build)) {
    if (keep.has(`Suslik-${b.version}_${b.build}.zip`)) recordAppNotes(appDir, 'mac', { version: b.version, build: b.build, notes: b.notes, publishedAt: b.pubDate });
  }
  return kept;
}

export function createAppReleases ({ config, fetchImpl = globalThis.fetch, log = () => {}, channel = async () => 'stable' }) {
  const rc = config.appReleases;
  const api = rc.api.replace(/\/+$/, '');
  const pages = new Map();   // per page of a releases list: its ETag and releases, so unchanged pages cost no rate limit
  const base = () => config.publicOrigin + config.basePath;
  let running = null;
  const experimental = rc.channel === 'experimental';
  const N = experimental ? ASSETS.experimental : ASSETS.normal;
  let upstream = experimental;   // the channel of the last check: pre-releases count too (always, for experimental)
  /** An experimental instance takes only `exp-…` releases; any other server takes every one but those (by their names). */
  const ofChannel = (x) => !experimental || EXPERIMENTAL_TAG.test(x.tag_name);

  const headers = (accept) => ({ accept, 'user-agent': 'suslik-server', 'x-github-api-version': '2022-11-28',
    ...(rc.token ? { authorization: `Bearer ${rc.token}` } : {}) });

  /** The repository's published releases of this server's channel (no drafts; pre-releases on upstream), newest first, read page by page until
   *  `enough(list)` or the list ends (at most RELEASE_PAGES pages); null when every page read is unchanged since the
   *  last remembered read. Drafts count towards GitHub's pages: CI's draft releases can fill the first ones. */
  async function releases (repo, enough) {
    const list = [];
    const fresh = [];
    for (let page = 1; page <= RELEASE_PAGES; page++) {
      const url = `${api}/repos/${repo}/releases?per_page=${RELEASE_PAGE}&page=${page}`;
      const seen = pages.get(url);
      const r = await fetchImpl(url, { headers: { ...headers('application/vnd.github+json'), ...(seen ? { 'if-none-match': seen.etag } : {}) } });
      let got = seen;
      if (!(r.status === 304 && seen)) {
        if (!r.ok) throw new Error(`${repo}: releases HTTP ${r.status}`);
        const raw = await r.json();
        if (!Array.isArray(raw)) throw new Error(`${repo}: releases: not a list`);
        got = { etag: r.headers.get('etag'), count: raw.length, list: raw.filter(published).map(slim) };
        fresh.push([url, got]);
      }
      list.push(...got.list.filter((x) => (upstream || !x.prerelease) && ofChannel(x)));
      if (got.count < RELEASE_PAGE || enough(list)) break;
    }
    return fresh.length ? { list, fresh } : null;
  }
  const published = (x) => x && !x.draft && Array.isArray(x.assets);
  const slim = (x) => ({ tag_name: x.tag_name, published_at: x.published_at, prerelease: Boolean(x.prerelease),
    assets: x.assets.filter((a) => a && typeof a.name === 'string').map((a) => ({ id: a.id, name: a.name })) });
  const remember = (repo, got) => { for (const [url, p] of got?.fresh || []) if (p.etag) pages.set(url, p); };
  const asset = (rel, name) => rel.assets.find((a) => a.name === name);

  /** An asset's bytes through the API (works for private releases too), at most `max`. */
  async function fetchAsset (repo, a, max) {
    if (!Number.isSafeInteger(a.id)) throw new Error(`${repo}: asset ${a.name} has no id`);
    const r = await fetchImpl(`${api}/repos/${repo}/releases/assets/${a.id}`, { headers: headers('application/octet-stream'), redirect: 'follow' });
    if (!r.ok || !r.body) throw new Error(`${repo}: ${a.name} HTTP ${r.status}`);
    if (Number(r.headers.get('content-length')) > max) throw new Error(`${repo}: ${a.name} is larger than ${max} bytes`);
    return r;
  }
  async function fetchJson (repo, a) {
    const r = await fetchAsset(repo, a, MAX_META);
    const buf = Buffer.from(await r.arrayBuffer());
    if (buf.length > MAX_META) throw new Error(`${repo}: ${a.name} is too large`);
    return JSON.parse(buf.toString('utf8'));
  }
  /** Streams an asset to a temporary file in `dir`; returns { tmp, size, sha256 }. The caller removes or moves it. */
  async function download (repo, a, dir, max) {
    fs.mkdirSync(dir, { recursive: true });
    const r = await fetchAsset(repo, a, max);
    const tmp = path.join(dir, `.download-${process.pid}-${Date.now()}-${crypto.randomBytes(4).toString('hex')}`);
    const hash = crypto.createHash('sha256');
    let size = 0;
    const body = Readable.fromWeb(r.body);
    body.on('data', (c) => {
      hash.update(c); size += c.length;
      if (size > max) body.destroy(new Error(`${repo}: ${a.name} is larger than ${max} bytes`));
    });
    try {
      await pipeline(body, fs.createWriteStream(tmp, { mode: 0o644 }));
    } catch (e) { fs.rmSync(tmp, { force: true }); throw e; }
    return { tmp, size, sha256: hash.digest('hex') };
  }

  async function syncAndroid () {
    const repo = rc.androidRepo;
    const usable = (x) => asset(x, N.androidMeta) && asset(x, N.apk);
    const got = await releases(repo, (list) => list.some(usable));
    if (!got) return 'unchanged';
    recordReleases(config.appDir, 'android', got.list.filter(usable));
    const rel = got.list.find(usable);
    if (!rel) { remember(repo, got); return `no release with ${N.androidMeta} yet`; }
    const meta = androidMeta(await fetchJson(repo, asset(rel, N.androidMeta)));
    const have = readJson(path.join(config.appDir, 'version.json'));
    if (have && have.versionCode >= meta.versionCode && (have.versionCode > meta.versionCode || have.sha256 === meta.sha256)) {
      remember(repo, got);
      return have.versionCode > meta.versionCode ? `kept ${have.versionName}: newer than ${rel.tag_name}` : `up to date (${meta.versionName})`;
    }
    const sums = asset(rel, 'SHA256SUMS');
    if (sums) {
      const r = await fetchAsset(repo, sums, MAX_META);
      const line = (await r.text()).split('\n').map((l) => l.trim().split(/\s+\*?/)).find(([, name]) => name === N.apk);
      if (!line || line[0] !== meta.sha256) throw new Error(`${rel.tag_name}: SHA256SUMS disagrees with ${N.androidMeta}`);
    }
    const d = await download(repo, asset(rel, N.apk), config.appDir, MAX_APK);
    if (d.size !== meta.size || d.sha256 !== meta.sha256) {
      fs.rmSync(d.tmp, { force: true });
      throw new Error(`${rel.tag_name}: ${N.apk} is not the file ${N.androidMeta} describes (size ${d.size}, sha256 ${d.sha256.slice(0, 12)})`);
    }
    storeAndroid(config.appDir, meta, d.tmp, { publishedAt: rel.published_at || new Date().toISOString(), release: rel.tag_name });
    remember(repo, got);
    return `published ${meta.versionName} (${meta.versionCode}) from ${rel.tag_name}`;
  }

  async function syncMac () {
    const repo = rc.macRepo;
    const usable = (x) => asset(x, N.mac);
    const got = await releases(repo, (list) => list.filter(usable).length >= MAC_KEEP);
    if (!got) return 'unchanged';
    recordReleases(config.appDir, 'mac', got.list.filter(usable));
    const have = readJson(path.join(config.appDir, 'mac', 'builds.json'));
    const known = new Set((Array.isArray(have) ? have : []).map((b) => `${b.build}:${b.sha256}`));
    const fresh = [];
    const errors = [];
    for (const rel of got.list.filter(usable).slice(0, MAC_KEEP)) {
      try {
        const meta = macMeta(await fetchJson(repo, asset(rel, N.mac)));
        if (known.has(`${meta.build}:${meta.sha256}`)) continue;
        const a = asset(rel, meta.asset);
        if (!a) throw new Error(`${rel.tag_name}: no asset ${meta.asset}`);
        const d = await download(repo, a, path.join(config.appDir, 'mac'), MAX_ZIP);
        const fail = d.size !== meta.length ? `length ${d.size}, ${N.mac} says ${meta.length}`
          : d.sha256 !== meta.sha256 ? `SHA-256 differs from ${N.mac}`
            : !edVerify(rc.macPublicKey, fs.readFileSync(d.tmp), meta.edSignature) ? 'the EdDSA signature does not verify with the pinned Sparkle key' : null;
        if (fail) { fs.rmSync(d.tmp, { force: true }); throw new Error(`${rel.tag_name}: ${meta.asset}: ${fail}`); }
        fresh.push({ ...meta, tmp: d.tmp, pubDate: new Date(rel.published_at || Date.now()).toUTCString() });
      } catch (e) { errors.push(e.message); }
    }
    if (fresh.length) storeMac(config.appDir, fresh, base());
    if (errors.length) throw new Error(errors.join('; ') + (fresh.length ? ` (published ${fresh.map((b) => b.version).join(', ')})` : ''));
    remember(repo, got);
    return fresh.length ? `published ${fresh.map((b) => `${b.version} (${b.build})`).join(', ')}` : 'up to date';
  }

  /** Keeps why an app's builds may be old for Settings ▸ Updates (`apps.<app>.problem`): set while its last check
   *  failed, cleared by the next one that works. The error itself stays in the log. */
  function noteProblem (app, failed) {
    const file = path.join(config.appDir, APP_PROBLEMS_FILE);
    const all = readJson(file) || {};
    if (!failed && !all[app]) return;
    if (failed) all[app] = { problem: 'check_failed', at: Math.floor(Date.now() / 1000) };
    else delete all[app];
    try {
      fs.mkdirSync(config.appDir, { recursive: true });
      const tmp = `${file}.${process.pid}.tmp`;
      fs.writeFileSync(tmp, JSON.stringify(all));
      fs.renameSync(tmp, file);
    } catch (e) {
      log(`app releases: ${app}: the problem could not be kept: ${e.message}`);
    }
  }

  /** One pass over both apps; never throws (each app's outcome is logged). */
  async function sync () {
    if (running) return running;
    running = (async () => {
      const out = {};
      // the channel now (a connector that does not answer keeps the last one); a switch reads every page again
      const ch = await Promise.resolve().then(channel).catch(() => null);
      if (!experimental && (ch === 'upstream' || ch === 'stable') && (ch === 'upstream') !== upstream) {
        upstream = ch === 'upstream';
        pages.clear();
        log(`app releases: channel ${ch}`);
      }
      for (const [app, repo, fn] of [['android', rc.androidRepo, syncAndroid], ['mac', rc.macRepo, syncMac]]) {
        if (!repo) continue;
        try {
          out[app] = await fn();
          if (out[app] !== 'unchanged') log(`app releases: ${app}: ${out[app]}`);
          noteProblem(app, false);
        } catch (e) {
          out[app] = `error: ${e.message}`;
          log(`app releases: ${app}: ${e.message}`);
          noteProblem(app, true);
        }
      }
      return out;
    })().finally(() => { running = null; });
    return running;
  }

  /** Reads now, then every `everyMs`. Returns a stop function. */
  function start () {
    if (!rc.enabled) return () => {};
    const first = setTimeout(() => sync(), 5_000);
    const every = setInterval(() => sync(), rc.everyMs);
    first.unref?.(); every.unref?.();
    return () => { clearTimeout(first); clearInterval(every); };
  }

  return { sync, start, syncAndroid, syncMac };
}
