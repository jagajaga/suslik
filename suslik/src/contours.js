// SPDX-License-Identifier: AGPL-3.0-only

// Memory ▸ Contours (circles phase 1, docs/CIRCLES.md §5): the owner's own sensitivity labels on his memory, the
// starter set the host proposes, his edits, source floors, his answers to the review queue, quotable marks and
// "things people may know about me". Contract: docs/API.md "Contours". Phase 1 releases nothing to anyone.
//
// Where things live (§4, every directory has one writer):
//   <circles>/core/circles.db     this store: contours, floors, his labels and marks, statements, and the changes log,
//                                 a hash chain of every change (unsigned in phase 1: the approver keys of the genesis
//                                 come with phase 2, which re-signs a snapshot of this state after he confirms it)
//   <circles>/defs/defs.json      what the host's labelling job and graph-tools read, rewritten after every change
//   <circles>/labels/*            the labelling job's (graph-tools/contour_label.py): status.json, proposals.json,
//                                 floors.json, labels.db; and parts.json, the automatic parts (graph-tools/
//                                 contour_parts.py, added here by syncAuto); read here, never written
// The review queue, search, counts and the person check come from graph-tools's /circles/* routes, with a bearer the
// assistant does not hold (graph-tools/circles_api.py): review items are memory's own text.
//
// Every word the apps show comes from here (WORDS and the sentences below); numbers that matter are fields too.
import crypto from 'node:crypto';
import fs from 'node:fs';
import path from 'node:path';
import { DatabaseSync } from 'node:sqlite';

export class ContoursError extends Error {
  constructor (status, message, extra = {}) { super(message); this.status = status; this.extra = extra; }
}

const SCHEMA = `
CREATE TABLE IF NOT EXISTS contour (
  id TEXT PRIMARY KEY, name TEXT NOT NULL, description TEXT NOT NULL DEFAULT '', rank INTEGER NOT NULL,
  never_out INTEGER NOT NULL DEFAULT 0, quotable_ok INTEGER NOT NULL DEFAULT 0, version INTEGER NOT NULL DEFAULT 1,
  separate_storage INTEGER NOT NULL DEFAULT 0,
  created_seq INTEGER NOT NULL, origin TEXT NOT NULL, created_at INTEGER NOT NULL, updated_at INTEGER NOT NULL,
  deleted_at INTEGER, merged_into TEXT);
CREATE TABLE IF NOT EXISTS floor (source TEXT PRIMARY KEY, contours TEXT NOT NULL, at INTEGER NOT NULL);
CREATE TABLE IF NOT EXISTS override (kind TEXT NOT NULL, key TEXT NOT NULL, sha256 TEXT NOT NULL, contours TEXT NOT NULL,
  at INTEGER NOT NULL, PRIMARY KEY (kind, key, sha256));
CREATE TABLE IF NOT EXISTS mark (key TEXT NOT NULL, sha256 TEXT NOT NULL, contours TEXT NOT NULL, at INTEGER NOT NULL,
  PRIMARY KEY (key, sha256));
CREATE TABLE IF NOT EXISTS statement (id TEXT PRIMARY KEY, text TEXT NOT NULL, contours TEXT NOT NULL,
  created_at INTEGER NOT NULL, updated_at INTEGER NOT NULL);
CREATE TABLE IF NOT EXISTS change (seq INTEGER PRIMARY KEY AUTOINCREMENT, op TEXT NOT NULL, body TEXT NOT NULL,
  by TEXT NOT NULL, at INTEGER NOT NULL, prev TEXT NOT NULL, hash TEXT NOT NULL, sig TEXT);
CREATE TABLE IF NOT EXISTS kv (k TEXT PRIMARY KEY, v TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS auto_kind (id TEXT PRIMARY KEY, kind TEXT NOT NULL);
`;

export const NAME_MAX = 40;
export const DESCRIPTION_MAX = 300;
export const STATEMENT_MAX = 280;
const MAX_CONTOURS = 30;
const AUTO_ID = /^ct_[a-z2-7]{12}$/;   // graph-tools/contour_parts.py new_id
// The kinds a part may be (frontdesk/circle_parts.json, the kinds `per: "part"`; graph-tools/contour_parts.py KIND_IDS)
export const PART_KINDS = ['work', 'interests', 'personal_life'];
const GENESIS = '0'.repeat(64);
const B32 = 'abcdefghijklmnopqrstuvwxyz234567';
const SUMMARY_MS = 20_000;
const CONTACT_MS = 4000;          // the asks list waits no longer than this for a first-time asker's suggestion

/** The words of the Contours screens (interface text: docs/NO_VOCABULARIES.md allows it by name). */
export const WORDS = {
  save: 'Save', cancel: 'Cancel', confirm: 'Confirm', done: 'Done', edit: 'Edit', add: 'Add',
  rename: 'Rename', merge: 'Merge into…', split: 'Split in two', delete: 'Delete', describe: 'Change the description',
  addContour: 'Add a part', name: 'Name', description: 'What belongs here',
  right: 'Right', moveTo: 'Move to…', also: 'Also…', quote: 'May be quoted', unquote: 'Not to be quoted',
  review: 'Check labels', findToQuote: 'Find facts to quote', search: 'Search these facts',
  floors: 'Where things come from', statements: 'Things people may know about me', unsorted: 'Not sorted yet',
  newStatement: 'Write one', statement: 'In your own words', contoursFor: 'Its parts',
  confirmFloors: 'Confirm', noFloor: 'No floor', suggested: 'Suggested', reason: 'Why',
  propose: 'Suggest my parts', proposeAgain: 'Suggest again', acceptProposal: 'Use these parts',
  proposal: 'Your suggested parts', never_out: 'Never leaves', quotable_ok: 'May be quoted', separate_storage: 'Locked away',
  neverOut: 'Never leaves', quotableOk: 'May be quoted', addStatement: 'Write one', contours: 'Parts of my data',
  byFloor: 'Set by where it comes from', byModel: 'Sorted by Suslik', byOwner: 'Sorted by you',
  splitFirst: 'First part', splitSecond: 'Second part', mergeInto: 'Merge into',
  unsure: 'Suslik is not sure', sample: 'A random check of a confident label', unsortedWhy: 'Suslik found no part for it',
  match: 'Matches your search', namesSomeone: 'Names someone else', statesDetail: 'States an exact time, place or routine',
  stale: 'This changed since you saw it. The list is fresh again.',
  needsServer: 'This needs a connection to your server, to show what it changes first.',
  offline: 'Offline: your changes are saved and go through when you are online.',
};

