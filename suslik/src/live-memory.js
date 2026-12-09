// SPDX-License-Identifier: AGPL-3.0-only

// What the owner's memory holds for a live call (owner: "the live assistant must support me with knowledge about me,
// not just replies"). Before every question and quick action the gateway itself looks his records up and puts what it
// found into the bot's turn, so an answer can bring in the relationship, the history, the numbers and the promises
// made before, with their sources.
//
// Read-only and model-free: search and lookup only (graph-tools' ask evidence pack, the notes index, the meetings
// service's people and recordings, and person dossiers already written). Nothing here asks a model or writes to
// memory. Every lookup is time-boxed and runs in parallel; answers are cached per call, and one that comes back after
// its box is kept for the next question instead of being thrown away.
import { catchUpWindow } from './live.js';

/** How long a question waits for its retrieval (all sources in parallel), in ms. */
export const RETRIEVE_MS = 2800;
/** How long the start of a call waits for the people's briefs, in ms (they go into the warm-up, not a question). */
export const BRIEF_MS = 4000;
/** How long a retrieval for the same question and terms is reused, in ms. */
export const CACHE_MS = 2 * 60_000;
/** Characters of the records block in one bot turn (passages, notes and briefs together). */
export const MAX_CONTEXT = 6000;
/** Characters of graph-tools' evidence pack kept (its passages come first). */
const MAX_PACK = 3600;
/** Characters of one person's brief. */
const MAX_BRIEF = 1100;
/** Names looked up per question as newly mentioned in the conversation. */
const NEW_NAMES_PER_ASK = 3;
/** A word in more than this share of his notes is filler, in any language (docs/NO_VOCABULARIES.md): not searched. */
export const COMMON_SHARE = 0.05;

const fold = (s) => String(s || '').toLowerCase().normalize('NFKC');
const clip = (s, n) => { const t = String(s ?? '').replace(/\s+/g, ' ').trim(); return t.length > n ? `${t.slice(0, n - 1)}…` : t; };

/** Resolves in `ms` with { ok: false, timeout: true } unless the promise settles first ({ ok, value | error }). */
export function within (promise, ms) {
  let timer;
  const box = new Promise((resolve) => { timer = setTimeout(() => resolve({ ok: false, timeout: true }), ms); timer.unref?.(); });
  const run = Promise.resolve(promise).then((value) => ({ ok: true, value }), (error) => ({ ok: false, error }));
  return Promise.race([run, box]).finally(() => clearTimeout(timer));
}

/**
 * The words worth searching for in a text: letters or digits, most frequent first, without the ones `isCommon` says
 * are filler (LiveMemory asks his notes: a word in a large share of them).
 */
