// SPDX-License-Identifier: AGPL-3.0-only

// The Graphs section of the apps (a tab of graphs that also helps debug the people database): his circles, one person's ties, how he knows someone, recent meetings with the
// people and topics they share, who is fading or new, and the graph's health and data problems with their fixes.
//
// graph-tools (the bot) builds every view from Memgraph and the people registry on plain HTTP routes
// (GET /graphs/<view>, graph-tools/graphs_api.py) on the bot's compose network, which this container joins. This
// module checks the owner's request, clamps its parameters, caches the answers and hides the backend. Contract:
// docs/API.md "Graphs".
//
// The views take seconds to build (measured live 2026-11-26: network 4–5 s, pulse 5 s, health 3.5–7.5 s, issues up to
// 9 s; 2026-12-11 on 366k facts: network 20 s, issues 15 s). graph-tools now keeps them built and answers at once with
// its last build (`builtAt`, which becomes `cachedAt` here), and an answer past its life is still served (`stale: true`) for up to a day while a fresh one loads behind it,
// and the section's own views (not one person's or a path) are kept in a file, so a restart of the gateway starts
// with them instead of seconds of waiting. A fix of the people registry (forget) drops every answer and builds the
// ones that were kept again at once, so the next request waits only for what is left of that.
//
// The experimental instance reads a read-only copy of the main instance's graph, from which a pass deletes the owner's
// sealed (locked-away) items. Until a pass has done that graph-tools refuses (503 `not_ready: "copy"`): every cached
// answer, in memory and in the file, is dropped then, and the refusal reaches the app. Each answer from the copy names
// the pass it was built after (`copyPass`); an answer from a new pass drops those of the others. On the copy
// (GRAPH_READ_ONLY_COPY=1) the gateway caches nothing at all: no file, no stale answer, no answer kept between
// requests (graph-tools keeps its own builds per pass), and an answer that names no pass is refused.

import fs from 'node:fs';
import path from 'node:path';
import { NAME_MAX as CIRCLE_NAME_MAX } from './circle-names.js';

export class GraphsError extends Error {
  constructor (status, message, extra = {}) { super(message); this.status = status; this.extra = extra; }
}

export const MAX_NODES = 80;
/** Circles only: every member of his circles, the apps reveal them by `rank` as he zooms in. */
export const MAX_NETWORK_NODES = 250;
const MIN = 60_000;
/** How old a cached answer may be and still be shown (stale) while a fresh one loads. */
export const MAX_STALE_MS = 24 * 60 * MIN;
/** What the owner can do with a fact from the review of dates (graph-tools graphs_api.fact_action). */
export const FACT_ACTIONS = ['date', 'remove', 'fine'];
/** A fact's id as the graph keeps it (a UUID); never a path or a query of its own. */
const FACT_ID = /^[0-9A-Za-z][0-9A-Za-z_-]{7,63}$/;
const ISSUE_KINDS = ['stale_source', 'junk_person', 'duplicate', 'unnamed_group', 'stray_namespace', 'bad_date'];

/** What the app is told while the read-only copy is not ready (graph-tools' own words stay in the log). */
const NOT_READY = 'Memory is being prepared. Try again in a minute.';
/** The pass a read-only copy's answer was built after, or null (the main instance's answers name none). */
const passOf = (body) => (typeof body?.copyPass === 'string' && body.copyPass ? body.copyPass : null);

/** view → upstream parameters (name → [min, max] for numbers, 'id' for a person id or name), cache lifetime, and
 *  whether it is one of the section's own views, kept in the cache file (a person's ties and paths are per question). */
