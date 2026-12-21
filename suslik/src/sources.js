// SPDX-License-Identifier: AGPL-3.0-only

// Memory ▸ a data source's setup: the sheet a Data health row opens in the apps. For each source the owner has, what
// can be set (feed it into memory or not, from when, its priority under the AI cap; its backup on or not), what it
// includes (its rules, shown and kept), why it is behind and the fix, and the actions: back up now, feed now, remove
// from memory. Contract: docs/API.md "Memory sources".
//
// The settings and the requests are files in this server's data directory (dir, the host's
// <gateway data>/sources): the host side (scripts/sources.py, its `sources` job every minute) reads them, has the
// jobs honour them, does the actions and writes status.json, everything it knows about each source. This module
// never counts or scans anything itself: it joins that file with the graph's health (graphs.js, cached), so an
// answer is always immediate.
import crypto from 'node:crypto';
import fs from 'node:fs';
import path from 'node:path';
import { HEADER } from './idempotency.js';

export class SourcesError extends Error {
  constructor (status, message) { super(message); this.status = status; }
}

export const PRIORITIES = ['high', 'normal', 'low'];
export const ACTIONS = ['backup-now', 'feed-now', 'remove'];
const DATE = /^\d{4}-\d{2}-\d{2}$/;
const NS = /^[A-Za-z0-9_-]{1,120}$/;

// What each source not yet described offers (shrink-only: a source that moves into its description leaves here;
// scripts/sources.py LEGACY_SPEC is the host's half, and test/sources.test.js keeps them in step). memory: fed into
// the graph by a job (feed: true) or by hand; since / priority: offered; backup: a backup or sync job ('backup' or
// 'sync' in the apps' words); connection: its sign-in in Settings ▸ Connections. notes: what is not offered, and
// why, in one plain sentence each. A described source's view, in the same shape, is generated from its description
// (DESCRIBED below).
export const LEGACY_SPEC = {
  telegram: {
    unit: 'conversation', memory: { feed: true, since: true, priority: true }, backup: { word: 'backup' }, connection: 'telegram',
    notes: ['Memory is fed right after the daily backup, and a few more times a day to pick up what your cap held back.',
      'Backups are kept for good: they are what memory is fed from again.'],
  },
  whatsapp: {
    unit: 'conversation', memory: { feed: true, since: true, priority: true }, backup: { word: 'backup' }, connection: 'whatsapp',
    notes: ['The backup reads your phone\'s WhatsApp backup on Google Drive: it is only as new as the phone\'s last backup.',
      'Backups are kept for good: they are what memory is fed from again.'],
  },
  gmail: {
    unit: 'thread', memory: { feed: true, priority: true }, backup: { word: 'backup' }, connection: 'google',
    notes: ['No start date: the mail feeder cannot leave out older mail by date.',
      'The mail filter itself is not changed here.'],
  },
  meetings: {
    unit: 'meeting', memory: { feed: true }, connection: 'meetings',
    notes: ['No separate backup: recordings and their notes already live in your vault.'],
  },
  calendar: {
    backup: { word: 'sync' }, connection: 'google',
    notes: ['Not fed into memory: Suslik reads your calendar directly, and Meetings uses it to name recordings.'],
  },
  contacts: {
    backup: { word: 'sync' }, connection: 'google',
    notes: ['Not fed into memory: contacts live in the people registry, which names people across all your sources.',
      'Pausing the sync also stops new names reaching WhatsApp and meetings.'],
  },
  location: {
    unit: 'trip', memory: { feed: true }, upload: 'timeline',
    notes: ['New data comes from a Timeline export you send: Google no longer puts Timeline in Takeout.'],
  },
  slack: {
    notes: ['Read live when you ask: nothing is stored, so there is no backup to switch or to feed into memory.',
      'Its sign-in is in Settings ▸ Secrets.'],
  },
};
const CONNECTOR_SOURCE = /^cx-[a-z0-9]+(-[a-z0-9]+)*$/;
const CONNECTION_TITLE = { telegram: 'Telegram account', whatsapp: 'WhatsApp', google: 'Gmail and Calendar', meetings: 'Meeting notes' };
const TIMELINE_HELP = 'On your phone: Settings ▸ Location ▸ Location services ▸ Timeline ▸ Export Timeline data. Send the file '
  + 'here: it goes into memory within 15 minutes.';
const DAY = 86_400;
const STRAY_QUERY = { kind: 'stray_namespace', limit: '200' };