const FLAG_HELP = {
  never_out: 'Nothing in this part ever leaves, whatever you allow later.',
  quotable_ok: 'Facts in this part may be marked to be quoted word for word, once you allow it.',
  // what the keyring does today and no more: the vault's notes are not covered (docs/CIRCLES.md D14); in English and
  // Russian in frontdesk/core_words.json too (contour.lockedAwayHelp)
  separate_storage: 'Its facts and conversations are kept encrypted under a key of their own, and only what you allow can open them: your assistant while it reads mail, for example, cannot. Your notes are not covered: they stay readable in your vault, on your devices and to your assistant. None of this protects against someone who has the server itself or a copy of its disk.',
};

const NO_KEYRING = 'Nothing can be locked away here: this server does not run the keyring, which keeps the keys.';
// the help of a contour that has the flag all the same (from a version that offered it, or a merge with such a one)
const NOT_LOCKED = 'This server does not run the keyring, so nothing new in this part is encrypted.';

/** The owner's flags on a contour, in the order the apps show them. separate_storage is phase 5 (docs/CIRCLES.md §11) and
 *  offered only where the keyring is on (SUSLIK_KEYRING=on): without it nothing is locked away. */
export const FLAGS = ['never_out', 'quotable_ok', 'separate_storage'];

const REFUSED = {
  unsorted: 'It is not sorted yet.',
  mentions_others: 'It is about someone else.',
  names_someone: 'It names someone from your people.',
  never_out: 'It is in a part that never leaves.',
  not_quotable: 'One of its parts may not be quoted.',
  not_fact: 'Only facts can be quoted.',
};

const nf = new Intl.NumberFormat('en');
const num = (n) => nf.format(Math.round(Number(n) || 0));
const plural = (n, one, many) => `${num(n)} ${Math.round(n) === 1 ? one : many}`;

/** "about 10 minutes" / "about 3 hours" / "about 2 days" */
export function duration (seconds) {
  const s = Math.max(0, Number(seconds) || 0);
  if (s < 90) return 'about a minute';
  if (s < 90 * 60) return `about ${plural(Math.round(s / 60), 'minute', 'minutes')}`;
  if (s < 36 * 3600) return `about ${plural(Math.round(s / 3600), 'hour', 'hours')}`;
  return `about ${plural(Math.round(s / 86400), 'day', 'days')}`;
}

export function money (usd) {
  const v = Number(usd) || 0;
  if (v > 0 && v < 0.01) return 'less than a cent';
  return `$${v < 10 ? v.toFixed(2) : nf.format(Math.round(v))}`;
}

const newId = (prefix) => prefix + [...crypto.randomBytes(8)].map((b) => B32[b % 32]).join('');
const nowS = () => Math.floor(Date.now() / 1000);
const sha = (s) => crypto.createHash('sha256').update(s).digest('hex');
const canonical = (v) => JSON.stringify(v, Object.keys(v).sort());

function clean (s, max, what) {
  const v = String(s ?? '').replace(/\s+/g, ' ').trim();
  if (!v) throw new ContoursError(400, `${what} is empty`);
  if (v.length > max) throw new ContoursError(400, `${what} is longer than ${max} characters`);
  if (/[\u0000-\u001f\u007f-\u009f​-‏‪-‮⁦-⁩]/.test(v)) throw new ContoursError(400, `${what} has a hidden character`);
  return v;
}

const readJson = (file) => { try { return JSON.parse(fs.readFileSync(file, 'utf8')); } catch { return null; } };

export class Contours {
  /**
   * @param dir        the circles directory (SUSLIK_CIRCLES_DIR); empty: circles off (every route 404)
   * @param graphTools graph-tools's base URL; bearerFile: the bearer its /circles routes take
   * @param keyring    this instance runs the keyring (SUSLIK_KEYRING=on): a contour can be locked away
   */
  constructor ({ dir, graphTools = '', bearerFile = '', keyring = false, fetchImpl = globalThis.fetch, log = () => {}, now = nowS }) {
    this.dir = dir || '';
    this.url = String(graphTools || '').replace(/\/+$/, '');
    this.bearerFile = bearerFile;
    this.keyring = keyring === true;
    this.fetch = fetchImpl;
    this.log = log;
    this.now = now;
    this.summaryCache = null;
    if (!this.enabled) return;
    for (const d of ['core', 'defs']) fs.mkdirSync(path.join(this.dir, d), { recursive: true });
    this.db = new DatabaseSync(path.join(this.dir, 'core', 'circles.db'));
    this.db.exec('PRAGMA journal_mode=WAL');
    this.db.exec(SCHEMA);
    // a store made before phase 5 has no separate_storage column yet
    if (!this.db.prepare('PRAGMA table_info(contour)').all().some((c) => c.name === 'separate_storage')) {
      this.db.exec('ALTER TABLE contour ADD COLUMN separate_storage INTEGER NOT NULL DEFAULT 0');
    }
    if (!fs.existsSync(this.defsFile)) this.publish();
  }

  /** The contours of this instance's settings (src/config.js). */
  static from (config, log) {
    const { dir, bearerFile, keyring } = config.circles || {};
    return new Contours({ dir, graphTools: config.graphTools?.url, bearerFile, keyring, log });
  }

  get enabled () { return !!this.dir; }
  get defsFile () { return path.join(this.dir, 'defs', 'defs.json'); }
  labels (name) { return readJson(path.join(this.dir, 'labels', name)); }

  // ── the store ────────────────────────────────────────────────────────────────────────────────────────────────
  kv (k, dflt = null) { const r = this.db.prepare('SELECT v FROM kv WHERE k = ?').get(k); return r ? JSON.parse(r.v) : dflt; }
  setKv (k, v) { this.db.prepare('INSERT OR REPLACE INTO kv (k, v) VALUES (?, ?)').run(k, JSON.stringify(v)); }

  all () { return this.db.prepare('SELECT * FROM contour ORDER BY rank, created_seq').all(); }
  live () { return this.all().filter((c) => c.deleted_at == null); }
  contour (id) { return this.db.prepare('SELECT * FROM contour WHERE id = ?').get(id); }
  liveContour (id) {
    const c = this.contour(String(id || ''));
    if (!c || c.deleted_at != null) throw new ContoursError(404, 'No such part');
    return c;
  }

  head () { return this.db.prepare('SELECT seq, hash FROM change ORDER BY seq DESC LIMIT 1').get() || { seq: 0, hash: GENESIS }; }

