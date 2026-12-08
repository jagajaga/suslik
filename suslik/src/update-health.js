// SPDX-License-Identifier: AGPL-3.0-only

// Whether each signed-in app is keeping up with its releases. An app that stops updating says nothing by itself (a Mac
// sat on one build for dozens of releases without anyone noticing), so the server, which knows every device's last
// reported version (/api/v1/devices/diagnostics) and every published release of the apps (app-releases.js), says it:
// in Settings ▸ Updates (`devices` of GET /api/v1/updates), in the device's own app, and once in the Inbox.
//
// "stuck" is judged on what the device itself last reported, never on silence: releases newer than its version that
// were already out when it reported. More than STUCK_RELEASES of them, or the oldest of them out for more than
// STUCK_SECONDS by then, and it is stuck. A device that is behind but has not been seen since the newer release came
// out is only "behind": it may simply be switched off.
import fs from 'node:fs';
import path from 'node:path';

export const RELEASES_FILE = 'releases.json';
export const STUCK_RELEASES = 2;
export const STUCK_SECONDS = 24 * 3600;
const KEEP = 400;
const TAG = /^v?(\d+(?:\.\d+){1,3})$/;
const APPS = ['android', 'mac'];

const readJson = (file) => { try { return JSON.parse(fs.readFileSync(file, 'utf8')); } catch { return null; } };

/** "2.1.10" after "2.1.9": by numbers, a leading "v" ignored, missing parts zero; anything after the numbers ignored. */
export function compareVersions (a, b) {
  const parts = (s) => String(s ?? '').replace(/^[vV]/, '').split(/[^\d.]/)[0].split('.').map((x) => Number.parseInt(x, 10) || 0);
  const x = parts(a), y = parts(b);
  for (let i = 0; i < Math.max(x.length, y.length); i++) {
    const l = x[i] ?? 0, r = y[i] ?? 0;
    if (l !== r) return l < r ? -1 : 1;
  }
  return 0;
}

/** Adds an app's published releases ({tag_name, published_at} from GitHub, installable ones only) to the index of every
 *  release it ever saw, newest first: the apps' own lists keep only the last few builds, which cannot say "34 behind". */
export function recordReleases (appDir, app, releases) {
  if (!APPS.includes(app)) return;
  const file = path.join(appDir, RELEASES_FILE);
  const all = readJson(file) || {};
  const byVersion = new Map((Array.isArray(all[app]) ? all[app] : []).filter((r) => r && r.version).map((r) => [r.version, r]));
  let changed = false;
  for (const r of releases || []) {
    const m = TAG.exec(String(r?.tag_name ?? ''));
    const at = Date.parse(r?.published_at);
    if (!m || !Number.isFinite(at)) continue;
    const entry = { version: m[1], publishedAt: Math.floor(at / 1000) };
    const had = byVersion.get(entry.version);
    // The first publication counts: a release published again later (a repository moved) was out since the first.
    if (had && had.publishedAt <= entry.publishedAt) continue;
    byVersion.set(entry.version, entry);
    changed = true;
  }
  if (!changed) return;
  const list = [...byVersion.values()].sort((a, b) => compareVersions(b.version, a.version)).slice(0, KEEP);
  fs.mkdirSync(appDir, { recursive: true });
  const tmp = path.join(appDir, `.${RELEASES_FILE}.${process.pid}.tmp`);
  fs.writeFileSync(tmp, JSON.stringify({ ...all, [app]: list }));
  fs.renameSync(tmp, file);
}

/** The index: {android: [...], mac: [...]}, each newest first ({version, publishedAt} in seconds). */
export function readReleases (appDir) {
  const all = (appDir && readJson(path.join(appDir, RELEASES_FILE))) || {};
  const out = {};
  for (const app of APPS) {
    out[app] = (Array.isArray(all[app]) ? all[app] : [])
      .filter((r) => r && TAG.test(String(r.version)) && Number.isSafeInteger(r.publishedAt));
  }
  return out;
}

/** Which app a device runs, from its report: the Mac says platform "macOS", the phone app its Android SDK. */
export function platformOf (report) {
  const p = String(report?.files?.platform ?? report?.updates?.platform ?? '').toLowerCase();
  if (p === 'macos') return 'mac';
  if (p === 'ios' || p === 'ipados') return 'ios';
  if (p === 'android' || Number.isFinite(report?.androidSdk)) return 'android';
  return null;
}

const str = (v, max = 200) => (typeof v === 'string' && v.trim() ? v.replace(/[\u0000-\u001f]+/g, ' ').trim().slice(0, max) : null);

/** What the app said about its own update check (the `updates` section of its report), or null. */
export function updateReport (report) {
  const u = report?.updates;
  if (!u || typeof u !== 'object') return null;
  return {
    checkedAt: Number.isFinite(u.checkedAt) && u.checkedAt > 0 ? Math.floor(u.checkedAt) : null,
    problem: str(u.problem),
    pending: typeof u.pending === 'boolean' ? u.pending : null,
    available: str(u.available, 40),
  };
}

/**
 * One device's standing: {latest, behind, behindSince, state}. `releases` is its app's index, newest first.
 * state: current (nothing newer), behind (newer exists), stuck (see the head of this file), unknown (no version, or an
 * app whose releases this server does not track).
 */