const readJson = (file, fallback) => { try { return JSON.parse(fs.readFileSync(file, 'utf8')); } catch { return fallback; } };
/** A real calendar day "YYYY-MM-DD" (Date.parse rolls 2020-02-31 over to March: it is checked both ways). */
const isDay = (v) => typeof v === 'string' && DATE.test(v) && !Number.isNaN(Date.parse(`${v}T00:00:00Z`)) && new Date(`${v}T00:00:00Z`).toISOString().slice(0, 10) === v;
const day = (iso) => (typeof iso === 'string' && DATE.test(iso.slice(0, 10)) ? iso.slice(0, 10) : '');
const ts = (iso) => { const t = Date.parse(iso); return Number.isFinite(t) ? t / 1000 : null; };
/** A sentence ends once: "It failed." stays so, "It failed" gets its period, "It failed.." loses one. */
const sentence = (text) => { const t = String(text || '').trim().replace(/[.\s]+$/, ''); return t ? `${t}.` : ''; };
/** Why the memory import is paused (src/memory-import.js paused_reason), in the owner's words. */
const PAUSED_WHY = {
  subscription: 'this week\'s share of your subscription for memory imports is used up',
  cap: 'your import cap is reached',
  'monthly-limit': 'your monthly AI limit is reached',
};
// What one counted thing in memory is (its spec's `unit`; scripts/sources.py unit_of_source): a chat's day is a
// conversation; a connector's entry is a day; anything else an item. The apps say it with their own plural words.
export const unitOf = (id, spec) => spec?.unit || (isConnector(id, spec) ? 'day' : 'item');
export const FEEDS = ['off', 'waiting', 'running', 'current', 'behind', 'failed', 'upload', 'on_save', 'direct'];

/** A run-time plan ({every: s} | {daily: [epoch]}, scripts/sources.py schedule_plan) as of `now`: daily times that
 * passed since the host wrote them roll on by whole days, so the list is always the next 24 hours. */
export function planAt (plan, now) {
  if (!plan || typeof plan !== 'object') return null;
  if (Number.isFinite(plan.every) && plan.every > 0) return { every: Math.round(plan.every) };
  if (!Array.isArray(plan.daily) || !plan.daily.length || !plan.daily.every(Number.isFinite)) return null;
  const roll = (t) => (t > now ? t : t + Math.ceil((now - t + 1) / DAY) * DAY);
  return { daily: plan.daily.map(roll).sort((a, b) => a - b) };
}

/** The one place a source's memory state is decided (docs/API.md "Memory sources", `state`): every app reads this,
 * never the older fields. `s`: the shaped source (shape()); `host`: its status.json entry; `cat`: its graph catalog
 * entry; `now`: epoch seconds; `checkedAt`: when the graph was counted. */
/** How far the memory import got with a source's history (src/memory-import.js view, or null): {done, total, left,
 *  sending (a feeder sends it now), state (the import's: importing | paused | stalled | …), continuous, nextRun}. */
export function backlogOf (id, imp) {
  const src = (imp?.sources || []).find((x) => x.id === id);
  if (!src || !(src.total > src.done)) return null;
  const sending = (imp.live?.sending || []).some((x) => x.source === id && x.passes > 0);
  return { done: src.done, total: src.total, left: src.total - src.done, sending, state: imp.state,
    continuous: imp.continuous === true, nextRun: imp.next_run ?? null };
}

/** "75% of its history is in memory": a share, never 100 while some is left, never a count in internal units. */
const share = (b) => `${Math.min(99, Math.floor((100 * b.done) / b.total))}% of its history is in memory`;