  /** One change: its record in the hash chain, the store changed by fn, and defs.json published, all or nothing. */
  change (op, body, by, fn) {
    this.db.exec('BEGIN IMMEDIATE');
    try {
      const h = this.head();
      const seq = h.seq + 1;
      const at = this.now();
      const out = fn(seq, at);
      const record = { seq, op, body, at, prev: h.hash };
      this.db.prepare('INSERT INTO change (seq, op, body, by, at, prev, hash) VALUES (?, ?, ?, ?, ?, ?, ?)')
        .run(seq, op, JSON.stringify(body), by, at, h.hash, sha(h.hash + canonical(record)));
      this.db.exec('COMMIT');
      this.summaryCache = null;
      this.publish();
      return out;
    } catch (e) {
      this.db.exec('ROLLBACK');
      throw e;
    }
  }

  /** defs.json: what the labelling job and graph-tools read (graph-tools/contours.py defs_from). */
  publish () {
    const h = this.head();
    const defs = {
      v: 1, seq: h.seq, head: h.hash,
      contours: this.all().map((c) => ({
        id: c.id, name: c.name, description: c.description, version: c.version, rank: c.rank,
        never_out: !!c.never_out, quotable_ok: !!c.quotable_ok, separate_storage: !!c.separate_storage,
        created_seq: c.created_seq, origin: c.origin,
        deleted: c.deleted_at != null, merged_into: c.merged_into || null,
      })),
      floors: Object.fromEntries(this.db.prepare('SELECT source, contours FROM floor ORDER BY source').all().map((f) => [f.source, JSON.parse(f.contours)])),
      overrides: this.db.prepare('SELECT kind, key, sha256, contours FROM override ORDER BY kind, key').all()
        .map((o) => ({ kind: o.kind, key: o.key, sha256: o.sha256, contours: JSON.parse(o.contours) })),
      marks: this.db.prepare('SELECT key, sha256 FROM mark ORDER BY key').all().map((m) => ({ key: m.key, sha256: m.sha256 })),
      wants: { propose: this.kv('want_propose', 0) },
    };
    const tmp = `${this.defsFile}.${process.pid}.tmp`;
    fs.writeFileSync(tmp, JSON.stringify(defs) + '\n', { mode: 0o644 });
    fs.renameSync(tmp, this.defsFile);
  }

  // ── graph-tools ──────────────────────────────────────────────────────────────────────────────────────────────
  async tools (method, route, body = null) {
    if (!this.url) throw new ContoursError(503, 'The review is not available on this server');
    let token = '';
    try { token = fs.readFileSync(this.bearerFile, 'utf8').trim(); } catch {}
    let r;
    try {
      r = await this.fetch(`${this.url}${route}`, {
        method, headers: { authorization: `Bearer ${token}`, ...(body ? { 'content-type': 'application/json' } : {}) },
        body: body ? JSON.stringify(body) : undefined, signal: AbortSignal.timeout(60_000),
      });
    } catch (e) {
      this.log(`contours: graph-tools ${route}: ${e.message}`);
      throw new ContoursError(503, 'Memory cannot be reached just now. Try again in a minute.');
    }
    const j = await r.json().catch(() => ({}));
    if (r.status === 404) throw new ContoursError(404, 'No such part');
    if (r.status === 400) throw new ContoursError(400, 'Type at least two letters to search');
    if (!r.ok) {
      this.log(`contours: graph-tools ${route} answered ${r.status}`);
      throw new ContoursError(503, 'Memory cannot be reached just now. Try again in a minute.');
    }
    return j;
  }

  /** How often he writes to these people (graph-tools /circles/contact): {registry id: {circle, reason}} for those
   *  Suslik may suggest a circle for, or null when it cannot be had within CONTACT_MS: the asks list never waits
   *  longer, and then suggests nothing (src/circles-proxy.js suggestCircles). */
  async contact (ids) {
    if (!this.url || !Array.isArray(ids) || !ids.length) return null;
    let token = '';
    try { token = fs.readFileSync(this.bearerFile, 'utf8').trim(); } catch {}
    try {
      const r = await this.fetch(`${this.url}/circles/contact`, {
        method: 'POST', headers: { authorization: `Bearer ${token}`, 'content-type': 'application/json' },
        body: JSON.stringify({ ids }), signal: AbortSignal.timeout(CONTACT_MS),
      });
      if (!r.ok) {
        this.log(`contours: graph-tools /circles/contact answered ${r.status}`);
        return null;
      }
      const j = await r.json();
      return j && typeof j.people === 'object' && j.people && !Array.isArray(j.people) ? j.people : null;
    } catch (e) {
      this.log(`contours: graph-tools /circles/contact: ${e.name}`);
      return null;
    }
  }

  /** The counts per contour (graph-tools tallies the labels), kept a few seconds; null when it cannot be had. */
  async summary () {
    if (this.summaryCache && Date.now() - this.summaryCache.at < SUMMARY_MS) return this.summaryCache.body;
    try {
      const body = await this.tools('GET', '/circles/summary');
      this.summaryCache = { at: Date.now(), body };
      return body;
    } catch {
      return this.summaryCache?.body || null;
    }
  }

  // ── the page ─────────────────────────────────────────────────────────────────────────────────────────────────
  rates (status) {
    const e = status?.everything;
    const items = Math.max(1, Number(e?.items) || 0);
    return { usd: (Number(e?.usd) || 0) / items, seconds: (Number(e?.seconds) || 0) / items };
  }

  proposalState () {
    const want = this.kv('want_propose', 0);
    const p = this.labels('proposals.json');
    if (!want) return { state: 'none', p };
    if (!p || Number(p.seq) < want) return { state: 'working', p };
    if (p.error || !(p.contours || []).length) return { state: 'failed', p };
    return { state: 'ready', p };
  }

  floorsMissing (status) {
    const have = new Set(this.db.prepare('SELECT source FROM floor').all().map((f) => f.source));
    const live = new Set(this.live().map((c) => c.id));
    const broken = new Set(this.db.prepare('SELECT source, contours FROM floor').all()
      .filter((f) => JSON.parse(f.contours).some((id) => !live.has(this.resolve(id)))).map((f) => f.source));
    return Object.keys(status?.sources || {}).filter((s) => !have.has(s) || broken.has(s));
  }

  resolve (id) {
    let c = this.contour(id);
    for (let i = 0; c && i < MAX_CONTOURS * 4; i += 1) {
      if (c.deleted_at == null) return c.id;
      if (!c.merged_into) return null;
      c = this.contour(c.merged_into);
    }
    return null;
  }