export function standing ({ version, reportedAt, releases }) {
  const latest = releases?.[0]?.version ?? null;
  if (!version || !latest) return { latest, behind: 0, behindSince: null, state: 'unknown' };
  const newer = releases.filter((r) => compareVersions(r.version, version) > 0);
  if (!newer.length) return { latest, behind: 0, behindSince: null, state: 'current' };
  const behindSince = Math.min(...newer.map((r) => r.publishedAt));
  const seen = Number.isFinite(reportedAt) ? newer.filter((r) => r.publishedAt <= reportedAt) : [];
  const oldestSeen = seen.length ? Math.min(...seen.map((r) => r.publishedAt)) : null;
  const stuck = seen.length > STUCK_RELEASES || (oldestSeen != null && reportedAt - oldestSeen > STUCK_SECONDS);
  return { latest, behind: newer.length, behindSince, state: stuck ? 'stuck' : 'behind' };
}

/** Every signed-in device of `userId` with its update standing (the `devices` of GET /api/v1/updates). */
export function deviceUpdates (db, userId, appDir, { selfId = null } = {}) {
  const index = readReleases(appDir);
  const rows = db.prepare('SELECT id, name, diagnostics, diagnostics_at FROM devices WHERE user_id = ? AND revoked_at IS NULL ORDER BY last_seen_at DESC').all(userId);
  return rows.map((d) => {
    let report = null;
    try { report = d.diagnostics ? JSON.parse(d.diagnostics) : null; } catch { report = null; }
    const platform = platformOf(report);
    const version = str(report?.appVersionName, 40);
    const build = Number.isSafeInteger(report?.appVersionCode) ? report.appVersionCode : null;
    const reportedAt = d.diagnostics_at || null;
    const s = standing({ version, reportedAt, releases: APPS.includes(platform) ? index[platform] : [] });
    return { id: d.id, name: d.name, platform, self: d.id === selfId, version, build, reportedAt, ...s, update: updateReport(report) };
  });
}

const DEVICE_WORD = { mac: 'Mac', android: 'phone', ios: 'iPhone' };

/** "3 days", "5 hours": how long newer versions have been out (no dates: the server's zone is not his). */
export function duration (seconds) {
  const h = Math.max(1, Math.floor(seconds / 3600));
  if (h < 48) return h === 1 ? '1 hour' : `${h} hours`;
  const d = Math.floor(h / 24);
  return `${d} days`;
}

/** The Inbox item for a stuck device. */
export function behindNotice (d, now) {
  const versions = d.behind === 1 ? '1 version' : `${d.behind} versions`;
  const name = d.name || `Your ${DEVICE_WORD[d.platform] || 'device'}`;
  const since = d.behindSince ? ` Newer versions have been out for ${duration(now - d.behindSince)}.` : '';
  const problem = d.update?.problem ? ` It says: ${d.update.problem}` : '';
  const how = d.platform === 'mac'
    ? `Open Suslik on that Mac and choose Install the update (Settings ▸ Updates), or download the newest version and drag it to Applications.`
    : 'Open Suslik on that phone and install the update (Settings ▸ Updates).';
  return {
    title: `${name} is ${versions} behind`.slice(0, 200),
    body: `It runs Suslik ${d.version}; the newest is ${d.latest}.${since}${problem} ${how}`,
    kind: 'health',
    priority: 'normal',
    target: 'suslik://settings/updates',
    dedupeKey: `app-behind:${d.id}:${d.version}`,
  };
}

/**
 * Says each stuck device once in the Inbox (once per device and version, ever: dismissed or not), and takes back what
 * it said about a device that has caught up. Never throws; failures are logged.
 */
export async function checkUpdateHealth ({ db, inbox, notify, appDir, userId = 1, now = Math.floor(Date.now() / 1000), log = () => {} }) {
  let devices;
  try { devices = deviceUpdates(db, userId, appDir); } catch (e) { log(`update health: ${e.message}`); return []; }
  const said = [];
  for (const d of devices) {
    try {
      const prefix = `app-behind:${d.id}:`;
      if (d.state !== 'stuck') {
        if (d.state === 'current') {
          // Caught up: what was said about this device no longer holds.
          db.prepare(`UPDATE inbox SET dismissed_at = ?, read_at = COALESCE(read_at, ?) WHERE user_id = ? AND dismissed_at IS NULL
            AND substr(dedupe_key, 1, ?) = ?`).run(now, now, userId, prefix.length, prefix);
        }
        continue;
      }
      const n = behindNotice(d, now);
      // It moved on to another version and is stuck there: the item about the old one is out of date.
      db.prepare(`UPDATE inbox SET dismissed_at = ?, read_at = COALESCE(read_at, ?) WHERE user_id = ? AND dismissed_at IS NULL
        AND substr(dedupe_key, 1, ?) = ? AND dedupe_key <> ?`).run(now, now, userId, prefix.length, prefix, n.dedupeKey);
      if (db.prepare('SELECT 1 FROM inbox WHERE user_id = ? AND dedupe_key = ? LIMIT 1').get(userId, n.dedupeKey)) continue;
      await notify(userId, n);
      said.push(d.id);
    } catch (e) { log(`update health: device ${d.id}: ${e.message}`); }
  }
  return said;
}