export function stateOf (s, { spec, host, cat, now, checkedAt, imp = null, transcription = null }) {
  const m = host?.memory || {};
  const last = m.last && typeof m.last === 'object' ? m.last : null;
  const lastRun = last && Number.isFinite(last.at) ? { at: last.at, ok: last.ok !== false, reason: last.ok === false && !last.running ? (String(last.message || '') || 'It stopped with an error.') : null } : null;
  const schedule = planAt(m.plan, now);
  const nextRun = !schedule ? null : schedule.daily ? schedule.daily[0]
    : lastRun ? Math.max(lastRun.at + schedule.every, now) : null;
  const feeding = s.actions?.['feed-now'];
  const running = !!last?.running || feeding?.state === 'running';
  const out = {
    on: s.memory && spec.memory?.feed ? s.memory.on === true : null,
    feed: 'current', why: null, fix: null,
    count: s.episodes || 0, unit: unitOf(s.id, spec),
    newest: ts(cat?.newest || ''), oldest: ts(cat?.oldest || ''),
    lastRun, runningSince: running ? (last?.running ? last.at : feeding?.since || feeding?.at || null) : null,
    nextRun, schedule, checkedAt: checkedAt || null,
  };
  const set = (feed, why = null, fix = null) => Object.assign(out, { feed, why, fix });
  if (s.id === 'other') return set('on_save');
  // meetings that cannot become notes yet: transcription (the meetings service's) has run out of credits
  if (s.id === 'meetings' && transcription?.outOfCredits) {
    const n = Number(transcription.waiting) || 0;
    const what = n === 1 ? '1 recording waits and is' : `${n || 'Your'} recordings wait and are`;
    return set('behind', `Transcription has run out of credits: ${what} tried again every hour, so new meetings come in once credits are topped up.`);
  }
  if (!s.memory) return set('direct');
  if (!spec.memory.feed) return set('on_save');
  if (!out.on) return set('off', 'Switched off: nothing new goes into memory.', { action: 'memory-on', label: 'Turn on' });
  if (running) return set('running');
  // a run that waits for the memory cap is paused, not running (scripts/job_view.py: the words doctor and health use)
  const paused = last?.paused && typeof last.paused === 'object' ? last.paused : null;
  if (paused) {
    const why = String(paused.why || '').trim();
    return set('behind', `Paused${why ? `: ${why}` : ''}. It goes on by itself when the cap allows.`);
  }
  const backlog = backlogOf(s.id, imp);
  if (backlog && (backlog.sending || (backlog.continuous && backlog.state === 'importing'))) {
    return set('running', `${share(backlog)}; the rest is being read in now.`);
  }
  if (lastRun && !lastRun.ok) return set('failed', `The last run failed. ${sentence(lastRun.reason)}`, s.memory.canFeedNow ? { action: 'feed-now', label: 'Feed now' } : null);
  if (s.upload && cat?.status === 'stale') return set('behind', 'The last Timeline export you sent is not in memory yet.', null);
  if (!out.count) {
    if (s.upload) return set('upload', 'Waiting for a Timeline export from your phone.', null);
    if (feeding?.state === 'queued') return set('waiting', 'Nothing is in memory yet: the feed you asked for starts within a minute.', null);
    // the feed he asked for, when it is newer than the last run the host saw: what it really did
    if (feeding?.state === 'done' && feeding.result?.count === 0 && (!lastRun || feeding.at >= lastRun.at)) {
      return set('waiting', `Nothing is in memory yet: the last feed added nothing.${feeding.reason ? ` ${feeding.reason}` : ''}`,
        s.memory.canFeedNow ? { action: 'feed-now', label: 'Feed now' } : null);
    }
    return set('waiting', lastRun ? 'Nothing is in memory yet: the runs so far found nothing to add.' : 'Nothing is in memory yet: its first run has not happened.',
      s.memory.canFeedNow ? { action: 'feed-now', label: 'Feed now' } : null);
  }
  if (cat?.status === 'stale') {
    const b = s.behind || {};
    return set('behind', b.text || 'Nothing new went into memory lately.', b.fix || null);
  }
  // history still to read in: never "up to date" (the import's own state says why it is not going in now)
  if (backlog) {
    if (backlog.state === 'paused') return set('behind', `${share(backlog)}; the rest waits while your memory import is paused, and goes on by itself.`);
    if (backlog.state === 'stalled') return set('behind', `${share(backlog)}; reading in the rest has stopped. Memory ▸ Data health says why.`);
    if (s.memory?.waitsFor) return set('behind', `${share(backlog)}; the rest goes in after ${s.memory.waitsForLabel || s.memory.waitsFor}, which comes first.`);
    out.nextRun = backlog.nextRun || out.nextRun;
    return set('behind', `${share(backlog)}; the rest goes in at the next import run.`);
  }
  return set('current');
}

/** A connector's source (cx-<id>, and the one a connector's description names, which its view marks):
 * fetching is not importing, so memory is off until he turns it on. */
export const isConnector = (id, spec = null) => CONNECTOR_SOURCE.test(id) || spec?.connector === true;

// The described sources' views (scripts/extension_gen.py source_views, generated from the descriptions and shipped in
// this image as connectors/source-views.json; tests/test_extension_sources.py keeps it in step with them).
export const DESCRIBED = JSON.parse(fs.readFileSync(new URL('../connectors/source-views.json', import.meta.url), 'utf8'));

/** A described source's view: as generated; for a connector's source the host's registry does not list (its status
 * entry has no `connector`), its `unfed` notes instead, since nothing would feed it. */
export function describedView (id, host) {
  const v = Object.hasOwn(DESCRIBED, id) ? DESCRIBED[id] : null;
  if (!v) return null;
  const { unfed, ...view } = v;
  if (!v.connector || !unfed || host?.connector) return view;
  return { ...(v.backup ? { backup: v.backup } : {}), notes: unfed, connector: true };
}

/** One source's settings with every key valid (the host's sources.clean). spec: what it offers (specOf). */
export function cleanSettings (id, raw, spec = LEGACY_SPEC[id]) {
  const r = raw && typeof raw === 'object' ? raw : {};
  const mem = spec?.memory || {};
  const out = { memory: !isConnector(id, spec), since: null, priority: 'normal', backup: true };
  if (typeof r.memory === 'boolean') out.memory = r.memory;
  if (typeof r.backup === 'boolean') out.backup = r.backup;
  if (id === 'gmail' && Array.isArray(r.backupDisabled)) out.backupDisabled = r.backupDisabled;
  if (mem.priority && PRIORITIES.includes(r.priority)) out.priority = r.priority;
  if (mem.since && isDay(r.since)) out.since = r.since;
  return out;
}