  /** The parts made automatically from his memory (graph-tools/contour_parts.py writes labels/parts.json): each one
   *  this store has never had is added, named and described as the job named it, with origin "auto" and every flag
   *  off. Nothing else is ever done with them here: a part he renamed, changed, merged or deleted is his, and an id
   *  this store has had is never added again. Up to MAX_CONTOURS live parts in all; a name he already uses is skipped,
   *  and so is a part without a kind (work, interests, personal_life): the job's kind is kept beside it (auto_kind) and
   *  given with the part as `kind`, which his app signs with the name in his one Confirm on Circles. */
  syncAuto () {
    const list = this.labels('parts.json')?.parts;
    if (!Array.isArray(list) || !list.length) return 0;
    const have = new Set(this.all().map((c) => c.id));
    const live = this.live();
    const names = new Set(live.map((c) => c.name.normalize('NFKC').toLocaleLowerCase()));
    const add = [];
    for (const p of list) {
      const id = String(p?.id ?? '');
      if (!AUTO_ID.test(id) || have.has(id) || live.length + add.length >= MAX_CONTOURS) continue;
      if (!PART_KINDS.includes(p.kind)) continue;
      let c;
      try { c = this.input({ name: p.name, description: p.description }); } catch { continue; }
      const folded = c.name.normalize('NFKC').toLocaleLowerCase();
      if (names.has(folded)) continue;
      names.add(folded);
      have.add(id);
      add.push({ id, name: c.name, description: c.description, kind: p.kind });
    }
    if (!add.length) return 0;
    this.change('contour.auto', { contours: add.map((c) => ({ id: c.id, name: c.name, description: sha(c.description), kind: c.kind })) }, 'contour-parts', (seq, at) => {
      let rank = (live.at(-1)?.rank ?? -1) + 1;
      for (const c of add) {
        this.db.prepare("INSERT INTO contour (id, name, description, rank, never_out, quotable_ok, separate_storage, version, created_seq, origin, created_at, updated_at) VALUES (?, ?, ?, ?, 0, 0, 0, 1, ?, 'auto', ?, ?)")
          .run(c.id, c.name, c.description, rank++, seq, at, at);
        this.db.prepare('INSERT OR REPLACE INTO auto_kind (id, kind) VALUES (?, ?)').run(c.id, c.kind);
      }
    });
    return add.length;
  }

  async page () {
    this.syncAuto();
    const status = this.labels('status.json') || {};
    const live = this.live();
    const sum = live.length ? await this.summary() : null;
    const per = sum?.contours || {};
    const total = Number(status.total) || 0;
    const done = Number(sum?.labelled) || 0;
    const { state: pstate } = this.proposalState();
    let state = 'ready';
    let action = null;
    if (!live.length) {
      state = pstate === 'working' ? 'proposing' : pstate === 'ready' ? 'proposal' : 'start';
      action = state === 'proposal' ? { id: 'proposal', label: WORDS.proposal } : state === 'start' ? { id: 'propose', label: WORDS.propose } : null;
    } else if (live.some((c) => c.origin === 'auto')) {
      // the parts job (graph-tools/contour_parts.py) made them and put every fact in one itself: no floors to confirm
      // and no sorting to wait for, so his app shows them at once, for his one Confirm on Circles
    } else if (this.floorsMissing(status).length) {
      state = 'floors';
      action = { id: 'floors', label: WORDS.floors };
    } else if (total && done < total) state = 'labelling';
    const est = status.everything;
    const texts = {
      start: 'Parts of your data are your own labels for what your memory holds, so that later you can decide what may ever be shared, and with whom. Suslik suggests a first set from a sample of your memory; you change it as you like. Nothing is shared with anyone now.',
      proposing: 'Suslik is reading a small sample of your memory to suggest parts. This takes a few minutes.',
      proposal: 'Here is a first set. Rename, change, delete or add before anything is sorted.',
      floors: 'Before sorting starts, say which parts everything from each source should be in at least.',
      labelling: 'Suslik is sorting your memory into your parts, newest first. Check its labels when it is unsure.',
      ready: 'Your memory is sorted into your parts. Check the labels Suslik was unsure about.',
    };
    let banner = null;
    if (pstate === 'failed' && !live.length) banner = { text: 'Suslik could not suggest parts this time. Ask again, or add your own.', tone: 'warning' };
    else if (live.length && !sum) banner = { text: 'The counts cannot be read just now; they come back when memory can be reached.', tone: 'warning' };
    else if (status.error && state === 'labelling') banner = { text: 'Sorting paused after some items failed; it tries again on its next run.', tone: 'warning' };
    const cost = status.cost || {};
    return {
      state, title: 'Parts of my data', text: texts[state], banner,
      estimate: est && Number(est.items) ? {
        items: est.items, seconds: est.seconds, usd: est.usd,
        text: `Sorting all ${plural(est.items, 'item', 'items')} in your memory takes ${duration(est.seconds)} and costs about ${money(est.usd)}, within a daily limit of ${money(cost.day_cap || 0)}.`,
      } : null,
      progress: { done, total, text: total ? `${num(Math.min(done, total))} of ${plural(total, 'item', 'items')} sorted` : 'Nothing counted yet' },
      action,
      contours: live.map((c) => this.contourView(c, per[c.id])),
      unsorted: {
        items: sum?.unsorted?.items || 0, queue: sum?.unsorted?.queue || 0, name: WORDS.unsorted,
        line: `${plural(sum?.unsorted?.items || 0, 'item', 'items')} · ${num(sum?.unsorted?.queue || 0)} to check`,
      },
      links: live.length ? [
        { id: 'statements', title: WORDS.statements, line: `${plural(this.db.prepare('SELECT count(*) n FROM statement').get().n, 'sentence', 'sentences')}` },
        { id: 'floors', title: WORDS.floors, line: this.floorsMissing(status).length ? 'Some sources wait for you' : 'Every source confirmed' },
        { id: 'quote', title: WORDS.findToQuote, line: `${plural(this.db.prepare('SELECT count(*) n FROM mark').get().n, 'fact', 'facts')} marked` },
      ] : [],
      cost: { usd: cost.usd || 0, text: `Sorting has cost about ${money(cost.usd || 0)} so far` },
      words: WORDS,
      updated: status.updated || null,
    };
  }

  /** Whether the apps show a flag's switch on this contour: without the keyring, only where it is already on (an
   *  earlier version offered it everywhere), so that he can turn it off. */
  offered (id, c) { return id !== 'separate_storage' || this.keyring || !!c[id]; }