export function keywords (text, limit = 6, isCommon = () => false) {
  const count = new Map();
  for (const m of String(text || '').matchAll(/[\p{L}\p{N}][\p{L}\p{N}'’.-]*[\p{L}\p{N}]|\p{N}/gu)) {
    const w = m[0];
    const k = fold(w);
    if (!/\p{N}/u.test(w) && [...w].length < 4) continue;   // short words only when they are numbers ("40", "Q3")
    if (!count.has(k) && isCommon(w)) continue;
    const e = count.get(k) || { w, n: 0, first: count.size };
    e.n += 1;
    count.set(k, e);
  }
  return [...count.values()].sort((a, b) => b.n - a.n || a.first - b.first).slice(0, limit).map((e) => e.w);
}

/**
 * What a question searches for: the question itself (a quick action: the call's title),
 * then search terms from the names of the people on the call and in the conversation, and the words of the question
 * and of the last minute of the transcript. `key` is what the cache knows it by.
 */
export function retrievalQuery ({ question = '', action = null, title = '', segments = [], names = [], isCommon = () => false }) {
  const recent = catchUpWindow(segments).segments.map((s) => s.text).join(' ');
  const q = clip(action ? title : question, 500);   // a button's label is no search: the call's title is
  const people = [...new Set(names.map((n) => clip(n, 80)).filter(Boolean))].slice(0, 4);
  const words = keywords(`${action ? '' : question} ${recent}`, 8, isCommon)
    .filter((w) => !people.some((p) => fold(p).split(/\s+/).includes(fold(w))));
  const terms = [...new Set([...people, ...words])].slice(0, 8);
  return { question: q || people.join(', ') || title, terms, names: people, key: `${fold(q)}|${terms.map(fold).join('|')}` };
}

/** graph-tools' evidence pack, kept to its findings (the instructions to the bot and the language notes dropped). */
export function trimPack (text, max = MAX_PACK) {
  const lines = String(text || '').split('\n');
  const out = [];
  let skipping = true;   // the title, the note on how to read the pack and the language lines come before the first section
  for (const ln of lines) {
    if (/^_\(ask: [\d.]+s\)_$/.test(ln.trim())) continue;
    if (/^(## |▸ \[)/.test(ln)) skipping = false;
    if (skipping) continue;
    if (/^Nothing found in any store/.test(ln)) continue;
    out.push(ln);
  }
  const t = out.join('\n').trim();
  return t.length > max ? `${t.slice(0, max - 15).replace(/\n[^\n]*$/, '')}\n… (more cut)` : t;
}

/** How many passages from his records the pack carries ("▸ [path] date" lines). */
export const passageCount = (pack) => (String(pack || '').match(/^▸ \[/gm) || []).length;

/** "12 Nov 2026" from an ISO date or time ('' when there is none). */
export function day (iso) {
  const m = /^(\d{4})-(\d{2})-(\d{2})/.exec(String(iso || ''));
  if (!m) return '';
  const d = new Date(Date.UTC(Number(m[1]), Number(m[2]) - 1, Number(m[3])));
  // CLDR's day, short month and year through Intl
  return Number.isNaN(d.getTime()) ? '' : `${new Intl.DateTimeFormat('en-GB', { day: 'numeric', month: 'short', timeZone: 'UTC' }).format(d)} ${d.getUTCFullYear()}`;
}

const json = (v) => { if (typeof v !== 'string') return v; try { return JSON.parse(v); } catch { return v; } };

/**
 * One person's brief as the bot reads it: who they are to him (the dossier's summary), the graph's tie, past
 * meetings, open items from the last meetings and the dossier's open threads, and facts, each with its source.
 */
export function briefText (p) {
  const out = [`- ${p.name}${p.email ? ` <${p.email}>` : ''}${p.personId ? ` (${p.personId})` : ''}${p.brief ? `: ${p.brief}` : ''}`];
  if (p.who) out.push(`  who they are to him: ${clip(p.who, 360)}`);
  if (p.lastContact) out.push(`  last contact: ${p.lastContact}`);
  if (p.meetings?.length) out.push(`  past meetings (${p.meetingCount || p.meetings.length} recorded): ${p.meetings.map((m) => `"${clip(m.title || 'Recording', 60)}" ${day(m.date)}`).join('; ')}`);
  if (p.calendar?.length) out.push(`  calendar: ${p.calendar.map((e) => `"${clip(e.title, 60)}" ${day(e.date)}`).join('; ')}`);
  if (p.open?.length) out.push(`  open items: ${p.open.map((o) => `${clip(o.text, 120)} [${o.source}]`).join('; ')}`);
  if (p.facts?.length) out.push(`  facts: ${p.facts.map((f) => `${clip(f.text, 100)} [${f.source}]`).join('; ')}`);
  const t = out.join('\n');
  return t.length > MAX_BRIEF ? `${t.slice(0, MAX_BRIEF - 1)}…` : t;
}

/**
 * A dossier source ({kind, title, date}) as the bot reads it: its kind as the dossier names it, its title and date
 * ('email "NDA" 3 Dec 2026'); the bot says it in plain words ("Gmail 3 Dec").
 */
export function sourceLabel (s) {
  if (!s) return 'his records';
  return [s.kind, s.title ? `"${clip(s.title, 50)}"` : '', day(s.date)].filter(Boolean).join(' ');
}

/** The records block of one bot turn: what memory found, or a plain line saying it found nothing. */
export function contextText ({ pack = '', notes = [], people = [], late = [] }, max = MAX_CONTEXT) {
  const parts = [];
  if (people.length) parts.push(`People in this conversation:\n${people.map(briefText).join('\n')}`);
  if (pack) parts.push(`Passages and records:\n${pack}`);
  if (notes.length) parts.push(`His notes:\n${notes.map((n) => `- "${clip(n.title, 80)}" (${[n.dir, day(n.date)].filter(Boolean).join(', ')}): ${clip(n.snippet, 240)}`).join('\n')}`);
  const head = '[From his records: looked up just now for this question; read-only, may be incomplete]';
  if (!parts.length) {
    return `${head}\nMemory found nothing for this question${late.length ? ` (${late.join(', ')} did not answer in time)` : ''}. If it needs his records, say plainly that his memory has nothing on it.`;
  }
  let t = `${head}\n${parts.join('\n\n')}`;
  if (t.length > max) t = `${t.slice(0, max - 15)}\n… (more cut)`;
  return t;
}

/** Names of known people said in a text: whole names, or a first name only one known person has. */
export function mentionedNames (text, known) {
  const t = ` ${fold(text).replace(/[^\p{L}\p{N}]+/gu, ' ')} `;
  const firsts = new Map();
  for (const n of known) {
    const f = fold(n).split(/\s+/)[0];
    if (f) firsts.set(f, firsts.has(f) ? null : n);
  }
  const out = [];
  for (const n of known) {
    const full = fold(n).replace(/[^\p{L}\p{N}]+/gu, ' ').trim();
    if (full.includes(' ') && t.includes(` ${full} `)) out.push(n);
  }
  for (const [f, n] of firsts) {
    if (n && [...f].length >= 3 && t.includes(` ${f} `) && !out.includes(n)) out.push(n);
  }
  return out;
}

/** The retrieval of one call's questions: sources, time boxes, the per-call cache and the people's briefs. */
export class LiveMemory {
  /**
   * @param graphs graph-tools (src/graphs.js): `ask(question, terms)` and the `path` view
   * @param vault the notes index (src/notes.js): `search(q)` and the People notes
   * @param meetingsApi the meetings service ((method, path) → JSON): people and recordings
   * @param dossiers person dossiers already written (src/dossier.js `cached`); never built from here
   */
  constructor ({ graphs = null, vault = null, meetingsApi = null, dossiers = null, userId = 1, log = () => {}, now = () => Date.now(),
    timeoutMs = RETRIEVE_MS, briefMs = BRIEF_MS, cacheMs = CACHE_MS } = {}) {
    Object.assign(this, { graphs, vault, meetingsApi, dossiers, userId, log, now, timeoutMs, briefMs, cacheMs });
    this.calls = new Map();   // session id → { asks: Map(key → { at, promise }), briefs: Map(name → { at, promise, value }), mentioned: [] }
    this.known = null;        // { at, names } of the People notes
    this.shares = new Map();  // folded word → share of his notes it is in (COMMON_SHARE: filler)
    this.total = null;        // { at, n } notes in the index
  }

  get enabled () { return !!(this.graphs?.enabled || this.vault || this.meetingsApi); }

  call (sid) {
    if (!this.calls.has(sid)) {
      this.calls.set(sid, { asks: new Map(), briefs: new Map(), mentioned: [], lastPack: '' });
      while (this.calls.size > 20) this.calls.delete(this.calls.keys().next().value);
    }
    return this.calls.get(sid);
  }

  /** The call ended: its cache goes. */
  forget (sid) { this.calls.delete(sid); }

  /** graph-tools' ask, once per question and terms per call for CACHE_MS (a late answer stays for the next ask). */
  pack (sid, q) {
    if (!this.graphs?.enabled || typeof this.graphs.ask !== 'function') return null;
    const c = this.call(sid);
    const hit = c.asks.get(q.key);
    if (hit && this.now() - hit.at < this.cacheMs) return hit.promise;
    const promise = Promise.resolve().then(() => this.graphs.ask(q.question, q.terms)).then((text) => {
      const pack = trimPack(text);
      if (pack) c.lastPack = pack;
      return pack;
    });
    promise.catch((e) => { this.log(`live memory: ask: ${e.message}`); if (c.asks.get(q.key)?.promise === promise) c.asks.delete(q.key); });
    c.asks.set(q.key, { at: this.now(), promise });
    while (c.asks.size > 30) c.asks.delete(c.asks.keys().next().value);
    return promise;
  }

  /** The notes index: a search per name and one for the words together; at most 5 notes, each once. */
  notes (q) {
    if (!this.vault) return [];
    const queries = [...q.names, q.terms.filter((t) => !q.names.includes(t)).slice(0, 2).join(' ')].filter(Boolean).slice(0, 4);
    const seen = new Set();
    const out = [];
    for (const query of queries) {
      let found = [];
      try { found = this.vault.search(query, { limit: 3 }).notes || []; } catch (e) { this.log(`live memory: notes: ${e.message}`); }
      for (const n of found) {
        if (seen.has(n.path) || out.length >= 5) continue;
        seen.add(n.path);
        out.push({ title: n.title, dir: n.dir, date: n.date || (n.mtime ? new Date(n.mtime * 1000).toISOString() : ''), snippet: n.snippet || '' });
      }
    }
    return out;
  }

  /**
   * Whether a word is filler by his own notes: it is in more than COMMON_SHARE of them (any language; no word list).
   * Without the notes index (or a small one) nothing is filler. Counts are kept for the process's life.
   */
  isCommon (word) {
    const db = this.vault?.db;
    if (!db) return false;
    const k = fold(word);
    if (this.shares.has(k)) return this.shares.get(k) > COMMON_SHARE;
    try {
      if (!this.total || this.now() - this.total.at > 10 * 60_000) this.total = { at: this.now(), n: db.prepare('SELECT COUNT(*) AS n FROM notes').get().n };
      if (this.total.n < 50) return false;
      const n = db.prepare('SELECT COUNT(*) AS n FROM notes_fts WHERE notes_fts MATCH ?').get(`"${k.replace(/"/g, '')}"`).n;
      if (this.shares.size > 5000) this.shares.clear();
      this.shares.set(k, n / this.total.n);
      return n / this.total.n > COMMON_SHARE;
    } catch (e) {
      this.log(`live memory: word share: ${e.message}`);
      return false;
    }
  }

  /** The names of the People notes (whole names), for spotting people said in the conversation; read every 10 min. */
  knownNames () {
    if (!this.vault?.db) return [];
    if (this.known && this.now() - this.known.at < 10 * 60_000) return this.known.names;
    let names = [];
    try {
      names = this.vault.db.prepare("SELECT DISTINCT name FROM notes WHERE dir = 'People' OR dir LIKE 'People/%'").all().map((r) => r.name).filter((n) => n && n.length <= 80);
    } catch (e) { this.log(`live memory: people names: ${e.message}`); }
    this.known = { at: this.now(), names };
    return names;
  }

  /** A person's brief, once per call (a failed one is tried again at the next question). */
  brief (sid, person) {
    const c = this.call(sid);
    const k = fold(person.name || person.email);
    const hit = c.briefs.get(k);
    if (hit) return hit.promise;
    const promise = this.buildBrief(person);
    const entry = { at: this.now(), promise, value: null };
    promise.then((v) => { entry.value = v; }, () => { if (c.briefs.get(k) === entry) c.briefs.delete(k); });
    c.briefs.set(k, entry);
    return promise;
  }

  /** The briefs built so far for a call (for the warm-up's context and for a question that cannot wait). */
  briefsDone (sid) { return [...(this.calls.get(sid)?.briefs.values() || [])].map((e) => e.value).filter(Boolean); }

  /**
   * Everything known about one person, read-only, every source in parallel: the graph's tie, the meetings service's
   * person (past recordings, calendar) and the open items of their last two recorded meetings, and their dossier.
   */
  async buildBrief ({ name, email = null }) {
    const out = { name: name || email, ...(email ? { email } : {}) };
    const ms = this.meetingsApi;
    const tie = name && this.graphs?.enabled ? this.graphs.get('path', { to: name, limit: 10 }).catch((e) => { if (e.status !== 404 && e.status !== 409) this.log(`live memory: graph tie: ${e.message}`); return null; }) : null;
    const byName = name && ms ? ms('GET', `/v1/people?q=${encodeURIComponent(name)}&limit=3`).catch(() => null) : null;
    const p = await tie;
    if (p && !p.note) {
      const to = (p.nodes || []).find((n) => n.pin && n.pin[0] > 0) || null;
      if (to?.id?.startsWith('p_')) out.personId = to.id;
      const sum = p.summary || {};
      const bits = [];
      const ev = (sum.directEvidence || []).slice(0, 4).map((e) => `${e.kind}${e.title ? ` "${e.title}"` : ''}${e.count > 1 ? ` ×${e.count}` : ''}${e.date ? ` (last ${e.date})` : ''}`);
      if (ev.length) bits.push(`knows him directly: ${ev.join('; ')}`);
      else if (sum.direct === false) bits.push('no direct tie on record');
      const places = (sum.places || []).map((x) => x.name).filter(Boolean).slice(0, 4);
      if (places.length) bits.push(`shared: ${places.join(', ')}`);
      if (sum.mutualTotal) bits.push(`${sum.mutualTotal} mutual contact${sum.mutualTotal === 1 ? '' : 's'}`);
      if (bits.length) out.brief = bits.join('; ');
    }
    if (!out.personId) {
      const found = (await byName)?.people || [];
      const exact = found.filter((r) => fold(r.name) === fold(name));
      const pick = exact.length === 1 ? exact[0] : (found.length === 1 ? found[0] : null);
      const pid = pick?.id || pick?.pid;
      if (typeof pid === 'string' && pid.startsWith('p_')) out.personId = pid;
    }
    if (!out.personId) return out;
    const pid = out.personId;
    const dossier = (() => { try { return this.dossiers?.cached(this.userId, pid) || null; } catch { return null; } })();
    if (dossier) {
      const src = new Map((dossier.sources || []).map((s) => [s.id, s]));
      const cite = (x) => (x.sources || []).map((id) => sourceLabel(src.get(id))).filter(Boolean)[0] || 'his records';
      if (dossier.summary) out.who = dossier.summary;
      out.facts = (dossier.facts || []).slice(0, 5).map((f) => ({ text: f.text, source: cite(f) }));
      out.open = (dossier.threads || []).slice(0, 4).map((t) => ({ text: `${t.who === 'them' ? 'they owe' : 'he owes'}: ${t.text}`, source: cite(t) }));
      const lc = dossier.lastContact;
      if (lc?.date) out.lastContact = `${day(lc.date)} (${lc.kind}${lc.about ? `: ${lc.about}` : ''})`;
    }
    if (ms) {
      const person = await ms('GET', `/v1/people/${encodeURIComponent(pid)}`).catch(() => null);
      const recs = (person?.recordings || []).slice().sort((a, b) => String(b.meeting_start || '').localeCompare(String(a.meeting_start || '')));
      if (recs.length) {
        out.meetingCount = recs.length;
        out.meetings = recs.slice(0, 4).map((r) => ({ title: r.title || r.event || 'Recording', date: r.meeting_start }));
      }
      const upcoming = (person?.events || []).filter((e) => e && (e.title || e.summary)).slice(0, 3);
      if (upcoming.length) out.calendar = upcoming.map((e) => ({ title: e.title || e.summary, date: e.start }));
      const details = await Promise.all(recs.slice(0, 2).map((r) => ms('GET', `/v1/recordings/${encodeURIComponent(r.id)}/detail`).then((d) => ({ r, d })).catch(() => null)));
      const items = [];
      for (const x of details.filter(Boolean)) {
        for (const a of [].concat(json(x.d?.summary?.action_items) || []).slice(0, 4)) {
          const text = typeof a === 'object' && a ? `${a.task}${a.owner ? ` (${a.owner}${a.due ? `, by ${a.due}` : ''})` : ''}` : String(a || '');
          if (text.trim()) items.push({ text, source: `call "${clip(x.r.title || 'Recording', 40)}" ${day(x.r.meeting_start)}` });
        }
      }
      out.open = [...(out.open || []), ...items].slice(0, 6);
    }
    return out;
  }

  /**
   * The start of a call: the records search for its title and people, so the first question has a pack to fall back
   * on while its own search runs (not waited for).
   */
  warm (sid, { title = '', people = [] }) {
    const q = retrievalQuery({ question: title, action: null, names: people.map((p) => p.name).filter(Boolean) });
    if (q.question) this.pack(sid, q)?.catch(() => {});
  }

  /**
   * A line of the transcript: a known person named in it gets their brief looked up now, so it is ready for the next
   * question (at most 20 people per call).
   */
  notice (sid, text) {
    const c = this.call(sid);
    if (c.briefs.size >= 20) return;
    for (const n of mentionedNames(text, this.knownNames())) {
      if (c.briefs.has(fold(n))) continue;
      if (!c.mentioned.includes(n)) c.mentioned.push(n);
      this.brief(sid, { name: n }).catch(() => {});
    }
  }

  /** The invited people's briefs for the start of a call (BRIEF_MS at most; the late ones are kept for later). */
  async startBriefs (sid, attendees) {
    const list = attendees.filter((a) => a?.name || a?.email).slice(0, 8);
    const got = await Promise.all(list.map((a) => within(this.brief(sid, { name: a.name || null, email: a.email || null }), this.briefMs)));
    return got.map((r, i) => (r.ok ? r.value : { name: list[i].name || list[i].email, ...(list[i].email ? { email: list[i].email } : {}) }));
  }

  /**
   * What memory holds for one question, all sources in parallel inside the time box. Returns the records block for
   * the bot's turn and counts for the log (never the words found): { text, counts, ms, late }.
   */
  async retrieve (sid, { question = '', action = null, title = '', segments = [], people = [] }) {
    const t0 = this.now();
    const c = this.call(sid);
    const invited = people.map((p) => p.name).filter(Boolean);
    const recentText = `${question} ${catchUpWindow(segments).segments.map((s) => s.text).join(' ')}`;
    const said = mentionedNames(recentText, [...new Set([...this.knownNames(), ...invited])]);
    const fresh = said.filter((n) => !c.briefs.has(fold(n))).slice(0, NEW_NAMES_PER_ASK);
    for (const n of said) if (!c.mentioned.includes(n)) c.mentioned.push(n);
    const q = retrievalQuery({ question, action, title, segments, names: [...said, ...invited], isCommon: (w) => this.isCommon(w) });
    const box = this.timeoutMs;
    const pack = this.pack(sid, q);
    const notes = Promise.resolve().then(() => this.notes(q));
    for (const n of fresh) this.brief(sid, { name: n });
    // The people this question is about: those said in it or in the last minute, else everyone invited.
    const about = (said.length ? said : invited).slice(0, 4);
    const briefs = about.map((n) => within(this.brief(sid, { name: n, email: people.find((p) => p.name === n)?.email || null }), box));
    const [p, nn, ...bb] = await Promise.all([pack ? within(pack, box) : { ok: true, value: '' }, within(notes, box), ...briefs]);
    const late = [];
    if (p.timeout) late.push('the records search');
    if (nn.timeout) late.push('the notes');
    if (bb.some((b) => b.timeout)) late.push('some people');
    // A search that missed its box: the call's last pack that came back (an earlier question, the start), marked so.
    const earlier = !p.ok && c.lastPack ? `(from an earlier lookup in this call; the search for this question was not back in time)\n${c.lastPack}` : '';
    const found = {
      pack: p.ok ? p.value : earlier,
      notes: nn.ok ? nn.value : [],
      people: bb.filter((b) => b.ok && b.value && (b.value.brief || b.value.who || b.value.meetings || b.value.open?.length || b.value.facts?.length)).map((b) => b.value),
      late,
    };
    const counts = { passages: passageCount(found.pack), packChars: found.pack.length, notes: found.notes.length, people: found.people.length, newNames: fresh.length, terms: q.terms.length };
    return { text: contextText(found), counts, ms: this.now() - t0, late };
  }
}