export class Sources {
  /**
   * dir: the sources directory ('' = not set up here: 501). graphs: src/graphs.js (its cached health and issues).
   */
  constructor ({ dir, graphs = null, memoryImport = null, transcription = null, clock = Date.now, log = () => {} }) {
    this.dir = dir || '';
    this.graphs = graphs;
    this.memoryImport = memoryImport;   // src/memory-import.js: the history still to read in, per source
    // async () => the meetings service's GET /v1/transcription ({outOfCredits, waiting, reason}), or null
    this.transcription = transcription;
    this.tx = { at: 0, value: null, pending: null };
    this.clock = clock;
    this.log = log;
  }

  get enabled () { return !!this.dir; }

  file (...p) { return path.join(this.dir, ...p); }

  write (file, value) {
    fs.mkdirSync(path.dirname(file), { recursive: true });
    const tmp = `${file}.${process.pid}.tmp`;
    fs.writeFileSync(tmp, JSON.stringify(value) + '\n', { mode: 0o644 });
    fs.renameSync(tmp, file);
  }

  rawSettings () {
    const raw = readJson(this.file('settings.json'), {});
    return raw && typeof raw === 'object' && raw.sources && typeof raw.sources === 'object' ? raw : { sources: {} };
  }

  settings (id, status) { return cleanSettings(id, this.rawSettings().sources[id], this.specOf(id, status)); }

  /**
   * What a source offers: LEGACY_SPEC's; a described source's (describedView: generated from its description;
   * `connector: true` when it is a connector's, whose memory starts off); or for `cx-<id>` the one
   * the host built from the connectors' registry (scripts/sources.py spec(): status.json says `connector: {id,
   * title}`). Connectors are fed into memory by a job, have no start date or priority, and are set up from their own
   * sheet in Connections ▸ More.
   */
  specOf (id, status = readJson(this.file('status.json'), null)) {
    if (Object.hasOwn(LEGACY_SPEC, id)) return LEGACY_SPEC[id];
    const host = Object.hasOwn(status?.sources || {}, id) ? status.sources[id] : null;
    const mine = describedView(id, host);
    if (mine) return mine;
    const c = host?.connector;
    const known = c && typeof c.id === 'string' && typeof c.title === 'string';
    if (!CONNECTOR_SOURCE.test(id) || !known) return null;
    return {
      memory: { feed: true }, connection: `more:${c.id}`, connectionTitle: c.title, title: c.title,
      notes: ['It keeps fetching whatever this switch says: the switch only decides what goes into memory.'],
    };
  }

  /** The latest result of each action for a source (results/<id>.json, written here when asked and by the host). */
  results (id) {
    const out = Object.fromEntries(ACTIONS.map((a) => [a, null]));
    let names = [];
    try { names = fs.readdirSync(this.file('results')).filter((n) => n.endsWith('.json')); } catch { return out; }
    for (const n of names) {
      const r = readJson(this.file('results', n), null);
      if (!r || r.source !== id || !ACTIONS.includes(r.action)) continue;
      const cur = out[r.action];
      if (!cur || (r.at || 0) >= (cur.at || 0)) {
        out[r.action] = { id: String(r.id), state: String(r.state), message: String(r.message || ''), at: Number(r.at) || 0,
          ...(Number.isFinite(r.since) && r.since > 0 ? { since: Math.floor(r.since) } : {}),
          ...(r.result === null || (r.result && Number.isInteger(r.result.count) && r.result.count >= 0 && typeof r.result.unit === 'string')
            ? { result: r.result && { count: r.result.count, unit: r.result.unit } } : {}),
          ...(typeof r.reason === 'string' && r.reason ? { reason: r.reason.slice(0, 300) } : {}),
          ...(Array.isArray(r.namespaces) ? { namespaces: r.namespaces.map(String) } : {}),
          ...(typeof r.key === 'string' && r.key ? { key: r.key } : {}) };
      }
    }
    return out;
  }

  /** The request an earlier ask of this action carried `key` in (its Idempotency-Key), or null. Looked for in its
   *  result (kept a week; the host keeps the key in it) and in a request the host has not taken yet. */
  askedWith (id, action, key) {
    if (!key) return null;
    for (const where of ['results', 'requests']) {
      let names = [];
      try { names = fs.readdirSync(this.file(where)).filter((n) => n.endsWith('.json')); } catch { continue; }
      for (const n of names) {
        const r = readJson(this.file(where, n), null);
        if (r && r.key === key && r.source === id && r.action === action) {
          const state = where === 'results' ? String(r.state) : 'queued';
          return { id: String(r.id), state };
        }
      }
    }
    return null;
  }

  /** The source as it is now, after a change was written; null when it cannot be read back. The change is made, so
   *  its answer is still a success, kept by the gateway for the change's retries (a 5xx is not kept: idempotency.js). */
  async readBack (id) {
    try { return await this.one(id); } catch (e) { this.log(`sources: ${id} read back: ${e.message}`); return null; }
  }