export const VIEWS = {
  network: { params: { limit: [10, MAX_NETWORK_NODES] }, ttlMs: 10 * MIN, kept: true },
  person: { params: { id: 'id', limit: [5, MAX_NODES] }, ttlMs: 10 * MIN, kept: false },
  path: { params: { to: 'id', from: 'id', limit: [5, MAX_NODES] }, ttlMs: 10 * MIN, kept: false },
  meetings: { params: { days: [7, 730], limit: [10, MAX_NODES] }, ttlMs: 5 * MIN, kept: true },
  pulse: { params: { months: [3, 24], limit: [1, 50] }, ttlMs: 30 * MIN, kept: true },
  health: { params: {}, ttlMs: 1 * MIN, kept: true },
  issues: { params: { kind: 'kinds', limit: [1, 200] }, ttlMs: 5 * MIN, kept: true },
};
const isKept = (view) => VIEWS[view]?.kept === true;

/** The upstream query for a view: known parameters only, numbers clamped, ids checked. Throws GraphsError(400). */
export function cleanQuery (view, query = {}) {
  const spec = VIEWS[view];
  if (!spec) throw new GraphsError(404, `No graph view '${view}'`, { views: Object.keys(VIEWS) });
  const out = {};
  for (const [name, rule] of Object.entries(spec.params)) {
    const raw = query[name];
    if (raw == null || raw === '') continue;
    const v = String(raw).trim();
    if (Array.isArray(rule)) {
      const n = Number.parseInt(v, 10);
      if (!Number.isFinite(n)) throw new GraphsError(400, `${name} must be a number`);
      out[name] = String(Math.max(rule[0], Math.min(rule[1], n)));
    } else if (rule === 'id') {
      // A registry id (p_…) or a name typed by the owner; never a path or a query of its own.
      if (v.length > 120 || /[\u0000-\u001f]/.test(v)) throw new GraphsError(400, `${name} must be a person id or a name`);
      out[name] = v;
    } else if (rule === 'kinds') {
      const kinds = v.split(',').map((k) => k.trim()).filter(Boolean);
      const bad = kinds.find((k) => k !== 'all' && !ISSUE_KINDS.includes(k));
      if (bad) throw new GraphsError(400, `Unknown issue kind '${bad}'`, { kinds: ISSUE_KINDS });
      out[name] = kinds.join(',');
    }
  }
  if (view === 'person' && !out.id) throw new GraphsError(400, 'id is required');
  if (view === 'path' && !out.to) throw new GraphsError(400, 'to is required');
  return out;
}

export class Graphs {
  /** @param circles names for the circles (src/circle-names.js); null: the places' headings */
  /** @param file where the section's views are kept across restarts (null: memory only) */
  /** @param readOnlyCopy graph-tools serves a read-only copy (GRAPH_READ_ONLY_COPY=1): nothing is cached, no file */
  constructor ({ url, fetchImpl = globalThis.fetch, log = () => {}, now = () => Date.now(), timeoutMs = 30_000, maxEntries = 200, circles = null,
    file = null, maxStaleMs = MAX_STALE_MS, saveDelayMs = 1000, bearerFile = '', readOnlyCopy = false }) {
    this.url = String(url || '').replace(/\/+$/, '');
    // graph-tools's plain routes take the circles bearer when task profiles are on (docs/CIRCLES.md §12b): sent
    // whenever the gateway has it, so the assistant, which reaches graph-tools too, cannot use them without it
    this.bearerFile = bearerFile;
    this.circles = circles;
    this.fetch = fetchImpl;
    this.log = log;
    this.now = now;
    this.timeoutMs = timeoutMs;
    this.maxEntries = maxEntries;
    this.maxStaleMs = maxStaleMs;
    this.copy = !!readOnlyCopy;
    this.file = this.copy ? null : file;
    this.saveDelayMs = saveDelayMs;
    this.cache = new Map();   // key → { at, body, view, q, pass }
    this.pending = new Map(); // key → Promise<entry>
    this.saveTimer = null;
    this.generation = 0;
    this.pass = null;         // the copy pass the cached answers were built after (null: none named yet)
    this.restore();
    // A file from before (the main instance's, or one written before this mode) may hold sealed text.
    if (this.copy && file) this.removeFile(file);
  }

