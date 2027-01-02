// SPDX-License-Identifier: AGPL-3.0-only

// A person's dossier (the person screen's Info tab): what the owner's own records say about someone — who they are,
// sourced facts, the last contact, open threads both ways, contacts, and how much there is on them. Built by a model
// from compact excerpts of those records, every claim tied to a numbered source; cached per person with a fingerprint
// of the sources, rebuilt when the sources change or the owner asks. The owner can strike a fact ("Not right"): it is
// dropped and never stated again.
//
// Sources: the meetings service (the person, their recordings and those recordings' summaries), the vault (the person's note,
// notes linking to it, Gmail and Telegram notes under their name), and the owner's Suslik chats that mention them.

import crypto from 'node:crypto';
import fs from 'node:fs';
import { DatabaseSync } from 'node:sqlite';
import { Budget, SerialQueue, AiError } from './ai.js';
import { claudeMessages } from './claude.js';
import { parseFrontmatter } from './notes.js';
import { messageWords } from './answer-text.js';

export class DossierError extends Error {
  constructor (status, message) { super(message); this.status = status; }
}

const SCHEMA = `
CREATE TABLE IF NOT EXISTS person_dossiers (
  user_id INTEGER NOT NULL,
  pid TEXT NOT NULL,
  fingerprint TEXT NOT NULL,
  json TEXT NOT NULL,
  updated_at INTEGER NOT NULL,
  PRIMARY KEY (user_id, pid)
);
CREATE TABLE IF NOT EXISTS person_fact_rejections (
  user_id INTEGER NOT NULL,
  pid TEXT NOT NULL,
  text TEXT NOT NULL,
  created_at INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS person_fact_rejections_pid ON person_fact_rejections(user_id, pid);
CREATE TABLE IF NOT EXISTS person_identity_exclusions (
  user_id INTEGER NOT NULL,
  pid TEXT NOT NULL,
  kind TEXT NOT NULL,
  value TEXT NOT NULL,
  created_at INTEGER NOT NULL,
  PRIMARY KEY (user_id, pid, kind, value)
);
`;

const RECENT_MEETINGS = 8;
const MAX_NOTE_CHARS = 2500;
const MAX_INPUT_CHARS = 60_000;

const systemPrompt = (owner) => `You write a short dossier about one person for the owner of a personal assistant (${owner}), from his own
records only: excerpts numbered [S1], [S2], … (meeting summaries, notes, emails, Telegram, his chats).
Rules:
- State only what the excerpts support. Never guess a company, role, city or relationship that is not written there.
- Every fact, topic, thread and the last contact cites the source ids it comes from (e.g. ["S2","S5"]).
- "summary": 2–4 plain sentences: who they are to ${owner} (role, company, city if known), how they know each other,
  what matters between them now. If the records say little, say so plainly in one sentence.
- "facts": up to 8 short facts (≤ 9 words each) such as "Lives in Denver", "Introduced ${owner} to a colleague".
- "topics": up to 5 subjects they discussed recently, newest first (≤ 6 words each).
- "threads": open loops both ways — promises, asks, intros, next steps not yet done. "who" is "you" when ${owner} owes it,
  "them" when the person does. Skip what the records show as done.
- "last_contact": the most recent interaction in the excerpts: date (YYYY-MM-DD), kind (meeting|chat|email|telegram|note)
  and a ≤ 10-word "about".
- Write in English (names as written in the sources). Never repeat anything listed under "Not right".`;