  /** Whether meetings wait for transcription credits: the last answer (a minute fresh, refreshed behind it); only
   *  the first ask waits, and at most 3 s. Unreachable: what it said last. */
  async transcriptionState (ttlMs = 60_000) {
    if (!this.transcription) return null;
    const now = this.clock();
    if (this.tx.at && now - this.tx.at < ttlMs) return this.tx.value;
    if (!this.tx.pending) {
      this.tx.pending = Promise.resolve().then(() => this.transcription())
        .then((v) => { this.tx.value = v && typeof v === 'object' ? v : null; },
          (e) => { this.log(`sources: transcription: ${e.message}`); })
        .finally(() => { this.tx.at = this.clock(); this.tx.pending = null; });
    }
    if (this.tx.at) return this.tx.value;
    await Promise.race([this.tx.pending, new Promise((resolve) => setTimeout(resolve, 3000).unref?.())]);
    return this.tx.value;
  }

  /** A graph view from graphs.js's cache at any age (refreshed behind it); only the first ask after a restart waits. */
  async cached (view, query = {}) {
    const hit = typeof this.graphs.peek === 'function' ? this.graphs.peek(view, query) : null;
    return hit || await this.graphs.get(view, query);
  }

  /** Keep the graph's answers this page needs warm, so no ask ever waits for the graph (every 4 minutes). */
  warm (everyMs = 4 * 60_000) {
    if (!this.graphs?.enabled || this.timer) return;
    const go = () => { this.health(); this.strays(); };
    go();
    this.timer = setInterval(go, everyMs);
    this.timer.unref?.();
  }

  async health () {
    if (!this.graphs?.enabled) return null;
    try { return await this.cached('health'); } catch (e) { this.log(`sources: health: ${e.message}`); return null; }
  }

  async strays () {
    if (!this.graphs?.enabled) return [];
    try {
      const r = await this.cached('issues', STRAY_QUERY);
      return (r.items || []).filter((i) => i.subject?.type === 'namespace' && NS.test(String(i.subject.ns)))
        .map((i) => ({ ns: String(i.subject.ns), episodes: Number(i.subject.episodes) || 0, examples: (i.subject.examples || []).map(String).slice(0, 3), detail: String(i.detail || '') }));
    } catch (e) {
      this.log(`sources: strays: ${e.message}`);
      return [];
    }
  }

  /** GET /api/v1/memory/sources: every source the bot has, as its setup sheet shows it. */
  async list () {
    if (!this.enabled) throw new SourcesError(501, 'Source settings are not set up on this server');
    const status = readJson(this.file('status.json'), null);
    // no host side writing it (an older checkout, or none): the switches would do nothing, so there are none
    if (!status || typeof status !== 'object') throw new SourcesError(501, 'Source settings are not set up on this server');
    const health = await this.health();
    const strays = await this.strays();
    const catalog = health?.catalog || [];
    const ids = catalog.length ? catalog.map((c) => c.id).filter((id) => this.specOf(id, status)) : Object.keys(status.sources || {}).filter((id) => this.specOf(id, status) && id !== 'other');
    // the connectors the host's registry lists are sources whether or not the graph has an episode of them yet
    for (const id of Object.keys(status.sources || {})) if (isConnector(id, this.specOf(id, status)) && !ids.includes(id) && this.specOf(id, status)) ids.push(id);
    const other = (health?.sources || []).find((s) => s.id === 'other');
    if ((other?.episodes || strays.length) && this.specOf('other', status)) ids.push('other');
    let imp = null;
    try { imp = this.memoryImport?.view() || null; } catch (e) { this.log(`sources: memory import: ${e.message}`); }
    const sources = ids.map((id) => this.shape(id, { status, health, strays, imp }));
    const now = Math.floor(this.clock() / 1000);
    const checkedAt = ts(health?.generatedAt || '');
    const transcription = await this.transcriptionState();
    for (const s of sources) {
      s.state = stateOf(s, { spec: this.specOf(s.id, status), host: (status.sources || {})[s.id], cat: (health?.catalog || []).find((c) => c.id === s.id), now, checkedAt, imp, transcription });
      // apps released before `state` read "behind": the same decision, in its words (deprecated with it)
      if (s.status === 'waiting' && s.state.feed === 'waiting') s.behind = { reason: 'waiting', text: s.state.why, fix: s.state.fix };
    }
    return { sources, updated: Number(status.updated) || null, generatedAt: health?.generatedAt || null };
  }

  async one (id) {
    if (!this.specOf(id)) throw new SourcesError(404, 'No such source');
    const all = await this.list();
    const s = all.sources.find((x) => x.id === id);
    if (!s) throw new SourcesError(404, 'This server does not have that source');
    return s;
  }