  help (id) { return id === 'separate_storage' && !this.keyring ? NOT_LOCKED : FLAG_HELP[id]; }

  /** Locking away is refused without the keyring: it would promise what nothing here does. */
  mayLock (on) { if (on && !this.keyring) throw new ContoursError(400, NO_KEYRING); }

  /** The kind the parts job gave an automatic part (work, interests, personal_life), or null. */
  autoKind (id) {
    return this.db.prepare('SELECT kind FROM auto_kind WHERE id = ?').get(id)?.kind ?? null;
  }

  contourView (c, n = null) {
    const items = n?.items || 0;
    const share = (k) => (items ? Math.round((n[k] / items) * 100) / 100 : 0);
    const kind = this.autoKind(c.id);
    return {
      id: c.id, name: c.name, description: c.description, version: c.version,
      // an automatic part's kind, for his app to sign with its name (a part he made himself has none here)
      ...(kind ? { kind } : {}),
      items, queue: n?.queue || 0, shares: { floor: share('floor'), model: share('model'), owner: share('owner') },
      line: `${plural(items, 'item', 'items')} · ${num(n?.queue || 0)} to check`,
      flags: FLAGS.filter((id) => this.offered(id, c)).map((id) => ({ id, label: WORDS[id], on: !!c[id], help: this.help(id) })),
      badges: FLAGS.filter((id) => c[id] && (id !== 'separate_storage' || this.keyring)).map((id) => WORDS[id]),
    };
  }

  // ── the proposal ─────────────────────────────────────────────────────────────────────────────────────────────
  ask (by) {
    const seq = this.kv('want_propose', 0) + 1;
    this.change('contour.propose', { want: seq }, by, () => this.setKv('want_propose', seq));
    return this.page();
  }

  proposals () {
    const { state, p } = this.proposalState();
    const texts = {
      none: 'Suslik has not suggested parts yet.',
      working: 'Suslik is reading a small sample of your memory to suggest parts. This takes a few minutes.',
      ready: 'Suggested from a random sample of your memory. Each flag says why; you decide.',
      failed: 'Suslik could not suggest parts this time.',
    };
    return {
      state, title: WORDS.proposal, text: texts[state], error: state === 'failed' ? 'Ask again, or add your own parts.' : null,
      contours: state === 'ready' ? p.contours.map((c, i) => ({ key: `p${i + 1}`, ...c, quotable_ok: { ...c.quotable_ok } })) : [],
      words: WORDS, made: state === 'ready' ? p.made : null,
    };
  }

  // ── changing contours ────────────────────────────────────────────────────────────────────────────────────────
  input (c) {
    return {
      name: clean(c?.name, NAME_MAX, 'A name'),
      description: c?.description == null || String(c.description).trim() === '' ? '' : clean(c.description, DESCRIPTION_MAX, 'A description'),
      never_out: c?.never_out === true ? 1 : 0,
      quotable_ok: c?.quotable_ok === true ? 1 : 0,
      separate_storage: c?.separate_storage === true ? 1 : 0,
    };
  }

  uniqueNames (names) {
    const folded = names.map((n) => n.normalize('NFKC').toLocaleLowerCase());
    if (new Set(folded).size !== folded.length) throw new ContoursError(400, 'Two parts have one name');
  }

  async create (body, by) {
    const list = Array.isArray(body?.contours) ? body.contours : null;
    if (!list || !list.length) throw new ContoursError(400, 'contours must be a list');
    const add = list.map((c) => this.input(c));
    this.mayLock(add.some((c) => c.separate_storage));
    const live = this.live();
    if (live.length + add.length > MAX_CONTOURS) throw new ContoursError(400, `At most ${MAX_CONTOURS} contours`);
    this.uniqueNames([...live.map((c) => c.name), ...add.map((c) => c.name)]);
    const origin = live.length || this.db.prepare('SELECT count(*) n FROM change WHERE op = ?').get('contour.add').n ? 'add' : 'proposal';
    this.change('contour.add', { contours: add.map((c) => ({ ...c, description: sha(c.description) })) }, by, (seq, at) => {
      let rank = (live.at(-1)?.rank ?? -1) + 1;
      for (const c of add) {
        this.db.prepare('INSERT INTO contour (id, name, description, rank, never_out, quotable_ok, separate_storage, version, created_seq, origin, created_at, updated_at) VALUES (?, ?, ?, ?, ?, ?, ?, 1, ?, ?, ?, ?)')
          .run(newId('ct_'), c.name, c.description, rank++, c.never_out, c.quotable_ok, c.separate_storage, seq, origin, at, at);
      }
    });
    return this.page();
  }

  checkVersion (c, v) {
    if (Number(v) !== c.version) throw new ContoursError(409, 'This part changed since you saw it', { contour: this.contourView(c) });
  }

  async patch (id, body, by) {
    const c = this.liveContour(id);
    this.checkVersion(c, body?.version);
    const set = {};
    if (body.name !== undefined) set.name = clean(body.name, NAME_MAX, 'A name');
    if (body.description !== undefined) {
      const d = String(body.description ?? '').trim() === '' ? '' : clean(body.description, DESCRIPTION_MAX, 'A description');
      if (d !== c.description) set.description = d;
    }
    for (const f of FLAGS) {
      if (body[f] !== undefined) {
        if (typeof body[f] !== 'boolean') throw new ContoursError(400, `${f} must be true or false`);
        if (f === 'separate_storage') this.mayLock(body[f] && !c[f]);
        set[f] = body[f] ? 1 : 0;
      }
    }
    if (body.rank !== undefined) {
      if (!Number.isInteger(body.rank)) throw new ContoursError(400, 'rank must be a whole number');
      set.rank = body.rank;
    }
    if (set.name) this.uniqueNames([...this.live().filter((x) => x.id !== c.id).map((x) => x.name), set.name]);
    if (!Object.keys(set).length) return this.page();
    this.change('contour.update', { id: c.id, base_version: c.version, ...set, ...(set.description != null ? { description: sha(set.description) } : {}) }, by, (seq, at) => {
      const version = c.version + (set.description != null ? 1 : 0);
      const cols = Object.keys(set);
      this.db.prepare(`UPDATE contour SET ${cols.map((k) => `${k} = ?`).join(', ')}, version = ?, updated_at = ? WHERE id = ?`)
        .run(...cols.map((k) => set[k]), version, at, c.id);
      // marks were confirmed under the old flags: a contour that may no longer be quoted voids them
      if (set.quotable_ok === 0) this.voidMarks([c.id]);
    });
    return this.page();
  }