const OUTPUT = {
  type: 'object',
  additionalProperties: false,
  required: ['summary', 'facts', 'topics', 'threads', 'last_contact'],
  properties: {
    summary: { type: 'string' },
    facts: { type: 'array', items: { type: 'object', additionalProperties: false, required: ['text', 'sources'], properties: { text: { type: 'string' }, sources: { type: 'array', items: { type: 'string' } } } } },
    topics: { type: 'array', items: { type: 'object', additionalProperties: false, required: ['text', 'sources'], properties: { text: { type: 'string' }, sources: { type: 'array', items: { type: 'string' } } } } },
    threads: { type: 'array', items: { type: 'object', additionalProperties: false, required: ['text', 'who', 'sources'], properties: { text: { type: 'string' }, who: { type: 'string', enum: ['you', 'them'] }, sources: { type: 'array', items: { type: 'string' } } } } },
    last_contact: { type: 'object', additionalProperties: false, required: ['date', 'kind', 'about', 'sources'], properties: { date: { type: 'string' }, kind: { type: 'string' }, about: { type: 'string' }, sources: { type: 'array', items: { type: 'string' } } } },
  },
};

const clip = (s, n) => { const t = String(s ?? '').replace(/\s+\n/g, '\n').trim(); return t.length > n ? t.slice(0, n) + '…' : t; };
const norm = (s) => String(s ?? '').toLowerCase().replace(/\s+/g, ' ').trim();
const parseJsonField = (v) => { if (typeof v !== 'string') return v; try { return JSON.parse(v); } catch { return v; } };

/**
 * Gathers everything held about a person, cheaply (no model): one identity across sources (names, phones, emails,
 * Telegram ids, WhatsApp numbers — minus what the owner excluded), the excerpts the model reads, the contacts, what
 * each source contributed, and a fingerprint of it all.
 */