  shape (id, { status, health, strays, imp = null }) {
    const spec = this.specOf(id, status);
    const host = (status.sources || {})[id] || {};
    const set = this.settings(id, status);
    const cat = (health?.catalog || []).find((c) => c.id === id);
    const otherHealth = (health?.sources || []).find((s) => s.id === 'other');
    const res = this.results(id);
    const removing = res.remove && (res.remove.state === 'queued' || res.remove.state === 'running');
    const out = {
      id,
      label: id === 'other' ? 'Everything else in memory' : (cat?.label || spec.title || id),
      kind: id === 'other' ? 'other' : spec.memory ? 'graph' : 'direct',
      status: cat?.status || (id === 'other' ? 'manual' : spec.memory ? 'manual' : 'outside'),
      how: cat?.how || '',
      episodes: id === 'other' ? (otherHealth?.episodes || 0) : (cat?.episodes || 0),
      oldest: day(cat?.oldest || otherHealth?.oldest || ''),
      newest: day(cat?.newest || otherHealth?.newest || ''),
      memory: null, backup: null, scope: Array.isArray(host.scope) ? host.scope : [], behind: null,
      connection: spec.connection ? { id: spec.connection, title: spec.connectionTitle || CONNECTION_TITLE[spec.connection] } : null,
      upload: spec.upload === 'timeline' ? { kind: 'timeline', help: TIMELINE_HELP } : null,
      notes: spec.notes || [],
      namespaces: id === 'other' ? strays : [],
      actions: res,
    };
    if (spec.memory) {
      const m = host.memory || {};
      out.memory = {
        on: spec.memory.feed ? set.memory : null,
        since: spec.memory.since ? set.since : null,
        sinceOffered: !!spec.memory.since,
        priority: spec.memory.priority ? set.priority : null,
        waitsFor: m.waitsFor || null,
        waitsForLabel: (health?.catalog || []).find((c) => c.id === m.waitsFor)?.label || null,
        schedule: m.schedule || '',
        lastRun: m.last || null,
        canFeedNow: !!spec.memory.feed && set.memory && !removing,
        canRemove: id === 'other' ? strays.length > 0 : out.episodes > 0 && !removing,
      };
      // switched off here: the row says so instead of "Behind"
      if (spec.memory.feed && !set.memory) out.status = 'off';
      // on, and nothing in memory yet: "Not in memory yet" with why, never "manual" or a silent 0 (the graph's own
      // view of a connector's switch can be a few minutes older than this one)
      else if (spec.memory.feed && set.memory && !out.episodes && id !== 'other') out.status = 'waiting';
    }
    if (spec.backup) {
      const b = host.backup || {};
      out.backup = {
        word: spec.backup.word, on: set.backup, schedule: b.schedule || '', plan: planAt(b.plan, Math.floor(this.clock() / 1000)),
        lastRun: b.last || null,
        newest: day(b.newest || ''), canRunNow: set.backup,
        ...(Array.isArray(b.phones) ? { phones: b.phones } : {}),
        ...(id === 'gmail' && b.accountSelection === true && Array.isArray(b.accounts)
          ? { accountChoices: b.accounts.map(({ label, email }) => ({ label, email, enabled: !set.backupDisabled?.includes(label) })) }
          : {}),
        ...(Array.isArray(b.accounts) ? { accounts: b.accounts.map((a) => String(a.email || a.label || '')) } : {}),
      };
    }
    out.behind = cat?.status === 'stale' && out.status !== 'waiting' ? this.behind(out, host, imp) : null;
    return out;
  }

  /** Why a source the graph calls behind is behind, in one sentence, and the one fix that helps (or none). */
  behind (s, host, imp = null) {
    const b = this.behindWhy(s, host, imp);
    // a backup that did part of its work says which part it left (WhatsApp: "Imported 2 of 3 phones; +0303's backup
    // is still uploading from the phone."): the owner's step, named where he looks
    const last = s.backup?.lastRun;
    const partial = last && last.ok !== false && !last.running ? sentence(last.message) : '';
    return partial ? { ...b, text: `${b.text} The last ${s.backup.word}: ${partial}` } : b;
  }

