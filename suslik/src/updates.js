// SPDX-License-Identifier: AGPL-3.0-only

// Settings ▸ Updates in the apps: the release this server runs, the newest one, what changed in between (the
// change log people read, scripts/changelog.py), when it last checked, and the newest app builds this server offers.
// The server part comes from the stack's connector (scripts/updates_view.py through suslik-connect); the app builds
// from the apps' GitHub releases this server checks and keeps in /app/ (src/app-releases.js writes version.json,
// mac/builds.json and, when a check fails, problems.json). Read only. Contract: docs/API.md "Updates".
import fs from 'node:fs';
import path from 'node:path';
import { ConnectError } from './connect.js';
import { deviceUpdates } from './update-health.js';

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
    local: shapeLocal(s.local),
  };
}

const LOCAL_ID = /^\d{2,3}-[a-z0-9][a-z0-9-]{0,48}$/;
const LOCAL_STATE = /^[a-z]{1,12}$/;   // scripts/patches.py view names it (docs/API.md "Updates")

/** The rework he asked for, the server's answer for every device: {state: asked|ready, at: epoch|null}, else null. */
function shapeRework (r) {
  if (!r || typeof r !== 'object' || !['asked', 'ready'].includes(r.state)) return null;
  return { state: r.state, at: Number.isSafeInteger(r.at) && r.at > 0 ? r.at : null };
}

/** This server's own code changes (scripts/patches.py view): what each is and whether it is applied, in the release
 *  now (retired), holds an update back (blocked) or is left out at the next update (dropped). null: not reported. */
export function shapeLocal (l) {
  if (!l || typeof l !== 'object') return null;
  const changes = (Array.isArray(l.changes) ? l.changes : []).filter((c) => c && LOCAL_ID.test(String(c.id)) && LOCAL_STATE.test(String(c.state)))
    .slice(0, 50).map((c) => ({
      id: String(c.id), title: text(c.title, 200) || String(c.id), reason: text(c.reason, 600), state: c.state,
      detail: c.detail ? text(c.detail) : null, date: DATE.test(String(c.date)) ? String(c.date) : null,
    }));
  const w = l.waiting;
  const waiting = w && typeof w === 'object' && LOCAL_ID.test(String(w.patch))
    ? { release: text(w.release, 40), patch: String(w.patch), detail: text(w.detail), rework: shapeRework(w.rework) } : null;
  return { changes, waiting, drift: l.drift === true };
}

function readJson (file) {
  try { return JSON.parse(fs.readFileSync(file, 'utf8')); } catch { return null; }
}

const NOTES_FILE = 'notes.json';
const NOTES_KEPT = 10;

const isoOf = (d) => { const t = Date.parse(d); return Number.isFinite(t) ? new Date(t).toISOString() : null; };

/** Keeps what each published app build brought, newest first, for Settings ▸ Updates (the installed and the offered
 *  version). `app` is 'android' or 'mac'; `publishedAt`: when its GitHub release was published, the one date a build
 *  has (never the day this server happened to download it). */
export function recordAppNotes (appDir, app, { version, build = null, notes = [], publishedAt = null }) {
  const file = path.join(appDir, NOTES_FILE);
  const all = readJson(file) || {};
  const at = isoOf(publishedAt);
  const entry = { version: text(version, 40), build: Number.isSafeInteger(build) ? build : null,
    publishedAt: at, date: at ? at.slice(0, 10) : null, notes: lines(notes) };
  const kept = [entry, ...(Array.isArray(all[app]) ? all[app] : [])
    .filter((r) => r && !(r.version === entry.version && r.build === entry.build))].slice(0, NOTES_KEPT);
  fs.mkdirSync(appDir, { recursive: true });
  const tmp = path.join(appDir, `.${NOTES_FILE}.${process.pid}.tmp`);
  fs.writeFileSync(tmp, JSON.stringify({ ...all, [app]: kept }));
  fs.renameSync(tmp, file);
}

/** `published(r)`: the GitHub release date of a build kept before the notes carried it (its version.json or
 *  builds.json entry), else null: an old note's own `date` was the download day, so it is never shown. */
function appReleases (all, app, published = () => null) {
  return (Array.isArray(all?.[app]) ? all[app] : []).filter((r) => r && r.version).slice(0, NOTES_KEPT).map((r) => {
    const at = isoOf(r.publishedAt) || published(r);
    return { version: text(r.version, 40), build: Number.isSafeInteger(r.build) ? r.build : null,
      publishedAt: at, date: at ? at.slice(0, 10) : null, notes: lines(r.notes) };
  });
}

export const APP_PROBLEMS_FILE = 'problems.json';
const APP_PROBLEMS = new Set(['check_failed']);

/** Why each app's builds may be old or missing ({android, mac}: 'check_failed' while the last check of its GitHub
 *  releases failed, else null). src/app-releases.js writes it; the raw error stays in the server's log. */
export function appProblems (appDir) {
  const all = (appDir && readJson(path.join(appDir, APP_PROBLEMS_FILE))) || {};
  const one = (x) => (x && APP_PROBLEMS.has(x.problem) ? x.problem : null);
  return { android: one(all.android), mac: one(all.mac) };
}

/** The newest builds of each app this server offers (taken from the apps' GitHub releases) with what the recent ones
 *  brought, or null per app; `problem` says why one may be old (appProblems). */