export async function gatherSources ({ ownerName = 'Owner', pid, msGet, vault, store, userId, telegram = null, businessDb = null, memoryDb = null, exclusions = [] }) {
  const sources = [];
  const add = (kind, title, date, ref, text) => { const id = `S${sources.length + 1}`; sources.push({ id, kind, title, date: date || null, ref, text }); return id; };
  const excluded = new Set(exclusions.map((e) => `${e.kind}:${normId(e.kind, e.value)}`));
  const ok = (kind, value) => !excluded.has(`${kind}:${normId(kind, value)}`);

  // 1. The meetings service: the person (or a voice), their recordings, calendar events.
  let person = null;
  let voice = null;
  if (pid.startsWith('p_')) person = await msGet(`/v1/people/${encodeURIComponent(pid)}`);
  else voice = await msGet(`/v1/voices/${encodeURIComponent(pid)}`);
  if (!person && !voice) throw new DossierError(404, 'no such person');
  const name = person?.name || voice?.name || voice?.label || pid;
  const voiceIds = new Set([...(person?.voices || []).map((v) => (typeof v === 'string' ? v : v.id)), ...(voice ? [voice.id] : [])]);

  // The identity: every way this person shows up.
  const id = { names: new Set(), phones: new Set(), emails: new Set(), telegram: new Map(), whatsapp: new Set() };
  const addName = (n) => { const t = String(n ?? '').trim(); if (t.length >= 2 && ok('name', t)) id.names.add(t); };
  const addPhone = (p) => { const d = String(p ?? '').replace(/\D/g, ''); if (d.length >= 7 && ok('phone', d)) id.phones.add(d); };
  const addEmail = (e) => { const v = String(e ?? '').trim().toLowerCase(); if (/@/.test(v) && ok('email', v)) id.emails.add(v); };
  const addTelegram = (tid, label) => { const n = Number(tid); if (n > 0 && ok('telegram', n)) id.telegram.set(n, label || id.telegram.get(n) || null); };
  addName(name);
  for (const a of [...(person?.aliases || []), ...(voice?.aliases || [])]) addName(a);
  for (const i of person?.identifiers || []) {
    if (i.kind === 'phone') addPhone(i.value);
    else if (i.kind === 'email') addEmail(i.value);
    else if (i.kind === 'telegram' && /^\d+$/.test(String(i.value))) addTelegram(i.value);
  }
  const counts = { meetings: 0, transcriptLines: 0, calendar: 0, notes: 0, emails: 0, telegram: 0, whatsapp: 0, memory: 0, chats: 0,
    googleContacts: (person?.identifiers || []).filter((i) => i.kind === 'gcontact').length };

  // 2. The vault: the person's own note first (its frontmatter extends the identity).
  const readNote = (p) => { try { return vault.note(p); } catch { return null; } };
  const seenNotes = new Set();
  if (vault) {
    const own = vault.person(pid, name);
    if (own.note) {
      const n = readNote(own.note.path);
      if (n) {
        seenNotes.add(n.path);
        counts.notes++;
        const fm = noteFrontmatter(vault, n.path);
        for (const a of [].concat(fm.aliases || [])) addName(a);
        for (const e of [].concat(fm.emails || [])) addEmail(e);
        for (const p of [].concat(fm.phones || [])) addPhone(p);
        for (const t of [].concat(fm.telegram || [])) if (/^\d+$/.test(String(t))) addTelegram(t);
        add('note', n.title, own.note.date, { note: n.path }, clip(n.markdown.replace(/<!-- people:start -->[\s\S]*?<!-- people:end -->/g, ''), MAX_NOTE_CHARS));
      }
    }
  }
  if (telegram) {
    await telegram.ready();
    for (const tid of telegram.idsForNames([...id.names])) addTelegram(tid, telegram.users.get(tid));
  }
  const names = [...id.names];

  // Meetings service recordings: summaries, and the person's own words where they spoke.
  const recordings = (person?.recordings || []).slice().sort((a, b) => String(b.meeting_start || '').localeCompare(String(a.meeting_start || '')));
  counts.meetings = person ? recordings.length : (voice?.meetings || 0);
  for (const [i, r] of recordings.slice(0, RECENT_MEETINGS).entries()) {
    let d = null;
    try { d = await msGet(`/v1/recordings/${encodeURIComponent(r.id)}/detail`); } catch { d = null; }
    const s = d?.summary || {};
    const parts = [s.description, ...[].concat(parseJsonField(s.key_points) || []).slice(0, 5).map((x) => `- ${typeof x === 'string' ? x : JSON.stringify(x)}`)];
    const decisions = [].concat(parseJsonField(s.decisions) || []).slice(0, 4);
    if (decisions.length) parts.push('Decisions: ' + decisions.map((x) => (typeof x === 'string' ? x : JSON.stringify(x))).join(' | '));
    const actions = [].concat(parseJsonField(s.action_items) || []).slice(0, 6);
    if (actions.length) parts.push('Action items: ' + actions.map((a) => (typeof a === 'object' && a ? `${a.task} (${a.owner || '?'}${a.due ? ', ' + a.due : ''})` : String(a))).join(' | '));
    // Their own words (the speakers recognised as them), in the newest few recordings.
    const mine = new Set((d?.speakers || []).filter((sp) => voiceIds.has(sp.person)).map((sp) => sp.speaker));
    const said = (d?.turns || []).filter((t) => mine.has(t.speaker) && String(t.text || '').split(/\s+/).length >= 8);
    counts.transcriptLines += said.length;
    if (i < 3 && said.length) parts.push('They said: ' + said.slice(0, 8).map((t) => `«${clip(t.text, 160)}»`).join(' '));
    add('meeting', r.title || s.title || 'Recording', String(r.meeting_start || '').slice(0, 10), { meeting: r.id }, clip(parts.filter(Boolean).join('\n'), 2600));
  }
  for (const e of (person?.events || []).slice(0, 6)) {
    counts.calendar++;
    add('calendar', e.title || e.summary || 'Event', String(e.start || '').slice(0, 10), null, clip(`${e.title || ''} ${e.location ? '· ' + e.location : ''} ${e.description || ''}`, 400));
  }

  // The rest of the vault: notes linking to them and every note naming them (meetings, days, calendar, travel…),
  // Gmail and WhatsApp/Telegram notes by name, phone or address.
  if (vault) {
    const own = vault.person(pid, name);
    const linked = own.mentions.map((m) => m.path);
    const named = names.length ? ftsPaths(vault, names, 40) : [];
    for (const p of [...new Set([...linked, ...named])]) {
      if (seenNotes.has(p)) continue;
      seenNotes.add(p);
      const dir = p.split('/')[0];
      if (dir === 'Gmail' || dir === 'Telegram' || dir === 'WhatsApp') continue; // counted below by their own rules
      if (dir === 'Calendar') counts.calendar++; else counts.notes++;
      if (sources.filter((s) => s.kind === 'note' || s.kind === 'calendar').length >= 8) continue;
      const n = readNote(p);
      if (n) add(dir === 'Calendar' ? 'calendar' : 'note', n.title, null, { note: n.path }, clip(around(n.markdown, names, 1600), 1600));
    }
    const gmail = new Set();
    for (const nm of names) for (const r of vault.db.prepare("SELECT path FROM notes WHERE dir LIKE 'Gmail/%' AND dir LIKE ? ESCAPE '\\' ORDER BY mtime DESC LIMIT 8").all(`%/${likeEsc(nm)}`)) gmail.add(r.path);
    for (const e of id.emails) for (const r of vault.db.prepare("SELECT path FROM notes WHERE dir LIKE 'Gmail/%' AND path IN (SELECT path FROM notes_fts WHERE notes_fts MATCH ?) LIMIT 8").all(ftsPhrase(e))) gmail.add(r.path);
    let shown = 0;
    for (const p of gmail) {
      const n = readNote(p);
      if (!n) continue;
      const fm = noteFrontmatter(vault, p);
      if (fm.email) addEmail(fm.email);
      counts.emails += Math.max(1, (n.markdown.match(/^\*\*\d{4}-\d{2}-\d{2} /gm) || []).length);
      if (shown++ < 3) add('email', n.title, null, { note: p }, clip(tail(n.markdown, 1800), 1800));
    }
    // WhatsApp: chats are kept under the contact's number.
    for (const ph of id.phones) {
      for (const r of vault.db.prepare("SELECT path FROM notes WHERE dir LIKE 'WhatsApp/%' AND (dir = 'WhatsApp/' || ? OR dir LIKE 'WhatsApp/%' || ?) LIMIT 3").all(ph, ph.slice(-9))) {
        const n = readNote(r.path);
        if (!n) continue;
        id.whatsapp.add(ph);
        counts.whatsapp += (n.markdown.match(/^\*\*\d{4}-\d{2}-\d{2} /gm) || []).length;
        add('whatsapp', n.title, null, { note: r.path }, clip(tail(n.markdown, 1800), 1800));
      }
    }
    // Telegram notes from the older export, by name.
    for (const nm of names) {
      for (const r of vault.db.prepare("SELECT path FROM notes WHERE dir = 'Telegram/' || ? LIMIT 2").all(nm)) {
        const fm = noteFrontmatter(vault, r.path);
        if (fm.chat_id) addTelegram(fm.chat_id, nm);
      }
    }
  }

  // 3. The Telegram backup: their private chat with the owner and what they wrote in groups.
  if (telegram && id.telegram.size) {
    for (const [tid] of id.telegram) {
      const u = telegram.byUser.get(tid);
      const dm = telegram.dms.get(tid);
      if (u) counts.telegram += u.count;
      if (dm?.length) {
        add('telegram', `Telegram: ${telegram.users.get(tid) || tid}`, isoDay(dm[0].date), { telegramChatId: tid },
          clip(dm.slice(0, 30).reverse().map((m) => `${isoDay(m.date)} ${m.from === tid ? 'them' : ownerName}: ${m.text}`).join('\n'), 2200));
      }
      const groups = (u?.recent || []).filter((m) => m.chatId !== tid);
      if (groups.length) {
        add('telegram', `Telegram groups: ${[...new Set(groups.map((m) => m.chat))].slice(0, 4).join(', ')}`, isoDay(groups[0].date), null,
          clip(groups.slice(0, 20).map((m) => `${isoDay(m.date)} [${m.chat}] ${m.text}`).join('\n'), 2200));
      }
    }
  }
  // The Telegram Business store (the owner's private chats the bot reads).
  if (businessDb && (id.telegram.size || names.length)) {
    const rows = queryRo(businessDb, `SELECT chat_id, chat_name, sender_id, sender_name, date, text FROM messages
      WHERE chat_id IN (${[...id.telegram.keys()].map(() => '?').join(',') || 'NULL'}) ORDER BY date DESC LIMIT 40`, [...id.telegram.keys()]);
    if (rows.length) {
      counts.telegram += rows.length;
      add('telegram', `Telegram (recent): ${rows[0].chat_name || rows[0].chat_id}`, isoDay(rows[0].date), { telegramChatId: rows[0].chat_id },
        clip(rows.slice(0, 25).reverse().map((m) => `${isoDay(m.date)} ${id.telegram.has(Number(m.sender_id)) ? 'them' : ownerName}: ${m.text || ''}`).join('\n'), 2000));
    }
  }
  // The assistant's own memory (what it noted about them in other conversations).
  if (memoryDb && names.length) {
    const rows = queryRo(memoryDb, `SELECT text FROM memory_index_chunks WHERE rowid IN (SELECT rowid FROM memory_index_chunks_fts WHERE memory_index_chunks_fts MATCH ?) LIMIT 6`, [names.map(ftsPhrase).join(' OR ')]);
    counts.memory = rows.length;
    if (rows.length) add('memory', 'Assistant memory', null, null, clip(rows.map((r) => around(r.text, names, 600)).join('\n---\n'), 2000));
  }

  // 4. The owner's Suslik chats mentioning them (newest first).
  if (store && names.length) {
    const like = names.map(() => 'm.text LIKE ? ESCAPE \'\\\'').join(' OR ');
    const rows = store.db.prepare(`SELECT m.chat_id, m.id, m.role, m.date, m.text, c.title FROM messages m JOIN chats c ON c.id = m.chat_id
      WHERE c.user_id = ? AND c.deleted = 0 AND m.hidden = 0 AND (${like}) ORDER BY m.date DESC LIMIT 60`)
      .all(userId, ...names.map((n) => `%${likeEsc(n)}%`));
    const chats = new Map();
    for (const r of rows) if (!chats.has(r.chat_id)) chats.set(r.chat_id, r);
    counts.chats = chats.size;
    for (const r of [...chats.values()].slice(0, 5)) {
      add('chat', r.title || 'Chat', new Date(r.date * 1000).toISOString().slice(0, 10), { chat: r.chat_id, message: r.id },
        `${r.role === 'user' ? ownerName : 'Assistant'}: ${clip(around(messageWords(r), names, 700), 700)}`);
    }
  }

  const contacts = [
    ...[...id.phones].map((p) => ({ kind: 'phone', value: `+${p}`, label: id.whatsapp.has(p) ? 'WhatsApp' : null, ref: null })),
    ...[...id.emails].map((e) => ({ kind: 'email', value: e, label: null, ref: null })),
    ...[...id.telegram].map(([t, label]) => ({ kind: 'telegram', value: label || String(t), label: 'Telegram', ref: { telegramChatId: t } })),
  ];
  const identity = { names, phones: [...id.phones], emails: [...id.emails], telegram: [...id.telegram].map(([t, n]) => ({ id: t, name: n })), whatsapp: [...id.whatsapp] };
  const fingerprint = crypto.createHash('sha256').update(JSON.stringify({ identity, r: recordings.map((r) => r.id), s: sources.map((s) => [s.kind, s.ref, s.text.length]), counts }))
    .digest('hex').slice(0, 24);
  return { pid, name, aliases: names.filter((n) => n !== name), sources, contacts, identity, counts, fingerprint };
}