  /** Deletes the cache file and any half-written one beside it. */
  removeFile (file) {
    try {
      const dir = path.dirname(file);
      const base = path.basename(file);
      fs.rmSync(file, { force: true });
      for (const f of fs.readdirSync(dir)) if (f.startsWith(`${base}.`) && f.endsWith('.tmp')) fs.rmSync(path.join(dir, f), { force: true });
    } catch (e) {
      if (e.code !== 'ENOENT') this.log(`graphs: cache file: ${e.message}`);
    }
  }

  /**
   * graph-tools' read-only copy is not ready (a pass has not deleted his sealed items from it yet): every cached view
   * is dropped, in memory and in the file, nothing is built again, and loads on their way are not stored. Returns the
   * 503 for the app.
   */
  notReady (view, why) {
    this.log(`graphs: ${view}: the copy is not ready (${why}); every cached view dropped`);
    this.cache.clear();
    this.generation += 1;
    this.pending.clear();
    this.pass = null;
    clearTimeout(this.saveTimer);
    this.saveTimer = null;
    if (this.file) this.removeFile(this.file);
    return new GraphsError(503, NOT_READY, { not_ready: 'copy' });
  }

  /** An answer from another pass than the cached ones: those are dropped, and loads on their way are not stored. */
  newPass (pass) {
    this.log(`graphs: copy pass ${pass}; the answers of other passes dropped`);
    this.pass = pass;
    for (const [key, e] of this.cache) if (e.pass !== pass) this.cache.delete(key);
    this.generation += 1;
    this.pending.clear();
    this.saveSoon();
  }
  /** The circles bearer, when the gateway has one (SUSLIK_CIRCLES_BEARER_FILE). */
  auth () {
    if (!this.bearerFile) return {};
    try {
      const t = fs.readFileSync(this.bearerFile, 'utf8').trim();
      return t ? { authorization: `Bearer ${t}` } : {};
    } catch {
      return {};
    }
  }


  get enabled () { return !!this.url; }

  /**
   * Drop every cached view: the people registry changed under them (a fix in the apps), so the next request never
   * gets the old answer. The views that were cached are built again at once, one after another.
   */
  forget () {
    const was = [...this.cache.entries()];
    this.cache.clear();
    // A load already on its way may carry the old answer: it is not cached, and the next request starts its own.
    this.generation += 1;
    this.pending.clear();
    this.saveSoon();
    const generation = this.generation;
    (async () => {
      for (const [key, e] of was) {
        if (this.generation !== generation) return; // the copy is not ready, or a new pass came: nothing rebuilt
        if (!isKept(e.view) || this.cache.has(key)) continue;
        await this.load(e.view, e.q, key).catch((err) => this.log(`graphs: rebuild ${e.view}: ${err.message}`));
      }
    })();
  }

  /** The kept views from the cache file (a missing or broken file is an empty cache). */
  restore () {
    if (!this.file) return;
    let kept;
    try {
      kept = JSON.parse(fs.readFileSync(this.file, 'utf8'));
    } catch (e) {
      if (e.code !== 'ENOENT') this.log(`graphs: cache file: ${e.message}`);
      return;
    }
    for (const [key, e] of Object.entries(kept?.entries || {})) {
      if (e && isKept(e.view) && Number.isFinite(e.at) && e.body && typeof e.body === 'object') this.cache.set(key, e);
    }
  }

  /** Writes the kept views a moment after a change (one write for a burst of loads). */
  saveSoon () {
    if (!this.file || this.saveTimer) return;
    this.saveTimer = setTimeout(() => {
      this.saveTimer = null;
      this.save();
    }, this.saveDelayMs);
    this.saveTimer.unref?.();
  }

  save () {
    if (!this.file) return;
    const entries = {};
    for (const [key, e] of this.cache) if (isKept(e.view)) entries[key] = e;
    try {
      fs.mkdirSync(path.dirname(this.file), { recursive: true });
      const tmp = `${this.file}.${process.pid}.tmp`;
      fs.writeFileSync(tmp, JSON.stringify({ version: 1, entries }), { mode: 0o600 });
      fs.renameSync(tmp, this.file);
    } catch (e) {
      this.log(`graphs: cache file: ${e.message}`);
    }
  }