export function appBuilds (appDir) {
  const a = appDir ? readJson(path.join(appDir, 'version.json')) : null;
  const macs = appDir ? readJson(path.join(appDir, 'mac', 'builds.json')) : null;
  const m = Array.isArray(macs) && macs.length ? macs[0] : null;
  const notes = appDir ? readJson(path.join(appDir, NOTES_FILE)) : null;
  const iso = isoOf;
  const problem = appProblems(appDir);
  const androidAt = (r) => (a && r.version === a.versionName && (r.build === null || r.build === a.versionCode) ? iso(a.publishedAt) : null);
  const macAt = (r) => iso((Array.isArray(macs) ? macs : []).find((b) => b && b.build === r.build && b.version === r.version)?.pubDate);
  return {
    android: a && a.versionName
      ? { version: text(a.versionName, 40), publishedAt: iso(a.publishedAt), releases: appReleases(notes, 'android', androidAt), problem: problem.android }
      : null,
    mac: m && m.version
      ? { version: text(m.version, 40), build: Number(m.build) || null, publishedAt: iso(m.pubDate), releases: appReleases(notes, 'mac', macAt),
          problem: problem.mac }
      : null,
  };
}

export const CHANNELS = ['stable', 'upstream'];

/** GET /api/v1/updates and the owner's answers. `onChannel(channel)` hears a switch of the update channel. */
export function registerUpdates (api, { connect, appDir, bridge = null, db = null, onChannel = null }) {
  api.get('/api/v1/updates', async (req, reply) => {
    reply.header('cache-control', 'no-store');
    if (req.device.user_id !== 1) return reply.code(403).send({ error: 'Only the owner sees updates', code: 'owner_only' });
    let server = null;
    let channel = null;   // stable | upstream (docs/UPDATES.md "Channels"); null: the connector does not say (older)
    // why `server` is null: this server does not report updates (no connector, or an older one: 404), or it does but
    // did not answer now (anything else). The two read differently in the apps.
    let serverProblem = connect?.enabled ? null : 'not_reported';
    if (connect?.enabled) {
      try {
        const raw = await connect.client.call('GET', '/v1/updates');
        server = shapeServer(raw);
        channel = CHANNELS.includes(raw?.channel) ? raw.channel : null;
      } catch (e) {
        if (!(e instanceof ConnectError)) throw e;
        server = null;
        serverProblem = e.status === 404 ? 'not_reported' : 'unreachable';
      }
    }
    // Each signed-in app's version against its releases (update-health.js); `self` marks the one asking.
    const devices = db ? deviceUpdates(db, req.device.user_id, appDir, { selfId: req.device.id }) : [];
    return { server, serverProblem, channel, apps: appBuilds(appDir), appProblems: appProblems(appDir), devices };
  });

  // The update channel of this server, which its apps follow: stable (full releases) or upstream (every build of main).
  api.put('/api/v1/updates/channel', async (req, reply) => {
    if (req.device.user_id !== 1) return reply.code(403).send({ error: 'Only the owner chooses the update channel', code: 'owner_only' });
    const want = String(req.body?.channel || '');
    if (!CHANNELS.includes(want)) return reply.code(400).send({ error: 'channel is stable or upstream', code: 'bad_channel' });
    if (!connect?.enabled) return reply.code(503).send({ error: 'This server does not report updates', code: 'connector_unreachable' });
    let r;
    try {
      r = await connect.client.call('PUT', '/v1/updates/channel', { channel: want });
    } catch (e) {
      if (!(e instanceof ConnectError)) throw e;
      return reply.code(e.status === 404 ? 503 : e.status).send({ error: e.message, code: e.status === 404 ? 'connector_unreachable' : e.code });
    }
    onChannel?.(r?.channel ?? want);
    return { channel: r?.channel ?? want };
  });

  // The owner's answer to a local change that holds an update back (docs/UPDATES.md "Your own changes"): update without
  // it, or ask the assistant to rework it for the new release, in a chat of its own he can follow.
  api.post('/api/v1/updates/local/:id', async (req, reply) => {
    if (req.device.user_id !== 1) return reply.code(403).send({ error: 'Only the owner decides about local changes', code: 'owner_only' });
    const id = String(req.params.id || '');
    const action = String(req.body?.action || '');
    if (!LOCAL_ID.test(id)) return reply.code(404).send({ error: 'No such local change', code: 'not_found' });
    if (!['drop', 'rework'].includes(action)) return reply.code(400).send({ error: 'action is drop or rework', code: 'bad_action' });
    if (!connect?.enabled) return reply.code(503).send({ error: 'This server does not report local changes', code: 'connector_unreachable' });
    let r;
    try {
      r = await connect.client.call('POST', `/v1/updates/local/${id}`, { action });
    } catch (e) {
      if (!(e instanceof ConnectError)) throw e;
      return reply.code(e.status).send({ error: e.message, code: e.code });
    }
    if (action === 'drop') return { ok: true };
    const change = shapeLocal({ changes: [r?.change], waiting: r?.waiting });
    const c = change?.changes[0];
    const w = change?.waiting;
    if (bridge && c) {
      const chat = await bridge.createChat(`Rework: ${c.title}`.slice(0, 120), req.device.user_id);
      await bridge.sendText(chat.id, { clientId: `local-rework-${id}-${Date.now()}`, text:
        `The update to ${w?.release || 'the new release'} waits because my local change "${c.title}" (${id}) no longer fits it`
        + `${w?.detail ? ` (${w.detail})` : ''}. Its reason: ${c.reason || 'not given'}. Please rework it for ${w?.release || 'the new release'}:`
        + ' propose a code change (code.propose) on that release that does the same, replacing this one, and tell me what changed.' }, req.device.user_id);
    }
    return reply.code(202).send({ ok: true, rework: w?.rework ?? null });
  });
}