function normId (kind, value) {
  const v = String(value ?? '').trim().toLowerCase();
  return kind === 'phone' ? v.replace(/\D/g, '') : v;
}
function isoDay (sec) { return sec ? new Date(Number(sec) * 1000).toISOString().slice(0, 10) : null; }
function ftsPhrase (s) { return '"' + String(s).replace(/"/g, ' ') + '"'; }
function ftsPaths (vault, names, limit) {
  try {
    return vault.db.prepare('SELECT path FROM notes_fts WHERE notes_fts MATCH ? LIMIT ?').all(names.map(ftsPhrase).join(' OR '), limit).map((r) => r.path);
  } catch { return []; }
}
function queryRo (file, sql, args) {
  let db;
  try {
    db = new DatabaseSync(file, { readOnly: true });
    return db.prepare(sql).all(...args);
  } catch { return []; } finally { try { db?.close(); } catch { /* closed */ } }
}

function noteFrontmatter (vault, rel) {
  try {
    const { abs } = vault.safe(rel);
    return parseFrontmatter(fs.readFileSync(abs, 'utf8').slice(0, 8000)).fm || {};
  } catch { return {}; }
}

function likeEsc (s) { return String(s).replace(/[\\%_]/g, (c) => '\\' + c); }
function tail (s, n) { const t = String(s ?? ''); return t.length > n ? '…' + t.slice(-n) : t; }
function around (text, names, size = 700) {
  const t = String(text ?? '');
  const low = t.toLowerCase();
  let at = -1;
  for (const n of names) { const i = low.indexOf(n.toLowerCase()); if (i >= 0 && (at < 0 || i < at)) at = i; }
  if (t.length <= size) return t;
  if (at < 0) return t.slice(0, size);
  return t.slice(Math.max(0, at - Math.floor(size / 3)), at + Math.ceil(size * 2 / 3));
}

/** The model's answer kept honest: only cited facts survive, citations must exist, struck facts are dropped. */
export function validateDossier (raw, sources, rejected = []) {
  const ids = new Set(sources.map((s) => s.id));
  const cited = (x) => Array.isArray(x?.sources) && x.sources.length > 0 && x.sources.every((id) => ids.has(id));
  const struck = (text) => rejected.some((r) => { const a = norm(r); const b = norm(text); return a && b && (a === b || a.includes(b) || b.includes(a)); });
  const keep = (arr, max) => (Array.isArray(arr) ? arr : []).filter((x) => x && typeof x.text === 'string' && x.text.trim() && cited(x) && !struck(x.text)).slice(0, max)
    .map((x) => ({ ...x, text: x.text.trim(), sources: [...new Set(x.sources)] }));
  const lc = raw?.last_contact;
  const lastContact = lc && cited(lc) && /^\d{4}-\d{2}-\d{2}$/.test(lc.date || '') ? { date: lc.date, kind: lc.kind, about: String(lc.about || '').trim(), sources: [...new Set(lc.sources)] } : null;
  return {
    summary: typeof raw?.summary === 'string' ? raw.summary.trim() : '',
    facts: keep(raw?.facts, 8),
    topics: keep(raw?.topics, 5),
    threads: keep(raw?.threads, 8).map((t) => ({ ...t, who: t.who === 'them' ? 'them' : 'you' })),
    lastContact,
  };
}

export class Dossiers {
  constructor ({ store, vault = null, config, msGet, telegram = null, businessDb = null, memoryDb = null, fetchImpl = globalThis.fetch, log = () => {}, now = () => Date.now() }) {
    this.telegram = telegram;
    this.businessDb = businessDb;
    this.memoryDb = memoryDb;
    this.store = store;
    this.db = store.db;
    this.vault = vault;
    this.ai = config.ai || {};
    this.ownerName = config.ownerName || 'Owner';
    this.msGet = msGet;
    this.fetch = fetchImpl;
    this.log = log;
    this.now = now;
    this.db.exec(SCHEMA);
    this.budget = new Budget(this.db, 'dossier', Number(this.ai.dossierPerDay || 60), now);
    this.queue = new SerialQueue((key) => this.build(key), log);
  }

  rejected (userId, pid) {
    return this.db.prepare('SELECT text FROM person_fact_rejections WHERE user_id = ? AND pid = ? ORDER BY created_at').all(userId, pid).map((r) => r.text);
  }

  cached (userId, pid) {
    const r = this.db.prepare('SELECT * FROM person_dossiers WHERE user_id = ? AND pid = ?').get(userId, pid);
    return r ? { fingerprint: r.fingerprint, updatedAt: r.updated_at, ...JSON.parse(r.json) } : null;
  }

  /**
   * The dossier as stored, rebuilt in the background when its sources changed (or [refresh]): the answer says
   * "building" until the new one is there (the app asks again).
   */
  async get (userId, pid, { refresh = false } = {}) {
    if (!/^[A-Za-z0-9_.-]{1,80}$/.test(String(pid))) throw new DossierError(400, 'bad person id');
    const g = await gatherSources({ ownerName: this.ownerName, pid, msGet: this.msGet, vault: this.vault, store: this.store, userId, telegram: this.telegram,
      businessDb: this.businessDb, memoryDb: this.memoryDb, exclusions: this.exclusions(userId, pid) });
    const have = this.cached(userId, pid);
    const stale = !have || have.fingerprint !== g.fingerprint || refresh;
    const key = `${userId}:${pid}${refresh ? ':refresh' : ''}`;
    if (stale && g.sources.length) {
      this.pending = this.pending || new Map();
      this.pending.set(`${userId}:${pid}`, { g, refresh });
      this.queue.push(key, {}, { front: true }); // the person on screen first
    }
    const base = { pid, name: g.name, contacts: g.contacts, counts: g.counts, identity: g.identity, excluded: this.exclusions(userId, pid) };
    if (!g.sources.length) return { ...base, status: 'empty', dossier: null, sources: [] };
    if (!have) return { ...base, status: 'building', dossier: null, sources: [] };
    return { ...base, status: stale ? 'building' : 'ready', dossier: publicDossier(have), sources: have.sources || [], updatedAt: have.updatedAt };
  }

  async build (key) {
    const [userIdS, pid] = key.split(':');
    const userId = Number(userIdS);
    const job = this.pending?.get(`${userId}:${pid}`);
    if (!job) return;
    this.pending.delete(`${userId}:${pid}`);
    const { g } = job;
    if (!this.budget.take()) { this.log(`dossier ${pid}: daily budget used`); return; }
    const rejected = this.rejected(userId, pid);
    const text = renderInput(g, rejected);
    let raw;
    try {
      raw = parseAnswer(await this.askModel(text, userId));
    } catch (e) {
      this.log(`dossier ${pid}: ${e.message}`);
      return;
    }
    const d = validateDossier(raw, g.sources, rejected);
    const used = new Set([...d.facts, ...d.topics, ...d.threads, ...(d.lastContact ? [d.lastContact] : [])].flatMap((x) => x.sources));
    const json = {
      ...d,
      sources: g.sources.filter((s) => used.has(s.id)).map(({ id, kind, title, date, ref }) => ({ id, kind, title, date, ref })),
      sourceCount: g.sources.length,
    };
    this.db.prepare(`INSERT INTO person_dossiers (user_id, pid, fingerprint, json, updated_at) VALUES (?, ?, ?, ?, ?)
      ON CONFLICT (user_id, pid) DO UPDATE SET fingerprint = excluded.fingerprint, json = excluded.json, updated_at = excluded.updated_at`)
      .run(userId, pid, g.fingerprint, JSON.stringify(json), Math.floor(this.now() / 1000));
    this.log(`dossier ${pid}: ${d.facts.length} facts, ${d.threads.length} threads from ${g.sources.length} sources`);
  }

  exclusions (userId, pid) {
    return this.db.prepare('SELECT kind, value FROM person_identity_exclusions WHERE user_id = ? AND pid = ? ORDER BY created_at').all(userId, pid);
  }

  /** "Not them": an identifier (a Telegram account, a phone, an address, a name) is not this person; [restore] undoes it. */
  exclude (userId, pid, kind, value, restore = false) {
    if (!['name', 'phone', 'email', 'telegram'].includes(kind)) throw new DossierError(400, 'kind must be name, phone, email or telegram');
    const v = String(value ?? '').trim();
    if (!v || v.length > 200) throw new DossierError(400, 'value required');
    const stored = kind === 'phone' ? v.replace(/\D/g, '') : v.toLowerCase();
    if (restore) this.db.prepare('DELETE FROM person_identity_exclusions WHERE user_id = ? AND pid = ? AND kind = ? AND value = ?').run(userId, pid, kind, stored);
    else this.db.prepare('INSERT OR IGNORE INTO person_identity_exclusions (user_id, pid, kind, value, created_at) VALUES (?, ?, ?, ?, ?)').run(userId, pid, kind, stored, Math.floor(this.now() / 1000));
    return { ok: true };
  }

  /** "Not right": the fact is struck now and never stated again for this person. */
  reject (userId, pid, text) {
    const t = String(text ?? '').trim();
    if (!t || t.length > 400) throw new DossierError(400, 'text required');
    this.db.prepare('INSERT INTO person_fact_rejections (user_id, pid, text, created_at) VALUES (?, ?, ?, ?)').run(userId, pid, t, Math.floor(this.now() / 1000));
    const have = this.cached(userId, pid);
    if (have) {
      const rejected = this.rejected(userId, pid);
      const d = validateDossier({ summary: have.summary, facts: have.facts, topics: have.topics, threads: have.threads, last_contact: have.lastContact }, (have.sources || []).map((s) => ({ id: s.id })), rejected);
      this.db.prepare('UPDATE person_dossiers SET json = ? WHERE user_id = ? AND pid = ?').run(JSON.stringify({ ...have, ...d, fingerprint: undefined, updatedAt: undefined }), userId, pid);
    }
    return { ok: true };
  }

  /** `userId`: whose dossier; only the owner's may fall back to the API key (src/claude.js). */
  async askModel (text, userId) {
    const model = this.ai.dossierModel || this.ai.foldersModel || 'claude-sonnet-5';
    const r = await claudeMessages(this.fetch, this.ai, {
      model,
      max_tokens: 2500,
      system: systemPrompt(this.ownerName),
      output_config: { format: { type: 'json_schema', schema: OUTPUT } },
      messages: [{ role: 'user', content: text }],
    }, { timeoutMs: 180_000, log: this.log, label: 'dossier', userId });
    this.log(`dossier model=${model} in=${r.usage?.input_tokens ?? 0} out=${r.usage?.output_tokens ?? 0} via=${r.via}`);
    return (r.content || []).filter((b) => b.type === 'text').map((b) => b.text).join('');
  }
}

function publicDossier (d) {
  return { summary: d.summary, facts: d.facts, topics: d.topics, threads: d.threads, lastContact: d.lastContact, sourceCount: d.sourceCount };
}

export function renderInput (g, rejected = []) {
  const lines = [`Person: ${g.name}${g.aliases.length ? ` (also: ${g.aliases.join(', ')})` : ''}`,
    `Records: ${g.counts.meetings} recorded meetings (${g.counts.transcriptLines} lines they said), ${g.counts.calendar} calendar entries, ${g.counts.notes} notes, ${g.counts.emails} emails, ${g.counts.telegram} Telegram messages, ${g.counts.whatsapp} WhatsApp messages, ${g.counts.memory} assistant memory notes, ${g.counts.chats} assistant chats.`];
  if (rejected.length) lines.push('Not right (never state these):', ...rejected.map((r) => `- ${r}`));
  let out = lines.join('\n') + '\n\n';
  for (const s of g.sources) {
    const block = `[${s.id}] ${s.kind} · ${s.date || 'undated'} · ${s.title}\n${s.text}\n\n`;
    if (out.length + block.length > MAX_INPUT_CHARS) break;
    out += block;
  }
  return out;
}

export function parseAnswer (text) {
  const m = String(text ?? '').match(/\{[\s\S]*\}/);
  if (!m) throw new AiError('no JSON in the answer');
  try { return JSON.parse(m[0]); } catch { throw new AiError('answer is not valid JSON'); }
}