  /** A view's JSON with `cachedAt` (ISO) and `stale` (served while a fresh copy is fetched). */
  async get (view, query = {}) {
    if (!this.enabled) throw new GraphsError(501, 'Graphs are not set up on this server');
    const q = cleanQuery(view, query);
    const key = `${view}?${new URLSearchParams(Object.entries(q).sort()).toString()}`;
    const ttl = VIEWS[view].ttlMs;
    const hit = this.cache.get(key);
    const age = hit ? this.now() - hit.at : Infinity;
    if (hit && age < ttl) return this.dress(view, hit, false);
    if (hit && age < this.maxStaleMs) {
      this.load(view, q, key).catch((e) => this.log(`graphs: refresh ${view}: ${e.message}`));
      return this.dress(view, hit, true);
    }
    const fresh = await this.load(view, q, key);
    return this.dress(view, fresh, this.now() - fresh.at >= ttl);
  }

  /**
   * A view's cached answer at any age, never waiting on the graph: null when there is none yet. An answer past its
   * lifetime starts a refresh in the background (the next peek has it). For views served without decoration.
   * Always null on the read-only copy, which caches nothing (the caller asks with get).
   */
  peek (view, query = {}) {
    if (!this.enabled || this.copy) return null;
    const q = cleanQuery(view, query);
    const key = `${view}?${new URLSearchParams(Object.entries(q).sort()).toString()}`;
    const hit = this.cache.get(key);
    const stale = !hit || this.now() - hit.at >= VIEWS[view].ttlMs;
    if (stale) this.load(view, q, key).catch((e) => this.log(`graphs: refresh ${view}: ${e.message}`));
    return hit ? { ...hit.body, cachedAt: new Date(hit.at).toISOString(), stale } : null;
  }

  /** The cached answer as served: circles get their names at every request (his renames show at once). */
  async dress (view, entry, stale) {
    let body = entry.body;
    if (view === 'network' && this.circles) {
      try {
        body = await this.circles.decorate(body);
      } catch (e) {
        this.log(`graphs: circle names: ${e.message}`);
      }
    }
    return { ...body, cachedAt: new Date(entry.at).toISOString(), stale };
  }

  /** One upstream call per key at a time; only 200 answers are cached, and none on the read-only copy. */
  load (view, q, key) {
    if (this.pending.has(key)) return this.pending.get(key);
    const generation = this.generation;
    const p = this.fetchView(view, q).then((body) => {
      const pass = passOf(body);
      // the copy's every answer names its pass: one that does not may predate the deletion of his sealed items
      if (this.copy && !pass) throw this.notReady(view, 'an answer without copyPass');
      // graph-tools serves its last answer at once while it builds a fresh one (`builtAt`): the answer is as old as
      // that build, so it is shown as stale and asked for again, never passed off as new.
      const built = Date.parse(body?.builtAt);
      const entry = { at: Number.isFinite(built) ? Math.min(this.now(), built) : this.now(), body, view, q, pass };
      if (generation !== this.generation) {
        // asked before a fix, a refusal or a new pass: never cached. One built after a pass known to be over (or
        // before a refusal) is not shown either; otherwise it answers its own request only.
        if (pass && pass !== this.pass) throw new GraphsError(503, NOT_READY, { not_ready: 'copy' });
        return entry;
      }
      if (pass && pass !== this.pass) this.newPass(pass);
      if (this.copy) return entry; // the copy keeps no answer between requests
      this.cache.delete(key);
      this.cache.set(key, entry);
      while (this.cache.size > this.maxEntries) this.cache.delete(this.cache.keys().next().value);
      if (isKept(view)) this.saveSoon();
      return entry;
    }).finally(() => { if (this.pending.get(key) === p) this.pending.delete(key); });
    this.pending.set(key, p);
    return p;
  }

