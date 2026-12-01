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
    updateNow: { available: false, detail: text(s.updateNow?.detail) },
  };
}

function readJson (file) {
  try { return JSON.parse(fs.readFileSync(file, 'utf8')); } catch { return null; }
}

/** The newest builds of each app this server offers (published by the apps' CI), or null per app. */
export function appBuilds (appDir) {
  const a = appDir ? readJson(path.join(appDir, 'version.json')) : null;
  const macs = appDir ? readJson(path.join(appDir, 'mac', 'builds.json')) : null;
  const m = Array.isArray(macs) && macs.length ? macs[0] : null;
  const iso = (d) => { const t = Date.parse(d); return Number.isFinite(t) ? new Date(t).toISOString() : null; };
  return {
    android: a && a.versionName ? { version: text(a.versionName, 40), publishedAt: iso(a.publishedAt) } : null,
    mac: m && m.version ? { version: text(m.version, 40), build: Number(m.build) || null, publishedAt: iso(m.pubDate) } : null,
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