  behindWhy (s, host, imp) {
    const now = this.clock() / 1000;
    const graphNewest = ts(s.newest ? `${s.newest}T23:59:59Z` : '');
    if (s.memory && s.memory.on === false) {
      return { reason: 'memory-off', text: 'Feeding into memory is off, so nothing new goes in.', fix: { action: 'memory-on', label: 'Turn on' } };
    }
    if (s.backup && !s.backup.on) {
      return { reason: 'backup-off', text: `The ${s.backup.word} is paused, so there is nothing new to feed.`, fix: { action: 'backup-on', label: `Resume the ${s.backup.word}` } };
    }
    // the memory import waits (its cap, or the subscription's share): nothing goes in until then, whatever the backup did
    // (2026-12-10: WhatsApp read "the last backup failed" while two phones had imported and the feed waited a week)
    const backlog = backlogOf(s.id, imp);
    if (backlog && backlog.state === 'paused' && imp?.paused_until) {
      const why = PAUSED_WHY[imp.paused_reason] || 'it waits for its cap';   // when: `until` (the apps say it in local time)
      return { reason: 'paused', text: `Feeding into memory is paused: ${why}. What is backed up goes in by itself when it resumes.`, fix: null, until: imp.paused_until };
    }
    const last = s.backup?.lastRun;
    if (last && !last.ok && !last.running) {
      const said = sentence(last.message);
      return { reason: 'backup-failed', text: `The last ${s.backup.word} failed${said ? `: ${said}` : '.'}`, fix: { action: 'backup-now', label: `${s.backup.word === 'sync' ? 'Sync' : 'Back up'} now` } };
    }
    if (s.id === 'whatsapp') {
      const phones = (s.backup?.phones || []).filter((p) => !p.needsKey && p.backupDate);
      const newest = phones.map((p) => p.backupDate).sort().at(-1);
      const raw = ts(s.backup?.newest || '');
      if (newest && now - ts(`${newest}T23:59:59Z`) > DAY && (!raw || !graphNewest || raw <= graphNewest + DAY)) {
        return { reason: 'phone-backup', text: 'Your phone\'s last WhatsApp backup to Google Drive is more than a day old. On the phone: WhatsApp ▸ Settings ▸ Chats ▸ Chat backup ▸ Back up; the next import takes it.', fix: null, at: ts(`${newest}T12:00:00Z`) };
      }
    }
    const raw = ts(s.backup?.newest ? `${s.backup.newest.slice(0, 10)}T23:59:59Z` : '');
    if (raw && graphNewest && raw > graphNewest + DAY) {
      const days = Math.round((raw - graphNewest) / DAY);
      if (s.memory?.waitsFor) {
        return { reason: 'priority', text: `${days} days are backed up but not in memory yet: it waits for ${s.memory.waitsForLabel || s.memory.waitsFor}, which comes first.`, fix: null };
      }
      return { reason: 'not-fed', text: `${days} days are backed up but not in memory yet.`, fix: s.memory?.canFeedNow ? { action: 'feed-now', label: 'Feed now' } : null };
    }
    if (s.backup) {
      return { reason: 'nothing-new', text: `The ${s.backup.word} found nothing newer than what memory already has.`, fix: s.backup.canRunNow ? { action: 'backup-now', label: `${s.backup.word === 'sync' ? 'Sync' : 'Back up'} now` } : null };
    }
    return { reason: 'not-fed', text: 'Nothing new went into memory lately.', fix: s.memory?.canFeedNow ? { action: 'feed-now', label: 'Feed now' } : null };
  }

  /** PUT /api/v1/memory/sources/:id body {memory?, since?, priority?, backup?}: only what the source offers. */
  async update (id, body, by = '') {
    if (!this.enabled) throw new SourcesError(501, 'Source settings are not set up on this server');
    const spec = this.specOf(id);
    if (!spec) throw new SourcesError(404, 'No such source');
    const b = body && typeof body === 'object' && !Array.isArray(body) ? body : null;
    if (!b || !Object.keys(b).length) throw new SourcesError(400, 'Nothing to change');
    const raw = this.rawSettings();
    const cur = { ...(raw.sources[id] && typeof raw.sources[id] === 'object' ? raw.sources[id] : {}) };
    for (const [k, v] of Object.entries(b)) {
      if (k === 'memory') {
        if (!spec.memory?.feed) throw new SourcesError(400, 'This source has no memory switch');
        if (typeof v !== 'boolean') throw new SourcesError(400, 'memory is true or false');
        cur.memory = v;
      } else if (k === 'backup') {
        if (!spec.backup) throw new SourcesError(400, 'This source has no backup or sync');
        if (typeof v !== 'boolean') throw new SourcesError(400, 'backup is true or false');
        cur.backup = v;
      } else if (k === 'backupAccount') {
        const backup = readJson(this.file('status.json'), null)?.sources?.[id]?.backup;
        if (id !== 'gmail' || !spec.backup || backup?.accountSelection !== true ||
            typeof v?.enabled !== 'boolean' || typeof v.label !== 'string' || !v.label ||
            !Array.isArray(backup.accounts) || !backup.accounts.some((a) => a.label === v.label)) {
          throw new SourcesError(400, 'Choose a linked Gmail account and set enabled to true or false');
        }
        const disabled = new Set(cur.backupDisabled || []);
        if (v.enabled) disabled.delete(v.label);
        else disabled.add(v.label);
        cur.backupDisabled = [...disabled];
      } else if (k === 'since') {
        if (!spec.memory?.since) throw new SourcesError(400, 'This source has no start date');
        if (v !== null && !isDay(v)) throw new SourcesError(400, 'since is a date (YYYY-MM-DD) or null');
        if (v && v > new Date(this.clock()).toISOString().slice(0, 10)) throw new SourcesError(400, 'since cannot be in the future');
        cur.since = v;
      } else if (k === 'priority') {
        if (!spec.memory?.priority) throw new SourcesError(400, 'This source has no priority');
        if (!PRIORITIES.includes(v)) throw new SourcesError(400, `priority is ${PRIORITIES.join(', ')}`);
        cur.priority = v;
      } else {
        throw new SourcesError(400, `Unknown setting ${k}`);
      }
    }
    raw.sources[id] = cur;
    raw.at = Math.floor(this.clock() / 1000);
    raw.by = String(by).slice(0, 80);
    this.write(this.file('settings.json'), raw);
    this.log(`sources: ${id} set ${Object.keys(b).join(',')}`);
    return (await this.readBack(id)) || { id };
  }