  /**
   * The owner's fix of one fact from the review of dates: `date` ({date: YYYY-MM-DD}), `remove` or `fine`, sent to
   * graph-tools; every cached view is dropped after (its count and list changed).
   */
  async factAction (uuid, action, body = {}) {
    if (!this.enabled) throw new GraphsError(501, 'Graphs are not set up on this server');
    if (!FACT_ID.test(String(uuid || ''))) throw new GraphsError(400, 'Not a fact id');
    if (!FACT_ACTIONS.includes(action)) throw new GraphsError(400, `Unknown action '${action}'`, { actions: FACT_ACTIONS });
    const out = {};
    if (action === 'date') {
      const d = body?.date;
      if (typeof d !== 'string' || !/^\d{4}-\d{2}-\d{2}$/.test(d)) throw new GraphsError(400, 'date must be YYYY-MM-DD');
      out.date = d;
    }
    let r;
    try {
      r = await this.fetch(`${this.url}/graphs/facts/${encodeURIComponent(uuid)}/${action}`, {
        method: 'POST', headers: { 'content-type': 'application/json', ...this.auth() }, body: JSON.stringify(out),
        signal: AbortSignal.timeout(this.timeoutMs),
      });
    } catch (e) {
      this.log(`graphs: fact ${action}: ${e.name === 'TimeoutError' ? 'timed out' : e.message}`);
      throw new GraphsError(503, 'Memory is not reachable right now. Try again in a minute.');
    }
    const res = await r.json().catch(() => null);
    this.log(`graphs: fact ${action} ${r.status}`);
    if (r.ok && res && typeof res === 'object') {
      this.forget();
      return res;
    }
    if (r.status >= 400 && r.status < 500 && res?.error) {
      const { error, ...extra } = res;
      throw new GraphsError(r.status, String(error), extra);
    }
    if (res?.error) this.log(`graphs: fact ${action}: ${String(res.error).slice(0, 300)}`);
    throw new GraphsError(502, 'Memory could not make the change right now. Try again in a minute.');
  }

  /**
   * graph-tools' ask evidence pack (the same read-only search the bot's ask tool runs: passages from his records,
   * people, meetings, graph facts; no model, nothing written) for the live call assistant (src/live-memory.js).
   * Not cached here: the caller caches per call. Resolves with the pack's text.
   */
  async ask (question, terms = [], { timeoutMs = 15_000 } = {}) {
    if (!this.enabled) throw new GraphsError(501, 'Graphs are not set up on this server');
    const qs = new URLSearchParams({ q: String(question || '').slice(0, 1000) });
    for (const t of (terms || []).slice(0, 8)) if (typeof t === 'string' && t.trim()) qs.append('term', t.trim().slice(0, 80));
    const t0 = this.now();
    let r;
    try {
      r = await this.fetch(`${this.url}/memory/ask?${qs}`, { headers: this.auth(), signal: AbortSignal.timeout(timeoutMs) });
    } catch (e) {
      this.log(`graphs: memory ask: ${e.name === 'TimeoutError' ? 'timed out' : e.message}`);
      throw new GraphsError(503, 'Memory is not reachable right now.');
    }
    const body = await r.json().catch(() => null);
    this.log(`graphs: memory ask ${r.status} ms=${this.now() - t0}`);
    if (!r.ok || typeof body?.text !== 'string') throw new GraphsError(r.ok ? 502 : r.status, `memory ask failed (${r.status})`);
    return body.text;
  }

  async fetchView (view, q) {
    const qs = new URLSearchParams(q).toString();
    const t0 = this.now();
    let r;
    try {
      r = await this.fetch(`${this.url}/graphs/${view}${qs ? `?${qs}` : ''}`, { headers: this.auth(), signal: AbortSignal.timeout(this.timeoutMs) });
    } catch (e) {
      this.log(`graphs: ${view}: ${e.name === 'TimeoutError' ? 'timed out' : e.message}`);
      throw new GraphsError(503, 'Memory is not reachable right now. Try again in a minute.');
    }
    const body = await r.json().catch(() => null);
    this.log(`graphs: ${view} ${r.status} ms=${this.now() - t0}`);
    if (body?.not_ready === 'copy') throw this.notReady(view, `${r.status}: ${String(body.error || '').slice(0, 300)}`);
    if (r.ok && body && typeof body === 'object') return body;
    if (r.status >= 400 && r.status < 500 && body?.error) {
      const { error, ...extra } = body;
      throw new GraphsError(r.status, String(error), extra);
    }
    // its own words and code stay in the log (above); the app gets a plain reason
    if (body?.error) this.log(`graphs: ${view}: ${String(body.error).slice(0, 300)}`);
    throw new GraphsError(502, 'Memory could not answer right now. Try again in a minute.');
  }
}

