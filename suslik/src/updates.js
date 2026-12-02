// SPDX-License-Identifier: AGPL-3.0-only

// Settings ▸ Updates in the apps: the release this server runs, the newest one, what changed in between (the
// change log people read, scripts/changelog.py), when it last checked, and the newest app builds this server offers.
// The server part comes from the stack's connector (scripts/updates_view.py through suslik-connect); the app builds
// from the files CI publishes here (/app/version.json, /app/mac/builds.json). Read only. Contract: docs/API.md "Updates".
import fs from 'node:fs';
import path from 'node:path';
import { ConnectError } from './connect.js';

const TAG = /^v\d+\.\d+\.\d+$/;
const DATE = /^\d{4}-\d\d-\d\d$/;
const SECTIONS = ['new', 'fixed', 'security'];
const PROBLEMS = new Set(['never_checked', 'check_failed']);
const text = (v, max = 300) => String(v ?? '').slice(0, max);
const lines = (v) => (Array.isArray(v) ? v.filter((s) => typeof s === 'string' && s.trim()).slice(0, 40).map((s) => text(s)) : []);

/** A Release as the apps draw it; null when it is not one. */
export function shapeRelease (r) {
  if (!r || typeof r !== 'object' || !TAG.test(String(r.version))) return null;
  const out = { version: String(r.version), date: DATE.test(String(r.date)) ? String(r.date) : null };
  for (const k of SECTIONS) out[k] = lines(r[k]);
  return out;
}

/** What a development build brought, by day (scripts/changelog.py whats_new): { since, days: [{ date, items }] }. */
export function shapeWhatsNew (w) {
  const days = Array.isArray(w?.days) ? w.days : [];
  return {
    since: TAG.test(String(w?.since)) ? String(w.since) : null,
    days: days.filter((d) => d && DATE.test(String(d.date))).map((d) => ({ date: String(d.date), items: lines(d.items) }))
      .filter((d) => d.items.length).slice(0, 31),
  };
}

/** The connector's answer, cut to the contract: no other field, nothing longer than it should be. */
export function shapeServer (s) {
  if (!s || typeof s !== 'object') return null;
  const latest = TAG.test(String(s.latest)) ? String(s.latest) : null;
  return {
    running: TAG.test(String(s.running)) ? String(s.running) : 'untagged',
    commit: /^[0-9a-f]{4,40}$/.test(String(s.commit)) ? String(s.commit) : null,
    latest,
    newer: !!latest && s.newer === true,
    checkedAt: Number.isFinite(s.checkedAt) && s.checkedAt > 0 ? Math.floor(s.checkedAt) : null,
    problem: PROBLEMS.has(s.problem) ? s.problem : null,
    changes: Array.isArray(s.changes) ? s.changes.map(shapeRelease).filter(Boolean).slice(0, 10) : [],
    current: shapeRelease(s.current),
    whatsNew: shapeWhatsNew(s.whatsNew),
    updateNow: { available: false, detail: text(s.updateNow?.detail) },
  };
}

function readJson (file) {
  try { return JSON.parse(fs.readFileSync(file, 'utf8')); } catch { return null; }
}

const NOTES_FILE = 'notes.json';
const NOTES_KEPT = 10;

/** The `notes` query parameter of a publish (a JSON array of the `Changelog:` lines of the build), cut to size;
 *  [] when absent or not that. A publish never fails over its notes. */
export function parseNotes (raw) {
  if (typeof raw !== 'string' || !raw) return [];
  try { return lines(JSON.parse(raw)); } catch { return []; }
}

/** Keeps what each published app build brought, newest first, for Settings ▸ Updates (the installed and the offered
 *  version). `app` is 'android' or 'mac'. */
export function recordAppNotes (appDir, app, { version, build = null, notes = [] }) {
  const file = path.join(appDir, NOTES_FILE);
  const all = readJson(file) || {};
  const entry = { version: text(version, 40), build: Number.isSafeInteger(build) ? build : null,
    date: new Date().toISOString().slice(0, 10), notes: lines(notes) };
  const kept = [entry, ...(Array.isArray(all[app]) ? all[app] : [])
    .filter((r) => r && !(r.version === entry.version && r.build === entry.build))].slice(0, NOTES_KEPT);
  fs.mkdirSync(appDir, { recursive: true });
  const tmp = path.join(appDir, `.${NOTES_FILE}.${process.pid}.tmp`);
  fs.writeFileSync(tmp, JSON.stringify({ ...all, [app]: kept }));
  fs.renameSync(tmp, file);
}

function appReleases (all, app) {
  return (Array.isArray(all?.[app]) ? all[app] : []).filter((r) => r && r.version).slice(0, NOTES_KEPT).map((r) => ({
    version: text(r.version, 40), build: Number.isSafeInteger(r.build) ? r.build : null,
    date: DATE.test(String(r.date)) ? String(r.date) : null, notes: lines(r.notes),
  }));
}

/** The newest builds of each app this server offers (published by the apps' CI) with what the recent ones brought,
 *  or null per app. */
export function appBuilds (appDir) {
  const a = appDir ? readJson(path.join(appDir, 'version.json')) : null;
  const macs = appDir ? readJson(path.join(appDir, 'mac', 'builds.json')) : null;
  const m = Array.isArray(macs) && macs.length ? macs[0] : null;
  const notes = appDir ? readJson(path.join(appDir, NOTES_FILE)) : null;
  const iso = (d) => { const t = Date.parse(d); return Number.isFinite(t) ? new Date(t).toISOString() : null; };
  return {
    android: a && a.versionName
      ? { version: text(a.versionName, 40), publishedAt: iso(a.publishedAt), releases: appReleases(notes, 'android') } : null,
    mac: m && m.version
      ? { version: text(m.version, 40), build: Number(m.build) || null, publishedAt: iso(m.pubDate), releases: appReleases(notes, 'mac') }
      : null,
  };
}

/** GET /api/v1/updates for the owner's signed-in devices. */
export function registerUpdates (api, { connect, appDir }) {
  api.get('/api/v1/updates', async (req, reply) => {
    reply.header('cache-control', 'no-store');
    if (req.device.user_id !== 1) return reply.code(403).send({ error: 'Only the owner sees updates', code: 'owner_only' });
    let server = null;
    if (connect?.enabled) {
      try {
        server = shapeServer(await connect.client.call('GET', '/v1/updates'));
      } catch (e) {
        if (!(e instanceof ConnectError)) throw e;
        server = null;    // an older connector (404) or none answering: the apps say the server does not report it
      }
    }
    return { server, apps: appBuilds(appDir) };
  });
}