  voidMarks (ids) {
    const gone = new Set(ids);
    for (const m of this.db.prepare('SELECT key, sha256, contours FROM mark').all()) {
      if (JSON.parse(m.contours).some((id) => gone.has(id))) this.db.prepare('DELETE FROM mark WHERE key = ? AND sha256 = ?').run(m.key, m.sha256);
    }
  }

  async remove (id, version, by) {
    const c = this.liveContour(id);
    this.checkVersion(c, version);
    this.change('contour.delete', { id: c.id, base_version: c.version }, by, (seq, at) => {
      this.db.prepare('UPDATE contour SET deleted_at = ?, updated_at = ? WHERE id = ?').run(at, at, c.id);
      this.voidMarks([c.id]);
    });
    return this.page();
  }

  async merge (body, by) {
    const a = this.liveContour(body?.from);
    const b = this.liveContour(body?.into);
    if (a.id === b.id) throw new ContoursError(400, 'A part cannot be merged into itself');
    this.checkVersion(a, body?.versions?.[a.id]);
    this.checkVersion(b, body?.versions?.[b.id]);
    this.change('contour.merge', { from: a.id, into: b.id, base_versions: { [a.id]: a.version, [b.id]: b.version } }, by, (seq, at) => {
      this.db.prepare('UPDATE contour SET deleted_at = ?, merged_into = ?, updated_at = ? WHERE id = ?').run(at, b.id, at, a.id);
      // the strictest flags: never_out if either had it, quotable_ok only if both did
      // and kept apart if either was (docs/CIRCLES.md §11: never weaker than either part)
      this.db.prepare('UPDATE contour SET never_out = ?, quotable_ok = ?, separate_storage = ?, rank = ?, updated_at = ? WHERE id = ?')
        .run(a.never_out || b.never_out ? 1 : 0, a.quotable_ok && b.quotable_ok ? 1 : 0, a.separate_storage || b.separate_storage ? 1 : 0, Math.min(a.rank, b.rank), at, b.id);
      this.voidMarks([a.id, b.id]);
    });
    return this.page();
  }

  async split (body, by) {
    const a = this.liveContour(body?.id);
    this.checkVersion(a, body?.version);
    const into = Array.isArray(body?.into) ? body.into : [];
    if (into.length !== 2) throw new ContoursError(400, 'A split makes exactly two parts');
    const parts = into.map((c) => ({ ...this.input({ ...c, never_out: !!a.never_out, separate_storage: !!a.separate_storage }), quotable_ok: 0 }));
    this.uniqueNames([...this.live().filter((x) => x.id !== a.id).map((x) => x.name), ...parts.map((p) => p.name)]);
    this.change('contour.split', { id: a.id, base_version: a.version, into: parts.map((p) => ({ ...p, description: sha(p.description) })) }, by, (seq, at) => {
      this.db.prepare('UPDATE contour SET deleted_at = ?, updated_at = ? WHERE id = ?').run(at, at, a.id);
      const rank = a.rank;
      for (const p of parts) {
        this.db.prepare('INSERT INTO contour (id, name, description, rank, never_out, quotable_ok, separate_storage, version, created_seq, origin, created_at, updated_at) VALUES (?, ?, ?, ?, ?, ?, ?, 1, ?, ?, ?, ?)')
          .run(newId('ct_'), p.name, p.description, rank, p.never_out, 0, p.separate_storage, seq, 'split', at, at);
      }
      this.voidMarks([a.id]);
    });
    return this.page();
  }

  /** What an edit costs before he confirms it: "N items will be checked again; about …, about …", and what narrows. */
  async preview (body) {
    const op = String(body?.op || '');
    const status = this.labels('status.json') || {};
    const sum = await this.summary();
    if (!sum && op !== 'add') throw new ContoursError(503, 'Memory cannot be reached just now. Try again in a minute.');
    const per = sum?.contours || {};
    const narrows = [];
    let items = 0;
    if (op === 'describe' || op === 'split' || op === 'delete') {
      const c = this.liveContour(body?.id);
      items = per[c.id]?.items || 0;
      if (op === 'delete') narrows.push(`Everything labelled ${c.name} is unsorted until it is sorted again, even with other labels.`);
      if (op === 'split') narrows.push(`Everything labelled ${c.name} is unsorted until it is sorted into the two new contours.`);
      if (op === 'split' && c.quotable_ok) narrows.push('Facts marked to be quoted from it are unmarked.');
    } else if (op === 'merge') {
      const a = this.liveContour(body?.id);
      const b = this.liveContour(body?.into);
      items = 0;
      narrows.push(`Everything labelled ${a.name} gets ${b.name}.`);
      if (a.never_out !== b.never_out) narrows.push(`${b.name} becomes a contour that never leaves.`);
      if (a.separate_storage !== b.separate_storage) {
        narrows.push(this.keyring ? `${b.name} is locked away under a key of its own.`
          : `${b.name} gets the setting too, but nothing new is encrypted: this server does not run the keyring.`);
      }
      if (b.quotable_ok && !a.quotable_ok) narrows.push(`Facts of ${b.name} may no longer be quoted.`);
      if (a.quotable_ok || b.quotable_ok) narrows.push('Facts marked to be quoted from either are unmarked.');
    } else if (op === 'add') {
      items = Number(status.total) || 0;
      narrows.push('Until they are sorted again, nothing can be quoted.');
    } else {
      throw new ContoursError(400, 'op is one of describe, merge, split, delete, add');
    }
    const r = this.rates(status);
    const usd = items * r.usd;
    const seconds = items * r.seconds;
    return {
      items, seconds: Math.round(seconds), usd: Math.round(usd * 100) / 100,
      text: items ? `${plural(items, 'item', 'items')} will be checked again; ${duration(seconds)}, about ${money(usd)}.` : 'Nothing needs to be checked again.',
      confirm: op === 'delete' ? WORDS.delete : WORDS.confirm,
      narrows,
    };
  }