/** GET /api/v1/graphs[/<view>] for the owner's devices (inside the signed-in scope). */
export function registerGraphs (api, graphs, { graphState = 'on' } = {}) {
  const run = (view, pick) => async (req, reply) => {
    try {
      if (!graphs?.enabled) throw new GraphsError(501, 'Graphs are not set up on this server');
      if (req.device.user_id !== 1) throw new GraphsError(403, 'Graphs are only available to the owner');
      return await graphs.get(view, pick(req));
    } catch (e) {
      if (!(e instanceof GraphsError)) throw e;
      return reply.code(e.status).header('cache-control', 'no-store').send({ error: e.message, ...e.extra });
    }
  };
  const q = (req) => req.query || {};
  api.get('/api/v1/graphs', async (req, reply) => {
    if (req.device.user_id !== 1) return reply.code(403).send({ error: 'Graphs are only available to the owner' });
    return { enabled: !!graphs?.enabled && graphState === 'on', maxNodes: MAX_NODES, maxNetworkNodes: MAX_NETWORK_NODES, circleRename: !!graphs?.circles,
      views: Object.keys(VIEWS), issueKinds: ISSUE_KINDS };
  });
  // His own name for a circle (body { name }; null or '' gives the circle back its generated name).
  api.put('/api/v1/graphs/circles/:key/name', async (req, reply) => {
    const fail = (status, error) => reply.code(status).header('cache-control', 'no-store').send({ error });
    if (!graphs?.enabled || !graphs.circles) return fail(501, 'Circle names are not set up on this server');
    if (req.device.user_id !== 1) return fail(403, 'Graphs are only available to the owner');
    const key = String(req.params.key || '');
    if (!/^[\w:.@-]{1,160}$/.test(key)) return fail(400, 'Not a circle key');
    const raw = req.body?.name;
    if (raw != null && typeof raw !== 'string') return fail(400, 'name must be a string or null');
    const name = raw == null ? null : raw.replace(/\s+/g, ' ').trim();
    if (name && (name.length > CIRCLE_NAME_MAX || /[\u0000-\u001f\u007f]/.test(name))) return fail(400, `name must be at most ${CIRCLE_NAME_MAX} characters`);
    const out = graphs.circles.rename(key, name || null);
    if (!out) return fail(404, 'No such circle');
    return out;
  });
  // The owner's fix of one fact from the apps' review of dates: { date } for `date`, nothing for `remove` and `fine`.
  api.post('/api/v1/graphs/facts/:uuid/:action', { bodyLimit: 1024 }, async (req, reply) => {
    try {
      if (!graphs?.enabled) throw new GraphsError(501, 'Graphs are not set up on this server');
      if (req.device.user_id !== 1) throw new GraphsError(403, 'Graphs are only available to the owner');
      return await graphs.factAction(req.params.uuid, req.params.action, req.body || {});
    } catch (e) {
      if (!(e instanceof GraphsError)) throw e;
      return reply.code(e.status).header('cache-control', 'no-store').send({ error: e.message, ...e.extra });
    }
  });
  api.get('/api/v1/graphs/network', run('network', q));
  api.get('/api/v1/graphs/person/:id', run('person', (req) => ({ ...q(req), id: req.params.id })));
  api.get('/api/v1/graphs/path', run('path', q));
  api.get('/api/v1/graphs/meetings', run('meetings', q));
  api.get('/api/v1/graphs/pulse', run('pulse', q));
  api.get('/api/v1/graphs/health', run('health', q));
  api.get('/api/v1/graphs/issues', run('issues', q));
}