  /**
   * POST /api/v1/memory/sources/:id/:action — the host does it at its next minute; the result shows on the source.
   * key: the request's Idempotency-Key. It is kept in the request and its result (`actions[action].key`, so the app
   * that asked knows its own run), and an ask with a key already kept runs nothing: it gets the earlier request. That
   * holds past the gateway's 24 hours and after a restart frees the keys it was running (idempotency.js).
   */
  async act (id, action, body, by = '', key = '') {
    if (!this.enabled) throw new SourcesError(501, 'Source settings are not set up on this server');
    const spec = this.specOf(id);
    if (!spec) throw new SourcesError(404, 'No such source');
    if (!ACTIONS.includes(action)) throw new SourcesError(404, 'No such action');
    const asked = this.askedWith(id, action, key);
    if (asked) {
      this.log(`sources: ${id} ${action} asked again with its key (${asked.id}): nothing new`);
      return { request: asked, source: await this.readBack(id) };
    }
    const set = this.settings(id);
    const req = { id: crypto.randomBytes(12).toString('hex'), source: id, action, at: Math.floor(this.clock() / 1000), by: String(by).slice(0, 80),
      ...(key ? { key } : {}) };
    if (action === 'backup-now') {
      if (!spec.backup) throw new SourcesError(400, 'This source has no backup or sync');
      if (!set.backup) throw new SourcesError(409, `The ${spec.backup.word} is paused: resume it first`);
    } else if (action === 'feed-now') {
      if (!spec.memory?.feed) throw new SourcesError(400, 'This source goes into memory as it is written, so there is nothing to feed');
      if (!set.memory) throw new SourcesError(409, 'Feeding into memory is off: turn it on first');
    } else {
      if (!spec.memory) throw new SourcesError(400, 'This source is not in memory');
      const b = body && typeof body === 'object' ? body : {};
      if (id === 'other') {
        const ns = b.namespaces;
        if (!Array.isArray(ns) || !ns.length || ns.length > 50 || !ns.every((n) => typeof n === 'string' && NS.test(n))) {
          throw new SourcesError(400, 'Choose what to remove');
        }
        const known = new Set((await this.strays()).map((s) => s.ns));
        if (!ns.every((n) => known.has(n))) throw new SourcesError(400, 'Only memory outside your named sources can be removed here');
        req.namespaces = ns;
      }
      // what he saw when he confirmed: the count the sheet showed (the graph's cached one)
      if (b.episodes !== undefined) req.episodes = Number(b.episodes) || 0;
      const cur = this.results(id).remove;
      if (cur && (cur.state === 'queued' || cur.state === 'running')) throw new SourcesError(409, 'A removal is already under way');
      if (id !== 'other' && spec.memory.feed) {
        // off at once, so no feeder starts a pass while the request waits for the host
        const raw = this.rawSettings();
        raw.sources[id] = { ...(raw.sources[id] || {}), memory: false };
        raw.at = req.at;
        raw.by = req.by;
        this.write(this.file('settings.json'), raw);
      }
    }
    this.write(this.file('requests', `${req.id}.json`), req);
    this.write(this.file('results', `${req.id}.json`), { id: req.id, source: id, action, state: 'queued', message: '', at: req.at,
      ...(req.namespaces ? { namespaces: req.namespaces } : {}), ...(key ? { key } : {}) });
    this.log(`sources: ${id} ${action} asked (${req.id})`);
    return { request: { id: req.id, state: 'queued' }, source: await this.readBack(id) };
  }
}

/** Inside the signed-in scope; the owner's only. */
export function registerSources (api, sources) {
  const run = (fn) => async (req, reply) => {
    reply.header('cache-control', 'no-store');
    if (req.device.user_id !== 1) return reply.code(403).send({ error: 'Only the owner can see or change his sources' });
    try {
      return await fn(req);
    } catch (e) {
      if (e instanceof SourcesError) return reply.code(e.status).send({ error: e.message });
      throw e;
    }
  };
  const by = (req) => `app:${req.device.name || req.device.id}`;
  api.get('/api/v1/memory/sources', run(() => sources.list()));
  api.get('/api/v1/memory/sources/:id', run((req) => sources.one(req.params.id)));
  api.put('/api/v1/memory/sources/:id', { bodyLimit: 2048 }, run((req) => sources.update(req.params.id, req.body, by(req))));
  // the Idempotency-Key the gateway has already checked (idempotency.js), kept with the request
  const key = (req) => (req.headers[HEADER] == null ? '' : String(req.headers[HEADER]).trim());
  api.post('/api/v1/memory/sources/:id/:action', { bodyLimit: 8192 }, run((req) => sources.act(req.params.id, req.params.action, req.body, by(req), key(req))));
}