  // ── floors ───────────────────────────────────────────────────────────────────────────────────────────────────
  floors () {
    const status = this.labels('status.json') || {};
    const sugg = this.labels('floors.json')?.sources || {};
    const have = Object.fromEntries(this.db.prepare('SELECT source, contours FROM floor').all().map((f) => [f.source, JSON.parse(f.contours)]));
    const missing = new Set(this.floorsMissing(status));
    const live = this.live();
    const liveIds = new Set(live.map((c) => c.id));
    const sources = Object.entries(status.sources || {}).map(([id, s]) => {
      const items = (s.episodes || 0) + (s.edges || 0);
      const confirmed = !missing.has(id);
      const floor = (have[id] || []).map((c) => this.resolve(c)).filter((c) => c && liveIds.has(c));
      return {
        id, label: s.label || id, items, others: id !== 'location',
        floor, suggested: (sugg[id]?.contours || []).filter((c) => liveIds.has(c)), reason: sugg[id]?.reason || null,
        confirmed,
        line: `${plural(items, 'item', 'items')} · ${confirmed ? (floor.length ? live.filter((c) => floor.includes(c.id)).map((c) => c.name).join(', ') : WORDS.noFloor) : 'not confirmed'}`,
      };
    });
    return {
      title: WORDS.floors,
      text: 'Everything from a source is in at least the parts you set here; Suslik can only add to them. Nothing from a source is sorted until you confirm it, even with no part.',
      words: WORDS, sources, contours: live.map((c) => ({ id: c.id, name: c.name })),
    };
  }

  setFloors (body, by) {
    const list = Array.isArray(body?.floors) ? body.floors : null;
    if (!list || !list.length) throw new ContoursError(400, 'floors must be a list');
    const known = new Set(Object.keys((this.labels('status.json') || {}).sources || {}));
    const live = new Set(this.live().map((c) => c.id));
    const set = list.map((f) => {
      const source = String(f?.source || '');
      if (!known.has(source)) throw new ContoursError(400, `Unknown source ${source}`);
      const cs = Array.isArray(f.contours) ? [...new Set(f.contours.map(String))] : null;
      if (!cs || cs.some((c) => !live.has(c))) throw new ContoursError(400, 'Every floor part must be one of yours');
      return { source, contours: cs.sort() };
    });
    this.change('contour.floor', { floors: set }, by, (seq, at) => {
      for (const f of set) this.db.prepare('INSERT OR REPLACE INTO floor (source, contours, at) VALUES (?, ?, ?)').run(f.source, JSON.stringify(f.contours), at);
    });
    return this.floors();
  }

  // ── the review queue, search and his answers ─────────────────────────────────────────────────────────────────
  item (i, live, status) {
    const word = { unsure: WORDS.unsure, sample: WORDS.sample, unsorted: WORDS.unsortedWhy, match: WORDS.match };
    return {
      ref: i.ref, kind: i.kind, sha256: i.sha256, text: i.text,
      source: status.sources?.[i.source]?.label || i.source, at: i.at || null,
      contours: (i.contours || []).filter((c) => live.has(c.id)),
      why: i.why, whyText: word[i.why] || '',
      notes: [...(i.mentions_others ? [WORDS.namesSomeone] : []), ...(i.states_detail ? [WORDS.statesDetail] : [])],
      quote: i.quote ? { on: !!i.quote.on, can: !!i.quote.can, why: i.quote.can ? null : (REFUSED[i.quote.why] || REFUSED.not_quotable) } : null,
    };
  }

  async review (id) {
    const unsorted = id === 'unsorted';
    const c = unsorted ? null : this.liveContour(id);
    const live = new Set(this.live().map((x) => x.id));
    const status = this.labels('status.json') || {};
    const got = await this.tools('GET', `/circles/review/${encodeURIComponent(unsorted ? 'unsorted' : c.id)}?limit=40`);
    return {
      contour: unsorted ? { id: 'unsorted', name: WORDS.unsorted, quotable_ok: false } : { id: c.id, name: c.name, quotable_ok: !!c.quotable_ok },
      title: unsorted ? WORDS.unsorted : c.name,
      text: unsorted ? 'Suslik found no part for these. Move each to the right one.'
        : 'Suslik was unsure about these, and a few are a random check of confident labels. Your answer becomes the label.',
      empty: 'Nothing to check here now.',
      items: (got.items || []).map((i) => this.item(i, live, status)), more: !!got.more, words: WORDS,
    };
  }

  async search (id, q) {
    const c = this.liveContour(id);
    const live = new Set(this.live().map((x) => x.id));
    const query = String(q || '').trim().slice(0, 200);
    if (query.length < 2) throw new ContoursError(400, 'Type at least two letters to search');
    const status = this.labels('status.json') || {};
    const got = await this.tools('GET', `/circles/search/${encodeURIComponent(c.id)}?q=${encodeURIComponent(query)}&limit=40`);
    return {
      contour: { id: c.id, name: c.name, quotable_ok: !!c.quotable_ok }, title: WORDS.findToQuote,
      text: c.quotable_ok ? 'Mark the facts you are happy to have quoted word for word. Nothing is shared now.'
        : 'Facts in this part may not be quoted; you can change that on the part.',
      empty: 'No fact in this part has these words.',
      items: (got.items || []).map((i) => this.item(i, live, status)), more: !!got.more, words: WORDS,
    };
  }

  async answer (body, by) {
    const list = Array.isArray(body?.items) ? body.items.slice(0, 200) : null;
    if (!list || !list.length) throw new ContoursError(400, 'items must be a list');
    const live = new Set(this.live().map((c) => c.id));
    for (const a of list) {
      if (!['right', 'move', 'also', 'quote', 'unquote'].includes(a?.do)) throw new ContoursError(400, 'do is one of right, move, also, quote, unquote');
      if ((a.do === 'move' || a.do === 'also') && !live.has(String(a.contour || ''))) throw new ContoursError(400, 'contour must be one of yours');
    }
    const got = (await this.tools('POST', '/circles/resolve', { items: list.map((a) => ({ ref: a.ref, sha256: a.sha256 })) })).items || {};
    const stale = [];
    const refused = [];
    const apply = [];
    for (const a of list) {
      const r = got[a.ref];
      if (!r || !r.current) { stale.push(a.ref); continue; }
      const [kind, key] = String(a.ref).split(/:(.*)/s);
      if (a.do === 'quote' || a.do === 'unquote') {
        if (kind !== 'edge') { refused.push({ ref: a.ref, why: REFUSED.not_fact }); continue; }
        if (a.do === 'quote' && !r.quote?.ok) { refused.push({ ref: a.ref, why: REFUSED[r.quote?.why] || REFUSED.not_quotable }); continue; }
        apply.push({ type: a.do, key, sha256: a.sha256, contours: r.contours });
        continue;
      }
      let cs;
      if (a.do === 'right') cs = (r.model || []).filter((c) => live.has(c));
      else if (a.do === 'move') cs = [a.contour];
      else cs = [...new Set([...(r.contours || []).filter((c) => live.has(c)), a.contour])];
      if (!cs.length && !(r.floor || []).length) { refused.push({ ref: a.ref, why: 'Choose a part for it.' }); continue; }
      apply.push({ type: 'label', kind, key, sha256: a.sha256, contours: cs.sort() });
    }
    if (apply.length) {
      this.change('contour.label', { answers: apply.map((x) => ({ ...x })) }, by, (seq, at) => {
        for (const x of apply) {
          if (x.type === 'label') this.db.prepare('INSERT OR REPLACE INTO override (kind, key, sha256, contours, at) VALUES (?, ?, ?, ?, ?)').run(x.kind, x.key, x.sha256, JSON.stringify(x.contours), at);
          else if (x.type === 'quote') this.db.prepare('INSERT OR REPLACE INTO mark (key, sha256, contours, at) VALUES (?, ?, ?, ?)').run(x.key, x.sha256, JSON.stringify(x.contours), at);
          else this.db.prepare('DELETE FROM mark WHERE key = ?').run(x.key);
        }
      });
    }
    return { done: apply.length, stale, refused };
  }

  // ── statements ───────────────────────────────────────────────────────────────────────────────────────────────
  statements () {
    const live = this.live();
    const names = new Map(live.map((c) => [c.id, c.name]));
    return {
      title: WORDS.statements,
      text: 'Short sentences about yourself, in your own words, that you are happy for people to know. Later you choose who may receive each; nothing is shared now.',
      empty: 'Nothing written yet.',
      words: WORDS,
      contours: live.map((c) => ({ id: c.id, name: c.name })),
      statements: this.db.prepare('SELECT * FROM statement ORDER BY created_at, id').all().map((s) => {
        const cs = JSON.parse(s.contours);
        return { id: s.id, text: s.text, contours: cs, line: cs.map((c) => names.get(this.resolve(c)) || '').filter(Boolean).join(', '), updated: s.updated_at };
      }),
    };
  }

  async statementInput (body, old = null) {
    const text = body?.text !== undefined ? clean(body.text, STATEMENT_MAX, 'A sentence') : old.text;
    let cs = old ? JSON.parse(old.contours) : null;
    if (body?.contours !== undefined) {
      const live = new Set(this.live().map((c) => c.id));
      cs = Array.isArray(body.contours) ? [...new Set(body.contours.map(String))].sort() : null;
      if (!cs || !cs.length || cs.some((c) => !live.has(c))) throw new ContoursError(400, 'Choose at least one of your parts');
    }
    if (!cs || !cs.length) throw new ContoursError(400, 'Choose at least one of your parts');
    if (!old || text !== old.text) {
      const check = await this.tools('POST', '/circles/check', { text });
      if (check.names_someone) throw new ContoursError(400, 'This names someone from your people. Things people may know are about you only.', { code: 'names_someone' });
    }
    return { text, contours: cs };
  }

  async addStatement (body, by) {
    const s = await this.statementInput(body);
    this.change('statement.add', { text: sha(s.text), contours: s.contours }, by, (seq, at) => {
      this.db.prepare('INSERT INTO statement (id, text, contours, created_at, updated_at) VALUES (?, ?, ?, ?, ?)').run(newId('st_'), s.text, JSON.stringify(s.contours), at, at);
    });
    return this.statements();
  }

  async patchStatement (id, body, by) {
    const old = this.db.prepare('SELECT * FROM statement WHERE id = ?').get(String(id));
    if (!old) throw new ContoursError(404, 'No such sentence');
    const s = await this.statementInput(body, old);
    this.change('statement.update', { id: old.id, text: sha(s.text), contours: s.contours }, by, (seq, at) => {
      this.db.prepare('UPDATE statement SET text = ?, contours = ?, updated_at = ? WHERE id = ?').run(s.text, JSON.stringify(s.contours), at, old.id);
    });
    return this.statements();
  }

  removeStatement (id, by) {
    const old = this.db.prepare('SELECT * FROM statement WHERE id = ?').get(String(id));
    if (!old) throw new ContoursError(404, 'No such sentence');
    this.change('statement.delete', { id: old.id }, by, () => this.db.prepare('DELETE FROM statement WHERE id = ?').run(old.id));
    return this.statements();
  }
}

/** The owner's routes (docs/API.md "Contours"). Without circles every route is a 404, like an unknown path. */
export function registerContours (api, contours) {
  const run = (fn) => async (req, reply) => {
    if (!contours?.enabled) return reply.code(404).send({ error: 'Not found' });
    if (req.device.user_id !== 1) return reply.code(403).send({ error: 'Only the owner can see or change the parts of his data' });
    try {
      return await fn(req, reply);
    } catch (e) {
      if (e instanceof ContoursError) return reply.code(e.status).send({ error: e.message, ...e.extra });
      throw e;
    }
  };
  const by = (req) => `app:${req.device.name || req.device.id}`;
  const small = { bodyLimit: 16 * 1024 };
  api.get('/api/v1/contours', run(() => contours.page()));
  api.post('/api/v1/contours', small, run((req) => contours.create(req.body, by(req))));
  api.get('/api/v1/contours/proposals', run(() => contours.proposals()));
  api.post('/api/v1/contours/proposals', run((req) => contours.ask(by(req))));
  api.post('/api/v1/contours/preview', small, run((req) => contours.preview(req.body)));
  api.post('/api/v1/contours/merge', small, run((req) => contours.merge(req.body, by(req))));
  api.post('/api/v1/contours/split', small, run((req) => contours.split(req.body, by(req))));
  api.post('/api/v1/contours/labels', { bodyLimit: 64 * 1024 }, run((req) => contours.answer(req.body, by(req))));
  api.get('/api/v1/contours/floors', run(() => contours.floors()));
  api.put('/api/v1/contours/floors', small, run((req) => contours.setFloors(req.body, by(req))));
  api.patch('/api/v1/contours/:id', small, run((req) => contours.patch(req.params.id, req.body || {}, by(req))));
  api.delete('/api/v1/contours/:id', run((req) => contours.remove(req.params.id, (req.query || {}).version, by(req))));
  api.get('/api/v1/contours/:id/review', run((req) => contours.review(req.params.id)));
  api.get('/api/v1/contours/:id/search', run((req) => contours.search(req.params.id, (req.query || {}).q)));
  api.get('/api/v1/statements', run(() => contours.statements()));
  api.post('/api/v1/statements', small, run((req) => contours.addStatement(req.body, by(req))));
  api.patch('/api/v1/statements/:id', small, run((req) => contours.patchStatement(req.params.id, req.body || {}, by(req))));
  api.delete('/api/v1/statements/:id', run((req) => contours.removeStatement(req.params.id, by(req))));
}
