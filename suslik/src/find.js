// SPDX-License-Identifier: AGPL-3.0-only

// Universal search ("Find"): fuzzy search over files, meetings, people, everything.
//
// One index in its own SQLite file (dataDir/find-index.sqlite) over every source the apps show: chats, messages,
// files (names, and the text of small text files), people (the meetings service and the vault's People notes), meetings
// (title, summary, transcript lines with their time), notes, inbox items, folders and the apps' own actions.
//
//   docs        one row per thing found, with the text shown (title, body) and what filters need (type, user, chat,
//               people, folders, time, has a file)
//   docs_words  FTS5 over a folded copy (lowercase, accents off)
//   docs_tri    FTS5 trigram over the short texts: substrings and partial words
//   vocab       every word with its document count, and vocab_tri (trigram) to find spelling neighbours
//
// A query is parsed (find-text.js parseQuery), each word expanded (stem, prefix for the last word, keyboard layout
// swap between the install's layouts (keyboard.js, the OS's XKB data), transliteration both ways through the words the index holds, typo neighbours in the vocabulary: 1 typo at 5–8 letters, 2 from 9), run through the
// retrievers (words, trigrams; vectors later through addRetriever), fused with reciprocal rank fusion (k = 60) and
// re-ranked: exact or prefix title ×3, type priors for short queries, frecency (POST /api/v1/find/opened), recency.

import { spawn } from 'node:child_process';
import crypto from 'node:crypto';
import fs from 'node:fs';
import path from 'node:path';
import { DatabaseSync } from 'node:sqlite';
import { displayTitle } from './chat-look.js';
import { parseFrontmatter } from './notes.js';
import { keyboardSwap } from './keyboard.js';
import { WORD, fold, words, stemAmong, stemFloor, indexText, latinOf, nameVariants, damerau, typoBudget, parseQuery, FIND_TYPES, TYPE_LABELS } from './find-text.js';

const DAY = 86_400;
const RRF_K = 60;
const POOL = 300; // candidates per retriever
const OWNER = 1;

export const GROUP_TITLES = TYPE_LABELS.en;
/** Index types per group: transcript lines ("line") show among meetings. */
const INDEX_TYPES = { meeting: ['meeting', 'line'] };
const groupOf = (type) => (type === 'line' ? 'meeting' : type);
/** What a test account may find: its own chats, messages and files (and the app's actions). */
const NON_OWNER_TYPES = ['chat', 'message', 'file', 'action'];

const PRIOR_SHORT = { person: 1.6, folder: 1.5, chat: 1.4, action: 1.3, meeting: 1.2, file: 1.1, inbox: 1, note: 0.9, message: 0.8, line: 0.7 };
const PRIOR_LONG = { note: 0.9, line: 0.85 };

const TEXT_EXT = /\.(txt|md|markdown|csv|tsv|json|log|ya?ml|xml|html?)$/i;
const MAX_BODY = 20_000;
// feature: files.sort_search
// A file's text is searchable much further in than a message's: a PDF's first ~60 pages.
const MAX_FILE_BODY = 200_000;
const PDF_MAX_BYTES = 60 * 1024 * 1024;
const isPdf = (f) => f.mime === 'application/pdf' || /\.pdf$/i.test(f.name || '');

/**
 * The text of a PDF through poppler's pdftotext (first 300 pages, at most `max` characters, 60 s). Rejects with
 * code ENOENT when pdftotext is not installed.
 */
export function pdftotext (file, { max = MAX_FILE_BODY, timeoutMs = 60_000 } = {}) {
  return new Promise((resolve, reject) => {
    const p = spawn('pdftotext', ['-q', '-enc', 'UTF-8', '-l', '300', file, '-'], { stdio: ['ignore', 'pipe', 'ignore'] });
    const chunks = [];
    let n = 0;
    let done = false;
    const finish = (err) => {
      if (done) return;
      done = true;
      clearTimeout(timer);
      if (err) reject(err); else resolve(Buffer.concat(chunks).toString('utf8'));
    };
    const timer = setTimeout(() => { p.kill('SIGKILL'); finish(Object.assign(new Error('pdftotext timed out'), { code: 'ETIMEDOUT' })); }, timeoutMs);
    p.stdout.on('data', (b) => {
      if (n >= max * 4) return;
      chunks.push(b);
      n += b.length;
      if (n >= max * 4) { p.kill('SIGKILL'); finish(); }
    });
    p.on('error', finish);
    p.on('close', (code) => finish(code === 0 || n ? null : new Error(`pdftotext exited with ${code}`)));
  });
}
const NOTE_BODY = 3_000;
/** What docs_words holds: words only (before: each word followed by its Snowball stem). */
const WORDS_FORMAT = 'words-1';
/** Bumped when what a meeting doc holds changes: every meeting is indexed again on the next pass. */
const MEETING_DOC = 'summary-2';
/** A meeting whose summary or title matches gets this share of its best transcript moment's score on top. */
const MOMENT_SHARE = 0.3;

/**
 * The apps' own places and commands. Deep links: suslik://settings/<page>, suslik://chat/new, … (docs/API.md). `keys`: the
 * same place's title in the apps' other UI language (their own strings), so it is found in either.
 */
export const ACTIONS = [
  { id: 'new-chat', title: 'New chat', keys: 'Новый чат', link: 'suslik://chat/new' },
  { id: 'new-folder', title: 'New folder', keys: 'Новая папка', link: 'suslik://folder/new' },
  { id: 'inbox', title: 'Inbox', keys: TYPE_LABELS.ru.inbox, link: 'suslik://inbox' },
  { id: 'meetings', title: 'Meetings', keys: TYPE_LABELS.ru.meeting, link: 'suslik://meetings' },
  { id: 'people', title: 'People', keys: TYPE_LABELS.ru.person, link: 'suslik://people' },
  { id: 'notes', title: 'Notes', keys: TYPE_LABELS.ru.note, link: 'suslik://notes' },
  { id: 'files', title: 'Files', keys: TYPE_LABELS.ru.file, link: 'suslik://files' },
  { id: 'settings', title: 'Settings', keys: 'Настройки', link: 'suslik://settings' },
  { id: 'settings-notifications', title: 'Notifications settings', keys: 'Уведомления Настройки', link: 'suslik://settings/notifications' },
  { id: 'settings-appearance', title: 'Appearance', keys: 'Оформление', link: 'suslik://settings/appearance' },
  { id: 'settings-read-aloud', title: 'Read aloud', keys: 'Чтение вслух', link: 'suslik://settings/read-aloud' },
  { id: 'settings-devices', title: 'Devices', keys: 'Устройства', link: 'suslik://settings/devices' },
  { id: 'settings-passkeys', title: 'Passkeys', keys: 'Ключи доступа', link: 'suslik://settings/passkeys' },
  { id: 'settings-secrets', title: 'Secrets & payments', keys: 'Секреты', link: 'suslik://settings/secrets' },
  { id: 'settings-updates', title: 'Updates', keys: 'Обновления', link: 'suslik://settings/updates' },
  { id: 'settings-diagnostics', title: 'Diagnostics', keys: 'Диагностика', link: 'suslik://settings/diagnostics' },
];

const SCHEMA = `
PRAGMA journal_mode = WAL; PRAGMA synchronous = NORMAL;
CREATE TABLE IF NOT EXISTS docs (
  id INTEGER PRIMARY KEY,
  type TEXT NOT NULL,                        -- person | folder | chat | meeting | line | file | note | inbox | message | action
  ref TEXT NOT NULL UNIQUE,                  -- "<type>:<id>" (see refOf), what POST /find/opened names
  parent_ref TEXT,                           -- a transcript line's meeting
  user_id INTEGER NOT NULL DEFAULT 1,        -- 0 = everyone (actions)
  chat_id INTEGER,
  title TEXT NOT NULL DEFAULT '',
  body TEXT NOT NULL DEFAULT '',
  keys TEXT NOT NULL DEFAULT '',             -- indexed, never shown (aliases, spellings in the other script)
  people TEXT NOT NULL DEFAULT '[]',         -- person / voice ids
  folder_ids TEXT NOT NULL DEFAULT '[]',
  at INTEGER NOT NULL DEFAULT 0,
  has_file INTEGER NOT NULL DEFAULT 0,
  frecency REAL NOT NULL DEFAULT 0,          -- opens, decayed (30-day half-life) to opened_at
  opened_at INTEGER NOT NULL DEFAULT 0,
  version TEXT NOT NULL DEFAULT '',
  extra TEXT NOT NULL DEFAULT '{}'
);
CREATE INDEX IF NOT EXISTS docs_type ON docs(type, at);
CREATE INDEX IF NOT EXISTS docs_parent ON docs(parent_ref);
CREATE INDEX IF NOT EXISTS docs_chat ON docs(chat_id);
CREATE VIRTUAL TABLE IF NOT EXISTS docs_words USING fts5(title, body, content='', contentless_delete=1, tokenize='unicode61 remove_diacritics 0');
CREATE VIRTUAL TABLE IF NOT EXISTS docs_tri USING fts5(text, content='', contentless_delete=1, tokenize='trigram');
CREATE TABLE IF NOT EXISTS vocab (id INTEGER PRIMARY KEY, term TEXT NOT NULL UNIQUE, n INTEGER NOT NULL DEFAULT 0);
CREATE VIRTUAL TABLE IF NOT EXISTS vocab_tri USING fts5(term, content='', contentless_delete=1, tokenize='trigram');
-- The Latin spelling (find-text.js latinOf) of every vocab word in another script: a Latin query word finds them.
-- What format the index's parts are in (rewriteWords).
CREATE TABLE IF NOT EXISTS find_meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS vocab_lat (id INTEGER PRIMARY KEY, latin TEXT NOT NULL);
CREATE INDEX IF NOT EXISTS vocab_lat_latin ON vocab_lat(latin);
CREATE VIRTUAL TABLE IF NOT EXISTS vocab_lat_tri USING fts5(latin, content='', contentless_delete=1, tokenize='trigram');
-- Text taken out of PDFs (pdftotext, in the background): file id, the size it was read at, the text or why not.
CREATE TABLE IF NOT EXISTS file_text (file_id TEXT PRIMARY KEY, size INTEGER NOT NULL, text TEXT NOT NULL DEFAULT '', error TEXT, at INTEGER NOT NULL);
`;

const vocabTerms = (s) => new Set(words(s).filter((w) => w.length >= 3 && w.length <= 40 && !/^\d+$/.test(w)));
const sha = (s) => crypto.createHash('sha1').update(s).digest('base64url').slice(0, 16);
const yieldLoop = () => new Promise((r) => setImmediate(r));
/** Edits allowed between a word and its spelling in another script: one more than a typo (1 up to 8 letters, 2 from 9… capped at 2). */
const translitBudget = (w) => Math.min(2, typoBudget(w) + 1);
const quote = (w) => `"${w.replace(/"/g, '')}"`;
const clock = (s) => { s = Math.max(0, Math.floor(s)); const h = Math.floor(s / 3600), m = Math.floor(s / 60) % 60, x = s % 60; return (h ? `${h}:${String(m).padStart(2, '0')}` : `${m}`) + `:${String(x).padStart(2, '0')}`; };
const json = (s, d) => { try { return JSON.parse(s); } catch { return d; } };
const enc = (p) => String(p).split('/').map(encodeURIComponent).join('/');

/** suslik:// deep link for a doc (the grammar of docs/API.md "Deep links"). */
export function deepLink (d) {
  const x = typeof d.extra === 'string' ? json(d.extra, {}) : (d.extra || {});
  switch (d.type) {
    case 'chat': return `suslik://chat/${d.chat_id}`;
    case 'message': return `suslik://chat/${d.chat_id}?message=${x.messageId}`;
    case 'meeting': return `suslik://meeting/${encodeURIComponent(x.meetingId)}`;
    case 'line': return `suslik://meeting/${encodeURIComponent(x.meetingId)}?t=${Math.floor(x.t || 0)}`;
    case 'person': return x.personId ? `suslik://person/${encodeURIComponent(x.personId)}` : `suslik://note/${enc(x.path)}`;
    case 'note': return `suslik://note/${enc(x.path)}`;
    case 'file': return `suslik://file/${encodeURIComponent(x.fileId)}`;
    case 'inbox': return `suslik://inbox/${encodeURIComponent(x.inboxId)}`;
    case 'folder': return `suslik://folder/${x.folderId}`;
    case 'action': return x.link;
    default: return null;
  }
}

export class Find {
  /**
   * store: the gateway's Store (chats, messages, files, inbox and folders live in its db). files: Files (absPath, for
   * the text of small text files). vault: notes.js Vault. msGet: the meetings service GET (people, recordings). bridge: its
   * events keep chats and messages fresh within seconds. keyboardLayouts: XKB layout names whose keys a word may have been
   * typed on by mistake (["us", "ru"]); swap: word → its readings on the other layouts (tests inject one).
   */
  constructor ({ store, files = null, vault = null, msGet = null, bridge = null, indexFile = ':memory:', log = () => {}, now = () => Date.now(), debounceMs = 1500, pdfText = pdftotext, keyboardLayouts = [], swap = null }) {
    this.store = store;
    this.swap = swap || keyboardSwap(keyboardLayouts, { log });
    this.pdfText = pdfText;
    this.main = store.db;
    this.files = files;
    this.vault = vault;
    this.msGet = msGet;
    this.log = log;
    this.now = now;
    this.db = new DatabaseSync(indexFile);
    this.db.exec(SCHEMA);
    this.retrievers = [];
    this.vocabDelta = new Map();
    this.q = {
      byRef: this.db.prepare('SELECT id, title, body, keys, version, type FROM docs WHERE ref = ?'),
      pdfGet: this.db.prepare('SELECT size, text, error, at FROM file_text WHERE file_id = ?'),
      insert: this.db.prepare(`INSERT INTO docs (type, ref, parent_ref, user_id, chat_id, title, body, keys, people, folder_ids, at, has_file, version, extra)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)`),
      update: this.db.prepare(`UPDATE docs SET type = ?, parent_ref = ?, user_id = ?, chat_id = ?, title = ?, body = ?, keys = ?, people = ?, folder_ids = ?,
        at = ?, has_file = ?, version = ?, extra = ? WHERE id = ?`),
      wordsAdd: this.db.prepare('INSERT INTO docs_words (rowid, title, body) VALUES (?, ?, ?)'),
      wordsDel: this.db.prepare('DELETE FROM docs_words WHERE rowid = ?'),
      triAdd: this.db.prepare('INSERT INTO docs_tri (rowid, text) VALUES (?, ?)'),
      triDel: this.db.prepare('DELETE FROM docs_tri WHERE rowid = ?'),
      del: this.db.prepare('DELETE FROM docs WHERE id = ?'),
      vocabGet: this.db.prepare('SELECT id, n FROM vocab WHERE term = ?'),
      vocabIns: this.db.prepare('INSERT INTO vocab (term, n) VALUES (?, ?)'),
      vocabSet: this.db.prepare('UPDATE vocab SET n = ? WHERE id = ?'),
      vocabDel: this.db.prepare('DELETE FROM vocab WHERE id = ?'),
      vocabTriAdd: this.db.prepare('INSERT INTO vocab_tri (rowid, term) VALUES (?, ?)'),
      vocabTriDel: this.db.prepare('DELETE FROM vocab_tri WHERE rowid = ?'),
      vocabN: this.db.prepare('SELECT n FROM vocab WHERE term = ?'),
      vocabPrefix: this.db.prepare("SELECT term, n FROM vocab WHERE term >= ? AND term < ? || char(1114111) ORDER BY n DESC LIMIT 1"),
      vocabSiblings: this.db.prepare("SELECT term FROM vocab WHERE term >= ? AND term < ? || char(1114111) AND length(term) <= ? ORDER BY n DESC LIMIT 300"),
      latAdd: this.db.prepare('INSERT OR REPLACE INTO vocab_lat (id, latin) VALUES (?, ?)'),
      latTriAdd: this.db.prepare('INSERT INTO vocab_lat_tri (rowid, latin) VALUES (?, ?)'),
      latDel: this.db.prepare('DELETE FROM vocab_lat WHERE id = ?'),
      latTriDel: this.db.prepare('DELETE FROM vocab_lat_tri WHERE rowid = ?'),
      byLatin: this.db.prepare('SELECT v.term, v.n FROM vocab_lat l JOIN vocab v ON v.id = l.id WHERE l.latin = ? ORDER BY v.n DESC LIMIT 3'),
      byLatinPrefix: this.db.prepare("SELECT v.term, v.n FROM vocab_lat l JOIN vocab v ON v.id = l.id WHERE l.latin >= ? AND l.latin < ? || char(1114111) ORDER BY v.n DESC LIMIT 3"),
    };
    this.fillLatin();
    this.pending = new Set();
    this.timer = null;
    this.debounceMs = debounceMs;
    if (bridge) {
      const soon = (chatId) => this.soon(chatId);
      bridge.on('message', (m) => { if (!m.streaming) soon(m.chatId); });
      bridge.on('chat', (c) => soon(c.id));
      bridge.on('chat.deleted', (d) => soon(d.chatId ?? d.id));
      bridge.on('messages.deleted', (d) => soon(d.chatId));
      bridge.on('folders', () => soon('folders'));
    }
  }

  /** A retriever: ({ groups, parsed, where, args, limit }) → doc ids, best first (async allowed). Step 6: vectors. */
  addRetriever (fn) { this.retrievers.push(fn); }

  // ------------------------------------------------------------------ writing

  tx (fn) {
    this.db.exec('BEGIN');
    try { const r = fn(); this.flushVocab(); this.db.exec('COMMIT'); return r; } catch (e) { this.db.exec('ROLLBACK'); this.vocabDelta.clear(); throw e; }
  }

  /** Adds or replaces a doc; unchanged docs (same version) are left alone. Returns true when written. */
  upsert (d) {
    const title = String(d.title ?? '').slice(0, 500);
    const body = String(d.body ?? '').slice(0, d.maxBody || MAX_BODY);
    const keys = String(d.keys ?? '').slice(0, 4000);
    const people = JSON.stringify(d.people || []);
    const folderIds = JSON.stringify(d.folderIds || []);
    const extra = JSON.stringify(d.extra || {});
    const at = Math.floor(Number(d.at) || 0);
    const userId = d.userId ?? OWNER;
    const version = d.version ?? sha(JSON.stringify([title, body, keys, people, folderIds, extra, at, userId, d.chatId, d.hasFile]));
    const old = this.q.byRef.get(d.ref);
    if (old && old.version === version && old.type === d.type) return false;
    let id;
    if (old) {
      id = old.id;
      this.vocabCount(old, -1);
      this.q.wordsDel.run(id);
      this.q.triDel.run(id);
      this.q.update.run(d.type, d.parentRef ?? null, userId, d.chatId ?? null, title, body, keys, people, folderIds, at, d.hasFile ? 1 : 0, version, extra, id);
    } else {
      id = Number(this.q.insert.run(d.type, d.ref, d.parentRef ?? null, userId, d.chatId ?? null, title, body, keys, people, folderIds, at, d.hasFile ? 1 : 0, version, extra).lastInsertRowid);
    }
    // Lines and messages carry their meeting's or chat's title for display only: indexing it would match every line.
    const indexTitle = d.indexTitle === false ? '' : title;
    this.q.wordsAdd.run(id, indexText(indexTitle), indexText(body + ' ' + keys));
    if (d.tri !== false) {
      const tri = d.tri === 'title' ? `${indexTitle} ${keys}` : `${indexTitle} ${body.slice(0, 4000)} ${keys}`;
      this.q.triAdd.run(id, fold(tri).replace(/\s+/g, ' '));
    }
    this.vocabCount({ title: indexTitle, body: d.vocabBody === false ? '' : body, keys, type: d.type }, +1);
    return true;
  }

  vocabCount (doc, sign) {
    const terms = vocabTerms(`${doc.type === 'line' || doc.type === 'message' ? '' : doc.title} ${doc.type === 'note' ? '' : doc.body} ${doc.keys || ''}`);
    for (const t of terms) this.vocabDelta.set(t, (this.vocabDelta.get(t) || 0) + sign);
  }

  flushVocab () {
    for (const [term, delta] of this.vocabDelta) {
      if (!delta) continue;
      const r = this.q.vocabGet.get(term);
      if (!r) {
        if (delta <= 0) continue;
        const id = Number(this.q.vocabIns.run(term, delta).lastInsertRowid);
        this.q.vocabTriAdd.run(id, term);
        this.addLatin(id, term);
      } else if (r.n + delta <= 0) {
        this.q.vocabDel.run(r.id);
        this.q.vocabTriDel.run(r.id);
        if (this.q.latDel.run(r.id).changes) this.q.latTriDel.run(r.id);
      } else this.q.vocabSet.run(r.n + delta, r.id);
    }
    this.vocabDelta.clear();
  }

  addLatin (id, term) {
    const lat = latinOf(term);
    if (lat.length < 3) return;
    this.q.latAdd.run(id, lat);
    this.q.latTriAdd.run(id, lat);
  }

  /** An index made before vocab_lat existed gets the Latin spellings of its words once. */
  fillLatin () {
    if (this.db.prepare('SELECT 1 FROM vocab_lat LIMIT 1').get() || !this.db.prepare('SELECT 1 FROM vocab LIMIT 1').get()) return;
    this.db.exec('BEGIN');
    try {
      for (const r of this.db.prepare('SELECT id, term FROM vocab').all()) this.addLatin(r.id, r.term);
      this.db.exec('COMMIT');
    } catch (e) { this.db.exec('ROLLBACK'); throw e; }
  }

  /** Words in other scripts whose Latin spelling is `w` (a prefix of it for the word being typed), or within its typo budget. */
  fromLatin (w, { prefix = false, fuzzy = true } = {}) {
    if (w.length < 4) return [];
    const exact = this.q.byLatin.all(w);
    if (exact.length) return exact.map((r) => r.term);
    if (prefix) { const p = this.q.byLatinPrefix.all(w, w); if (p.length) return p.map((r) => r.term); }
    if (!fuzzy) return [];
    const budget = translitBudget(w);
    const grams = new Set();
    for (let i = 0; i + 3 <= w.length; i++) grams.add(w.slice(i, i + 3));
    const rows = this.db.prepare(`SELECT l.latin, v.term, v.n FROM vocab_lat_tri JOIN vocab_lat l ON l.id = vocab_lat_tri.rowid JOIN vocab v ON v.id = l.id
      WHERE vocab_lat_tri MATCH ? AND length(l.latin) BETWEEN ? AND ? ORDER BY rank LIMIT 200`).all([...grams].map(quote).join(' OR '), w.length - budget, w.length + budget);
    const out = [];
    for (const r of rows) { const dist = damerau(w, r.latin, budget); if (dist <= budget) out.push({ ...r, dist }); }
    out.sort((a, b) => a.dist - b.dist || b.n - a.n);
    return out.filter((c) => c.dist === out[0]?.dist).slice(0, 3).map((c) => c.term);
  }

  removeId (id) {
    const old = this.db.prepare('SELECT id, type, title, body, keys FROM docs WHERE id = ?').get(id);
    if (!old) return;
    this.vocabCount(old, -1);
    this.q.wordsDel.run(id);
    this.q.triDel.run(id);
    this.q.del.run(id);
  }

  /** Drops docs of a type (refs starting with `prefix`, optionally of one chat) that the source no longer has. */
  reconcile (type, seen, { prefix = `${type}:`, chatId = null } = {}) {
    const rows = chatId == null
      ? this.db.prepare("SELECT id, ref FROM docs WHERE type = ? AND ref >= ? AND ref < ? || char(1114111)").all(type, prefix, prefix)
      : this.db.prepare('SELECT id, ref FROM docs WHERE type = ? AND chat_id = ?').all(type, chatId);
    let n = 0;
    for (const r of rows) if (!seen.has(r.ref)) { this.removeId(r.id); n++; }
    return n;
  }

  // ------------------------------------------------------------------ sources: the gateway's own database

  has (table) { return !!this.main.prepare("SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?").get(table); }

  chatFolders () {
    const map = new Map();
    if (!this.has('chat_folders') || !this.has('folders')) return map;
    for (const r of this.main.prepare('SELECT cf.chat_id, cf.folder_id FROM chat_folders cf JOIN folders f ON f.id = cf.folder_id WHERE cf.removed = 0 AND f.deleted = 0 ORDER BY cf.folder_id').all()) {
      if (!map.has(r.chat_id)) map.set(r.chat_id, []);
      map.get(r.chat_id).push(r.folder_id);
    }
    return map;
  }

  /** Chats, messages, files, inbox, folders and actions; one chat (and its messages) when chatId is given. */
  syncLocal (chatId = null) {
    const started = Date.now();
    let n = 0;
    this.tx(() => {
      const folderMap = this.chatFolders();
      const chats = this.main.prepare(`SELECT * FROM chats c WHERE deleted = 0 AND (? IS NULL OR id = ?)
        AND EXISTS (SELECT 1 FROM messages m WHERE m.chat_id = c.id AND m.hidden = 0)`).all(chatId, chatId);
      const seenChats = new Set();
      for (const c of chats) {
        const ref = `chat:${c.id}`;
        seenChats.add(ref);
        const shown = displayTitle(c);
        const emoji = c.custom_emoji || c.emoji || '';
        n += this.upsert({ type: 'chat', ref, userId: c.user_id, chatId: c.id, title: shown, body: [c.title !== shown ? c.title : '', c.auto_title !== shown ? c.auto_title : ''].filter(Boolean).join(' · '),
          folderIds: folderMap.get(c.id) || [], at: c.updated_at, extra: { emoji, origin: c.origin } });
      }
      if (chatId == null) this.reconcile('chat', seenChats);
      else if (!seenChats.size) { const gone = this.q.byRef.get(`chat:${chatId}`); if (gone) this.removeId(gone.id); }

      const msgs = this.main.prepare(`SELECT m.chat_id, m.id, m.role, m.text, m.date, m.attachments, c.user_id FROM messages m JOIN chats c ON c.id = m.chat_id
        WHERE c.deleted = 0 AND m.hidden = 0 AND m.streaming = 0 AND (? IS NULL OR m.chat_id = ?)`).all(chatId, chatId);
      const seenMsgs = new Set();
      this.fileChats ??= new Map();
      for (const m of msgs) {
        const atts = json(m.attachments, []);
        for (const a of atts) if (a?.fileId) this.fileChats.set(a.fileId, { chatId: m.chat_id, messageId: m.id });
        const text = String(m.text || '').trim();
        if (!text && !atts.length) continue;
        const ref = `message:${m.chat_id}:${m.id}`;
        seenMsgs.add(ref);
        n += this.upsert({ type: 'message', ref, userId: m.user_id, chatId: m.chat_id, indexTitle: false, title: '', tri: true,
          body: [text, ...atts.map((a) => a?.name).filter(Boolean)].join('\n'), at: m.date, hasFile: atts.length > 0,
          folderIds: folderMap.get(m.chat_id) || [], extra: { messageId: m.id, role: m.role } });
      }
      if (chatId == null) this.reconcile('message', seenMsgs);
      else this.reconcile('message', seenMsgs, { chatId });
      if (chatId != null) {
        // A new attachment: its file joins the index with the next full pass, now.
        const known = this.has('files') ? this.main.prepare("SELECT 1 FROM files WHERE id = ? AND origin != 'avatar'") : null;
        if (known && [...this.fileChats].some(([fid, l]) => l.chatId === chatId && !this.q.byRef.get(`file:${fid}`) && known.get(fid))) this.soon('files');
        return;
      }

      if (this.has('files')) {
        const seen = new Set();
        for (const f of this.main.prepare("SELECT * FROM files WHERE origin != 'avatar' AND (origin != 'upload' OR received = 1)").all()) {
          const ref = `file:${f.id}`;
          seen.add(ref);
          const link = this.fileChats.get(f.id);
          // The chat's title is a key: "files from the Madrid chat" finds them by that chat's name.
          const chat = link ? this.main.prepare('SELECT * FROM chats WHERE id = ?').get(link.chatId) : null;
          const chatTitle = chat && !chat.deleted ? displayTitle(chat) : '';
          const pdf = isPdf(f) ? this.q.pdfGet.get(f.id) : null;
          const version = sha(`${f.name}|${f.size}|${f.user_id}|${link?.chatId}|${link?.messageId}|${chatTitle}|${pdf?.at ?? ''}`);
          if (this.q.byRef.get(ref)?.version === version) continue;
          n += this.upsert({ type: 'file', ref, userId: f.user_id, chatId: link?.chatId ?? null, title: f.name, body: this.fileText(f), maxBody: MAX_FILE_BODY, keys: chatTitle, hasFile: true, at: f.created_at, version,
            extra: { fileId: f.id, mime: f.mime, size: f.size, messageId: link?.messageId ?? null } });
        }
        this.reconcile('file', seen);
      }
      if (this.has('inbox')) {
        const seen = new Set();
        for (const r of this.main.prepare('SELECT * FROM inbox WHERE dismissed_at IS NULL').all()) {
          const ref = `inbox:${r.id}`;
          seen.add(ref);
          n += this.upsert({ type: 'inbox', ref, userId: r.user_id, chatId: r.chat_id ?? null, title: r.title, body: r.body, at: r.created_at, extra: { inboxId: r.id, kind: r.kind, target: r.target } });
        }
        this.reconcile('inbox', seen);
      }
      if (this.has('folders')) {
        const seen = new Set();
        for (const f of this.main.prepare('SELECT * FROM folders WHERE deleted = 0').all()) {
          const ref = `folder:${f.id}`;
          seen.add(ref);
          n += this.upsert({ type: 'folder', ref, userId: f.user_id, title: f.title, body: f.description, at: f.updated_at, extra: { folderId: f.id, emoji: f.emoji } });
        }
        this.reconcile('folder', seen);
      }
      const seen = new Set();
      for (const a of ACTIONS) {
        seen.add(`action:${a.id}`);
        n += this.upsert({ type: 'action', ref: `action:${a.id}`, userId: 0, title: a.title, keys: a.keys, extra: { link: a.link } });
      }
      this.reconcile('action', seen);
    });
    if (n && chatId == null) this.log(`find: ${n} local docs updated in ${Date.now() - started} ms`);
    return n;
  }

  /** The text of a file the gateway holds: small text files read here, PDFs as extractPdfs left them; else none. */
  fileText (f) {
    if (isPdf(f)) {
      const r = this.q.pdfGet.get(f.id);
      return r && r.size === f.size ? r.text : '';
    }
    if (!this.files || !(TEXT_EXT.test(f.name) || /^text\/|json/.test(f.mime)) || f.size > 2 * 1024 * 1024) return '';
    try {
      const fd = fs.openSync(this.files.absPath(f), 'r');
      try {
        const buf = Buffer.alloc(Math.min(f.size, 64 * 1024));
        fs.readSync(fd, buf, 0, buf.length, 0);
        return buf.toString('utf8').replace(/\u0000/g, '');
      } finally { fs.closeSync(fd); }
    } catch { return ''; }
  }

  /**
   * Reads the text of PDFs not read yet (or changed size), one at a time, then re-indexes the files that got text.
   * Find PDFs by what is in them. No pdftotext (a dev machine): logged once, PDFs stay names only.
   */
  async extractPdfs () {
    if (!this.pdfText || !this.files || this.pdfBusy || this.pdfOff || !this.has('files')) return 0;
    this.pdfBusy = true;
    let n = 0;
    try {
      const all = this.main.prepare("SELECT * FROM files WHERE origin != 'avatar' AND (origin != 'upload' OR received = 1)").all();
      for (const f of all.filter(isPdf)) {
        const had = this.q.pdfGet.get(f.id);
        if (had && had.size === f.size) continue;
        let text = '';
        let error = null;
        const file = this.files.absPath(f);
        if (f.size > PDF_MAX_BYTES) error = 'too big';
        else if (!fs.existsSync(file)) continue; // not fetched yet: tried again on the next pass
        else {
          try {
            text = String(await this.pdfText(file) || '').replace(/\u0000/g, '').replace(/[ \t]+/g, ' ').replace(/\n{3,}/g, '\n\n').slice(0, MAX_FILE_BODY);
          } catch (e) {
            if (e.code === 'ENOENT') { this.pdfOff = true; this.log('find: pdftotext is not installed; PDFs are found by name only'); break; }
            error = String(e.message || e).slice(0, 200);
          }
        }
        this.db.prepare(`INSERT INTO file_text (file_id, size, text, error, at) VALUES (?, ?, ?, ?, ?)
          ON CONFLICT(file_id) DO UPDATE SET size = excluded.size, text = excluded.text, error = excluded.error, at = excluded.at`).run(f.id, f.size, text, error, Math.floor(this.now() / 1000));
        n++;
        await yieldLoop();
      }
    } finally { this.pdfBusy = false; }
    if (n) {
      this.log(`find: read the text of ${n} PDF${n === 1 ? '' : 's'}`);
      this.syncLocal();
    }
    return n;
  }

  kickPdfs () { this.extractPdfs().catch((e) => this.log(`find: pdf text: ${e.message}`)); }

  /** Debounced refresh of a chat (or of the folders) after a bridge event. */
  soon (key) {
    if (key == null) return;
    this.pending.add(key);
    if (this.timer) return;
    this.timer = setTimeout(() => {
      this.timer = null;
      const keys = [...this.pending];
      this.pending.clear();
      try {
        // A chat id refreshes that chat; anything else ('folders', 'inbox', 'files') everything local.
        if (keys.some((k) => !Number.isInteger(Number(k))) || keys.length > 20) { this.syncLocal(); this.kickPdfs(); } else for (const k of keys) this.syncLocal(Number(k));
      } catch (e) { this.log(`find: update failed: ${e.message}`); }
    }, this.debounceMs);
    this.timer.unref?.();
  }

  // ------------------------------------------------------------------ sources: the meetings service and the vault (owner only)

  async syncPeople () {
    if (!this.msGet) return 0;
    const r = await this.msGet('/v1/people?limit=100');
    const people = r?.people || [];
    this.personVoices = new Map(people.map((p) => [p.id, (p.voices || []).map((v) => (typeof v === 'string' ? v : v.id))]));
    let n = 0;
    this.tx(() => {
      const seen = new Set();
      for (const p of people) {
        const ref = `person:${p.id}`;
        seen.add(ref);
        const names = [p.name, ...(p.aliases || [])].filter(Boolean);
        n += this.upsert({ type: 'person', ref, title: p.name || p.id, body: (p.aliases || []).join(', '),
          keys: [...nameVariants(names.join(' ')), ...(p.hints || [])].join(' '), people: [p.id, ...this.personVoices.get(p.id)],
          tri: true, extra: { personId: p.id, recordings: p.recordings ?? null, owner: !!p.owner } });
      }
      this.reconcile('person', seen, { prefix: 'person:p_' });
    });
    return n;
  }

  async syncMeetings () {
    if (!this.msGet) return 0;
    if (!this.personVoices) await this.syncPeople().catch(() => {});
    const voiceToPerson = new Map();
    for (const [pid, vs] of this.personVoices || []) for (const v of vs) voiceToPerson.set(v, pid);
    const r = await this.msGet('/v1/recordings?limit=5000');
    const recs = (r?.recordings || []).filter((x) => x.status === 'done');
    const seen = new Set();
    const noSummary = [];
    let n = 0;
    for (const rec of recs) {
      const ref = `meeting:${rec.id}`;
      seen.add(ref);
      const labels = [...new Set((rec.participants || []).filter((p) => p.named).map((p) => p.label).filter(Boolean))];
      const version = sha(`${MEETING_DOC}|${rec.title}|${labels.join(',')}|${rec.meeting_start}|${rec.emoji || ''}`);
      if (this.q.byRef.get(ref)?.version === version) continue;
      let d = null;
      try { d = await this.msGet(`/v1/recordings/${encodeURIComponent(rec.id)}/detail`); } catch (e) { this.log(`find: meeting ${rec.id}: ${e.message}`); continue; }
      if (!d) continue;
      const s = d.summary || {};
      const at = Math.floor((Date.parse(rec.meeting_start || '') || (rec.received_at || 0) * 1000) / 1000);
      const title = rec.title || s.title || 'Recording';
      // What the meeting was about is its body: the meetings service's summary,
      // else the Summary section of its vault note; then who was there. The snippet comes from here, never the transcript.
      let summary = summaryText(s);
      let source = summary ? 'meetings' : null;
      let invited = [];
      if (!summary) {
        const note = await this.meetingNote(rec.id);
        if (note?.summary) { summary = note.summary; source = 'note'; }
        invited = note?.invited || [];
      }
      if (!source) noSummary.push(rec.id);
      const attendees = [...new Set([...labels, ...nameList(d.calendar?.attendees), ...invited])];
      const body = [summary, attendees.length ? `With ${attendees.join(', ')}` : ''].filter(Boolean).join('\n');
      const keys = [s.title && s.title !== title ? s.title : '', d.calendar?.title && d.calendar.title !== title ? d.calendar.title : '', ...labels, ...nameVariants(attendees.join(' '))];
      const people = [...new Set((rec.participants || []).flatMap((p) => [p.person, voiceToPerson.get(p.person)]).filter(Boolean))];
      const labelOf = new Map((d.speakers || []).map((sp) => [sp.speaker, sp.label || `Speaker ${sp.speaker}`]));
      const chunks = [];
      let cur = null;
      for (const t of d.turns || []) {
        const text = String(t?.text || '').replace(/\s+/g, ' ').trim();
        if (!text) continue;
        const line = `${labelOf.get(t.speaker) || `Speaker ${t.speaker}`}: ${text}`;
        if (!cur || cur.text.length + line.length > 400) { cur = { start: Number(t.start) || 0, text: '', marks: [] }; chunks.push(cur); }
        if (cur.text) cur.text += '\n';
        cur.marks.push([cur.text.length, Math.floor(Number(t.start) || 0)]); // where each turn starts: the link goes to the matching one
        cur.text += line;
      }
      this.tx(() => {
        n += this.upsert({ type: 'meeting', ref, title, body, keys: keys.filter(Boolean).join(' '), people, at, version,
          extra: { meetingId: rec.id, duration: Math.round(rec.duration_s || 0), participants: labels, summary: source, ...(rec.emoji ? { emoji: rec.emoji } : {}) } });
        for (const old of this.db.prepare('SELECT id FROM docs WHERE parent_ref = ?').all(ref)) this.removeId(old.id);
        for (const c of chunks) {
          this.upsert({ type: 'line', ref: `line:${rec.id}:${Math.floor(c.start)}:${chunks.indexOf(c)}`, parentRef: ref, title, indexTitle: false, body: c.text, people, at,
            tri: false, extra: { meetingId: rec.id, t: Math.floor(c.start), marks: c.marks } });
        }
      });
      await yieldLoop();
    }
    if (recs.length || r) {
      this.tx(() => {
        for (const row of this.db.prepare("SELECT id, ref FROM docs WHERE type = 'meeting'").all()) {
          if (seen.has(row.ref)) continue;
          for (const l of this.db.prepare('SELECT id FROM docs WHERE parent_ref = ?').all(row.ref)) this.removeId(l.id);
          this.removeId(row.id);
        }
      });
    }
    if (n) this.log(`find: ${n} meetings indexed${noSummary.length ? `, ${noSummary.length} without a summary (title and attendees only): ${noSummary.slice(0, 10).join(', ')}` : ''}`);
    return n;
  }

  /** Meetings indexed without a summary (neither the meetings service's nor their note's): they are found by title and attendees. */
  meetingsWithoutSummary () {
    return this.db.prepare("SELECT COUNT(*) AS n FROM docs WHERE type = 'meeting' AND json_extract(extra, '$.summary') IS NULL").get().n;
  }

  /** A meeting's vault note (Real Meetings/…, meeting_id in its front matter): its first section (the summary) and who was invited. */
  async meetingNote (meetingId) {
    const v = this.vault;
    if (!v) return null;
    const r = v.db.prepare('SELECT path, size FROM notes WHERE meeting_id = ? LIMIT 1').get(meetingId);
    if (!r) return null;
    let text = '';
    try {
      const fh = await fs.promises.open(path.join(v.root, r.path));
      try { const buf = Buffer.alloc(Math.min(r.size, 32 * 1024)); await fh.read(buf, 0, buf.length, 0); text = buf.toString('utf8'); } finally { await fh.close(); }
    } catch { return null; }
    const { fm, body } = parseFrontmatter(text);
    // The note's first section is its summary: the meetings service writes it first (render.py note_markdown).
    const sec = body.match(/^##\s+\S.*$([\s\S]*?)(?=^##\s|(?![\s\S]))/m);
    return { summary: sec ? cleanNote(sec[1]).slice(0, NOTE_BODY) : '', invited: nameList(fm.invited) };
  }

  /** The vault's notes (title and the first few KB); People notes are people. Meeting notes are their meetings. */
  async syncNotes () {
    const v = this.vault;
    if (!v) return 0;
    if (v.indexing) await v.indexing.catch(() => {});
    const started = Date.now();
    const known = new Map(this.db.prepare("SELECT ref, version FROM docs WHERE type = 'note' OR (type = 'person' AND ref LIKE 'person:note/%')").all().map((r) => [r.ref, r.version]));
    const msPeople = new Set(this.db.prepare("SELECT ref FROM docs WHERE ref LIKE 'person:p_%'").all().map((r) => r.ref.slice(7)));
    const seen = new Set();
    const todo = [];
    for (const r of v.db.prepare('SELECT path, name, dir, title, mtime, size, person_id, meeting_id, date FROM notes').all()) {
      if (r.meeting_id && this.msGet) continue; // the meeting itself is indexed, with its transcript
      const isPerson = r.dir === 'People' || r.dir.startsWith('People/');
      if (isPerson && r.person_id && msPeople.has(r.person_id)) continue; // the meetings service's person
      const ref = isPerson ? `person:note/${r.path}` : `note:${r.path}`;
      seen.add(ref);
      const version = `${r.mtime}:${r.size}`;
      if (known.get(ref) !== version) todo.push({ ...r, ref, version, isPerson });
    }
    let n = 0;
    for (let i = 0; i < todo.length; i += 200) {
      const batch = [];
      for (const r of todo.slice(i, i + 200)) {
        let text = '';
        try {
          const fh = await fs.promises.open(path.join(v.root, r.path));
          try { const buf = Buffer.alloc(Math.min(r.size, 16 * 1024)); await fh.read(buf, 0, buf.length, 0); text = buf.toString('utf8'); } finally { await fh.close(); }
        } catch { continue; }
        batch.push({ r, ...parseFrontmatter(text) });
      }
      this.tx(() => {
        for (const { r, fm, body } of batch) {
          const aliases = Array.isArray(fm.aliases) ? fm.aliases.map(String) : [];
          const at = r.date && /^\d{4}-\d{2}-\d{2}/.test(r.date) ? Date.parse(r.date.slice(0, 10)) / 1000 : Math.floor(r.mtime / 1000);
          const clean = cleanNote(body.replace(/^#\s+.*$/m, '')).slice(0, NOTE_BODY);
          n += this.upsert(r.isPerson
            ? { type: 'person', ref: r.ref, title: r.title, body: [aliases.join(', '), clean.slice(0, 600)].filter(Boolean).join('\n'), keys: nameVariants([r.title, ...aliases].join(' ')).join(' '),
                people: r.person_id ? [r.person_id] : [], at, version: r.version, tri: 'title', vocabBody: false, extra: { personId: r.person_id || null, path: r.path } }
            : { type: 'note', ref: r.ref, title: r.title, body: clean, keys: aliases.join(' '), people: r.person_id ? [r.person_id] : [], at, version: r.version,
                tri: 'title', vocabBody: false, extra: { path: r.path, dir: r.dir } });
        }
      });
      await yieldLoop();
    }
    this.tx(() => {
      for (const ref of known.keys()) if (!seen.has(ref)) { const row = this.q.byRef.get(ref); if (row) { this.removeId(row.id); n++; } }
    });
    if (n) this.log(`find: ${n} notes indexed in ${Date.now() - started} ms`);
    return n;
  }

  /**
   * An index written when every word was followed by its Snowball stem gets its words written again, without the
   * stems (once, in the background; docs_words.version in find_meta says it is done).
   */
  async rewriteWords () {
    if (this.db.prepare("SELECT value FROM find_meta WHERE key = 'words'").get()?.value === WORDS_FORMAT) return 0;
    const ids = this.db.prepare('SELECT id FROM docs ORDER BY id').all().map((r) => r.id);
    const get = this.db.prepare('SELECT id, type, title, body, keys FROM docs WHERE id = ?');
    let n = 0;
    for (let i = 0; i < ids.length; i += 500) {
      this.tx(() => {
        for (const id of ids.slice(i, i + 500)) {
          const d = get.get(id);
          if (!d) continue;
          this.q.wordsDel.run(id);
          this.q.wordsAdd.run(id, indexText(d.type === 'line' || d.type === 'message' ? '' : d.title), indexText(d.body + ' ' + d.keys));
          n++;
        }
      });
      await yieldLoop();
    }
    this.db.prepare("INSERT OR REPLACE INTO find_meta (key, value) VALUES ('words', ?)").run(WORDS_FORMAT);
    if (n) this.log(`find: ${n} docs' words written again (no stems)`);
    return n;
  }

  /** Builds what is missing, then keeps it fresh: local every 5 min (events in between), meetings 10 min, notes 5 min. */
  start () {
    const run = (name, fn) => fn().catch((e) => this.log(`find: ${name}: ${e.message}`));
    try { this.syncLocal(); } catch (e) { this.log(`find: local: ${e.message}`); }
    this.kickPdfs();
    (async () => {
      await run('words', () => this.rewriteWords());
      await run('people', () => this.syncPeople());
      await run('meetings', () => this.syncMeetings());
      await run('notes', () => this.syncNotes());
    })();
    const every = (ms, fn) => setInterval(fn, ms).unref();
    every(5 * 60_000, () => { try { this.syncLocal(); } catch (e) { this.log(`find: local: ${e.message}`); } this.kickPdfs(); run('notes', () => this.syncNotes()); });
    every(10 * 60_000, () => run('people', () => this.syncPeople()).then(() => run('meetings', () => this.syncMeetings())));
  }

  // ------------------------------------------------------------------ query

  vocabN (w) { return this.q.vocabN.get(w)?.n || 0; }
  vocabPrefixed (w) { return this.q.vocabPrefix.get(w, w) || null; }

  /** A word's stem among the index's own words (find-text.js stemAmong): "встречи" → "встреч". Memoised per pass. */
  stem (w) {
    if (w.length < 5) return w;
    this.stems ??= new Map();
    let st = this.stems.get(w);
    if (st === undefined) {
      const lo = w.slice(0, stemFloor(w));
      st = stemAmong(w, this.q.vocabSiblings.all(lo, lo, w.length + 2).map((r) => r.term));
      if (this.stems.size > 5000) this.stems.clear();
      this.stems.set(w, st);
    }
    return st;
  }

  /** Vocabulary words within the typo budget of `w`, best (closest, then most frequent) first. */
  typos (w, budget) {
    const grams = new Set();
    for (let i = 0; i + 3 <= w.length; i++) grams.add(w.slice(i, i + 3));
    if (!grams.size) return [];
    const rows = this.db.prepare(`SELECT v.term, v.n FROM vocab_tri JOIN vocab v ON v.id = vocab_tri.rowid
      WHERE vocab_tri MATCH ? AND length(v.term) BETWEEN ? AND ? ORDER BY rank LIMIT 200`).all([...grams].map(quote).join(' OR '), w.length - budget, w.length + budget);
    const out = [];
    for (const r of rows) {
      if (r.term === w) continue;
      const dist = damerau(w, r.term, budget);
      if (dist <= budget) out.push({ term: r.term, n: r.n, dist });
    }
    out.sort((a, b) => a.dist - b.dist || b.n - a.n);
    // The closest spellings only: "fundation" is "foundation" (1), not also "function" (2).
    return out.filter((c) => c.dist === out[0].dist).slice(0, 3);
  }

  /** A query word's forms: itself, its stem, a prefix for the word being typed, layout swap, transliteration, typos. */
  expand (t, { prefix = false } = {}) {
    const forms = [];
    const add = (w, why, pre = false) => { if (w && !forms.some((f) => f.w === w && f.prefix === pre)) forms.push({ w, why, prefix: pre }); };
    add(t, 'exact', prefix && t.length >= 2);
    const st = this.stem(t);
    if (st !== t) add(st, 'stem', true);
    const nT = this.vocabN(t);
    const known = (w) => this.vocabN(w) > 0 || (prefix && w.length >= 3 && this.vocabPrefixed(w));
    for (const sw of this.swap(t).map(fold)) {
      if (sw !== t && (this.vocabN(sw) > nT || (!nT && known(sw)))) { add(sw, 'layout', prefix); const s2 = this.stem(sw); if (s2 !== sw) add(s2, 'layout', true); }
    }
    // Another script: a word's Latin spelling ("гриша" → "grisha"); a Latin word, the words whose Latin spelling it is.
    const lat = latinOf(t);
    // Spellings differ by a letter or two between scripts ("максим" is "maksim", the name is "Maxim"): for a word rare
    // in its own script, the closest words of the other within one more typo than usual are taken too.
    if (lat) {
      if (known(lat)) { add(lat, 'translit', prefix); const s2 = this.stem(lat); if (s2 !== lat) add(s2, 'translit', true); }
      if (lat.length >= 4 && nT < 3) for (const c of this.typos(lat, translitBudget(lat))) add(c.term, 'translit');
    } else if (/^[a-z]+$/.test(t)) {
      for (const w of this.fromLatin(t, { prefix, fuzzy: nT < 3 })) { add(w, 'translit', prefix); const s2 = this.stem(w); if (s2 !== w) add(s2, 'translit', true); }
    }
    const budget = typoBudget(t);
    const hasPrefix = prefix && t.length >= 3 && this.vocabPrefixed(t);
    if (budget && nT < 3 && !hasPrefix) {
      for (const c of this.typos(t, budget)) if (c.n > nT * 5) { add(c.term, 'typo'); const s2 = this.stem(c.term); if (s2 !== c.term) add(s2, 'typo', true); }
    }
    return { term: t, forms };
  }

  /** Who from:/with: names: people docs matching the name (meetings service ids and voices, People notes). */
  resolvePeople (names, userId) {
    const out = [];
    for (const name of names) {
      const ws = words(name);
      if (!ws.length) continue;
      const groups = ws.map((w, i) => this.expand(w, { prefix: i === ws.length - 1 }));
      const rows = this.db.prepare(`SELECT d.* FROM docs_words JOIN docs d ON d.id = docs_words.rowid WHERE docs_words MATCH ? AND d.type = 'person'
        AND d.user_id = ? ORDER BY bm25(docs_words, 5, 1) LIMIT 5`).all(matchExpr(groups), userId);
      const ids = new Set();
      for (const r of rows) for (const p of json(r.people, [])) ids.add(p);
      out.push({ query: name, groups, ids: [...ids], people: rows.map((r) => ({ ref: r.ref, title: r.title, personId: json(r.extra, {}).personId || null })) });
    }
    return out;
  }

  resolveFolders (names, userId) {
    const out = [];
    for (const name of names) {
      const ws = words(name);
      if (!ws.length) continue;
      const groups = ws.map((w, i) => this.expand(w, { prefix: i === ws.length - 1 }));
      const r = this.db.prepare(`SELECT d.* FROM docs_words JOIN docs d ON d.id = docs_words.rowid WHERE docs_words MATCH ? AND d.type = 'folder'
        AND d.user_id = ? ORDER BY bm25(docs_words, 5, 1) LIMIT 1`).get(matchExpr(groups), userId);
      out.push({ query: name, folderId: r ? json(r.extra, {}).folderId : null, title: r?.title ?? null });
    }
    return out;
  }

  /**
   * GET /api/v1/find. types: comma-separated group types; limit: items per group (5 by default, 20 for one type);
   * cursor: from a group's `cursor` (paging within one type).
   */
  async find (userId, { q = '', types = '', limit = null, cursor = null } = {}) {
    const t0 = performance.now();
    const parsed = parseQuery(q);
    const owner = userId === OWNER;
    let groupTypes = owner ? FIND_TYPES : NON_OWNER_TYPES.slice();
    const asked = String(types || '').split(',').map((s) => s.trim()).filter((s) => FIND_TYPES.includes(s));
    if (asked.length) groupTypes = groupTypes.filter((t) => asked.includes(t));
    if (parsed.types.length) groupTypes = groupTypes.filter((t) => parsed.types.includes(t));
    const single = groupTypes.length === 1;
    const perGroup = Math.max(1, Math.min(Number(limit) || (single ? 20 : 5), 50));
    const offset = single && cursor ? Math.max(0, Number(json(Buffer.from(String(cursor), 'base64url').toString(), {}).o) || 0) : 0;

    const where = ['d.user_id IN (?, 0)'];
    const args = [userId];
    const idxTypes = groupTypes.flatMap((t) => INDEX_TYPES[t] || [t]);
    where.push(`d.type IN (${idxTypes.map(() => '?').join(',')})`);
    args.push(...idxTypes);
    if (parsed.after != null) { where.push('d.at >= ?'); args.push(parsed.after); }
    if (parsed.before != null) { where.push('d.at < ?'); args.push(parsed.before); }
    if (parsed.hasFile) where.push('d.has_file = 1');
    const people = owner ? this.resolvePeople(parsed.people, userId) : [];
    for (const p of people) {
      // The person's meetings (participants), notes and People entries by id; anything else that names them.
      const byId = p.ids.length ? `EXISTS (SELECT 1 FROM json_each(d.people) j WHERE j.value IN (${p.ids.map(() => '?').join(',')}))` : '0';
      where.push(`(${byId} OR d.id IN (SELECT rowid FROM docs_words WHERE docs_words MATCH ?))`);
      args.push(...p.ids, nameExpr(p));
    }
    const folders = this.resolveFolders(parsed.folders, userId);
    for (const f of folders) {
      const members = f.folderId == null ? [] : this.main.prepare('SELECT chat_id FROM chat_folders WHERE folder_id = ? AND removed = 0').all(f.folderId).map((r) => r.chat_id);
      where.push(`d.chat_id IN (${members.map(() => '?').join(',') || 'NULL'})`);
      args.push(...members);
    }
    const W = where.join(' AND ');

    const last = parsed.terms.length - 1;
    const groups = parsed.terms.map((t, i) => this.expand(t, { prefix: i === last && !parsed.trailingSpace }));
    const ctx = { groups, parsed, where: W, args, limit: POOL, userId };
    const lists = [];
    if (groups.length) {
      if (idxTypes.includes('line')) {
        // Transcript moments get their own pool: 22k short lines would otherwise fill the word pool ahead of the
        // meetings' summaries (and only ever count through their meeting, see below).
        lists.push(this.wordIds({ ...ctx, where: `${W} AND d.type != 'line'` }));
        lists.push(this.wordIds({ ...ctx, where: `${W} AND d.type = 'line'` }));
      } else lists.push(this.wordIds(ctx));
      lists.push(this.titleIds(ctx));
      lists.push(this.trigramIds(ctx));
      for (const r of this.retrievers) { try { lists.push(await r(ctx)); } catch (e) { this.log(`find: retriever: ${e.message}`); } }
    } else if (parsed.chips.length || parsed.exclude.length) {
      lists.push(this.db.prepare(`SELECT d.id FROM docs d WHERE ${W} ORDER BY d.at DESC LIMIT ?`).all(...args, POOL).map((r) => r.id));
    }
    const fused = new Map();
    for (const list of lists) list.forEach((id, rank) => fused.set(id, (fused.get(id) || 0) + 1 / (RRF_K + rank + 1)));

    // Re-rank the pool.
    const ids = [...fused.keys()];
    const docs = new Map();
    for (let i = 0; i < ids.length; i += 500) {
      const part = ids.slice(i, i + 500);
      for (const d of this.db.prepare(`SELECT * FROM docs WHERE id IN (${part.map(() => '?').join(',')})`).all(...part)) docs.set(d.id, d);
    }
    const now = Math.floor(this.now() / 1000);
    const short = parsed.terms.length <= 2 && parsed.terms.join('').length <= 14;
    const qNorm = parsed.terms.join(' ');
    const match = matcher(groups);
    const scored = [];
    const moments = new Map(); // meeting ref -> its best matching transcript moment
    // An excluded word goes with its forms: a document word starting with its stem.
    const ex = parsed.exclude.map((w) => this.stem(w));
    const excluded = (d) => ex.length > 0 && words(`${d.title} ${d.body}`).some((w) => ex.some((x) => w === x || (x.length >= 4 && w.startsWith(x))));
    for (const [id, base] of fused) {
      const d = docs.get(id);
      if (!d) continue;
      if (parsed.phrases.length) {
        const all = ` ${words(`${d.title} ${d.body} ${d.keys}`).join(' ')} `;
        if (parsed.phrases.some((p) => !all.includes(` ${p} `))) continue;
      }
      if (excluded(d)) continue;
      let s = base;
      const tWords = words(d.title);
      const tNorm = tWords.join(' ');
      const titleBoost = qNorm && (tNorm === qNorm || tNorm.startsWith(qNorm + ' ') || (groups.length && tNorm.startsWith(qNorm)));
      if (d.type !== 'line' && d.type !== 'message' && qNorm) {
        if (titleBoost) s *= tNorm === qNorm ? 3.6 : 3; // the exact title just ahead of titles starting with it
        else if (groups.length && groups.every((g) => tWords.some((w) => match.one(g, w)))) s *= 1.6;
      }
      s *= (short ? PRIOR_SHORT : PRIOR_LONG)[d.type] ?? 1;
      if (d.frecency > 0) s *= 1 + Math.log1p(d.frecency * 2 ** (-(now - d.opened_at) / (30 * DAY)));
      const age = Math.max(0, now - d.at) / DAY;
      if (d.type === 'message' || d.type === 'line') s *= 0.35 + 0.65 * 2 ** (-age / 60);
      else if (d.at && !['person', 'folder', 'action'].includes(d.type)) s *= 0.7 + 0.3 * 2 ** (-age / 365);
      if (d.type === 'line') { const b = moments.get(d.parent_ref); if (!b || s > b.s) moments.set(d.parent_ref, { d, s }); continue; }
      scored.push({ d, s, titleBoost });
    }

    // A matching transcript moment is never a result of its own: it rolls up into its meeting (one result, the
    // summary as its snippet, the moment alongside). A meeting whose summary or title matches gets a share of the
    // moment's score; one found only through its transcript ranks after every meeting that matches by itself.
    if (moments.size) {
      const meetings = new Map(scored.filter((x) => x.d.type === 'meeting').map((x) => [x.d.ref, x]));
      const missing = [...moments.keys()].filter((r) => !meetings.has(r));
      const parents = new Map();
      for (let i = 0; i < missing.length; i += 500) {
        const part = missing.slice(i, i + 500);
        for (const d of this.db.prepare(`SELECT * FROM docs WHERE type = 'meeting' AND ref IN (${part.map(() => '?').join(',')})`).all(...part)) parents.set(d.ref, d);
      }
      for (const [ref, m] of moments) {
        const x = meetings.get(ref);
        if (x) { x.moment = m; x.s += MOMENT_SHARE * m.s; continue; }
        const d = parents.get(ref);
        if (d && !excluded(d)) scored.push({ d, s: m.s, titleBoost: false, moment: m, momentOnly: true });
      }
    }
    scored.sort((a, b) => b.s - a.s);

    // Group, keeping a few messages per chat when showing every type.
    const byGroup = new Map();
    const perChat = new Map();
    for (const x of scored) {
      const g = groupOf(x.d.type);
      if (!single && x.d.type === 'message') {
        const k = perChat.get(x.d.chat_id) || 0;
        if (k >= 3) continue;
        perChat.set(x.d.chat_id, k + 1);
      }
      if (!byGroup.has(g)) byGroup.set(g, []);
      byGroup.get(g).push(x);
    }
    const meetingXs = byGroup.get('meeting');
    if (meetingXs) meetingXs.sort((a, b) => (a.momentOnly ? 1 : 0) - (b.momentOnly ? 1 : 0) || b.s - a.s);
    const out = [];
    for (const [type, xs] of byGroup) {
      const page = xs.slice(offset, offset + perGroup);
      if (!page.length) continue;
      const more = xs.length > offset + perGroup;
      out.push({
        type, title: GROUP_TITLES[type], best: Math.max(...page.map((x) => x.s)), total: xs.length,
        items: page.map((x) => this.item(x, match)),
        more, cursor: more ? Buffer.from(JSON.stringify({ o: offset + perGroup })).toString('base64url') : null,
      });
    }
    out.sort((a, b) => b.best - a.best);
    const top = scored[0] && out.length ? out[0].items[0] : null;
    for (const g of out) delete g.best;
    const filters = {
      types: parsed.types, after: parsed.after, before: parsed.before, hasFile: parsed.hasFile, phrases: parsed.phrases, exclude: parsed.exclude,
      people: people.map((p) => ({ query: p.query, matches: p.people })), folders: folders.map((f) => ({ query: f.query, folderId: f.folderId, title: f.title })),
      chips: parsed.chips,
    };
    return {
      query: { text: String(q ?? ''), terms: parsed.terms, filters, expansions: groups.map((g) => ({ term: g.term, forms: g.forms.filter((f) => f.why !== 'exact').map((f) => ({ word: f.w, why: f.why })) })) },
      groups: out,
      topHit: top,
      tookMs: Math.round((performance.now() - t0) * 10) / 10,
    };
  }

  wordIds ({ groups, where, args, limit }) {
    const run = (expr) => this.db.prepare(`SELECT d.id FROM docs_words JOIN docs d ON d.id = docs_words.rowid WHERE docs_words MATCH ? AND ${where}
      ORDER BY bm25(docs_words, 4.0, 1.0) LIMIT ?`).all(expr, ...args, limit).map((r) => r.id);
    let ids = run(matchExpr(groups));
    // Nothing has every word: things with most of them still help ("harbor fundation conf").
    if (ids.length < 5 && groups.length > 1) ids = [...new Set([...ids, ...run(groups.map(groupExpr).join(' OR '))])];
    return ids;
  }

  /** Titles with every word, shortest (closest to the query) first: "Northwind" the folder before "Northwind inbox triage". */
  titleIds ({ groups, where, args, limit }) {
    return this.db.prepare(`SELECT d.id FROM docs_words JOIN docs d ON d.id = docs_words.rowid WHERE docs_words MATCH ? AND ${where}
      ORDER BY length(d.title), d.at DESC LIMIT ?`).all(`title : (${matchExpr(groups)})`, ...args, Math.min(limit, 100)).map((r) => r.id);
  }

  trigramIds ({ groups, parsed, where, args, limit }) {
    const terms = groups.map((g) => g.term).filter((t) => [...t].length >= 3);
    if (!terms.length || terms.length < groups.length - 1) return [];
    return this.db.prepare(`SELECT d.id FROM docs_tri JOIN docs d ON d.id = docs_tri.rowid WHERE docs_tri MATCH ? AND ${where}
      ORDER BY bm25(docs_tri) LIMIT ?`).all(terms.map(quote).join(' AND '), ...args, limit).map((r) => r.id);
  }

  /** One result as the apps get it. */
  item ({ d, s, titleBoost, moment }, match) {
    const x = json(d.extra, {});
    const why = new Set();
    const titleSpans = match.spans(d.title, why);
    if (titleSpans.length || titleBoost) why.add('title');
    const { snippet, highlights } = snippetOf(d.body, match, why);
    // Matched only what is indexed but not shown: an alias, a spelling in the other script, an action's keywords.
    if (!titleSpans.length && !highlights.length && d.keys && match.spans(d.keys, why).length) why.add('alias');
    let found = null;
    if (moment) {
      // A meeting's best matching transcript moment: the turn the match is in (a line doc holds a few turns).
      const lx = json(moment.d.extra, {});
      const m = snippetOf(moment.d.body, match, why);
      let t = lx.t || 0;
      for (const [off, at] of lx.marks || []) if (off <= Math.max(0, m.first)) t = at;
      found = { t, snippet: m.snippet, highlights: m.highlights };
    }
    why.delete('exact');
    let title = d.title;
    let subtitle = null;
    if (d.type === 'message') {
      const chat = this.store.chatById(d.chat_id);
      title = chat ? displayTitle(chat) : 'Chat';
      subtitle = x.role === 'user' ? 'You' : 'Суслик';
    } else if (d.type === 'meeting') subtitle = (x.participants || []).join(', ') || null;
    else if (d.type === 'file') subtitle = x.mime || null;
    else if (d.type === 'note') subtitle = x.dir || null;
    const item = {
      type: groupOf(d.type), kind: d.type, ref: d.ref, title, subtitle, snippet, highlights,
      titleHighlights: d.type === 'message' ? [] : titleSpans, why: [...why], deepLink: deepLink({ ...d, extra: x }), at: d.at || null, score: Math.round(s * 1e5) / 1e5,
    };
    if (x.emoji) item.emoji = x.emoji;
    if (d.chat_id != null && ['chat', 'message', 'file'].includes(d.type)) item.chatId = d.chat_id;
    if (d.type === 'message') item.messageId = x.messageId;
    if (d.type === 'meeting') { item.meetingId = x.meetingId; if (found) item.moment = found; }
    if (d.type === 'person' && x.personId) item.personId = x.personId;
    if (d.type === 'file') {
      item.fileId = x.fileId; item.mime = x.mime; item.size = x.size; item.messageId = x.messageId ?? null;
      const chat = d.chat_id != null ? this.store.chatById(d.chat_id) : null;
      item.chatTitle = chat && !chat.deleted ? displayTitle(chat) : null;
    }
    if (d.type === 'note' || (d.type === 'person' && x.path)) item.path = x.path;
    return item;
  }

  /** POST /api/v1/find/opened: the thing was opened from the results (frecency). */
  opened (userId, ref) {
    const now = Math.floor(this.now() / 1000);
    const r = this.db.prepare('SELECT id, frecency, opened_at FROM docs WHERE ref = ? AND user_id IN (?, 0)').get(String(ref ?? ''), userId);
    if (!r) return { recorded: false };
    const f = r.frecency * 2 ** (-(now - r.opened_at) / (30 * DAY)) + 1;
    this.db.prepare('UPDATE docs SET frecency = ?, opened_at = ? WHERE id = ?').run(f, now, r.id);
    return { recorded: true };
  }

  stats () {
    return Object.fromEntries(this.db.prepare('SELECT type, COUNT(*) AS n FROM docs GROUP BY type').all().map((r) => [r.type, r.n]));
  }
}

// ------------------------------------------------------------------ helpers

/** A note's markdown as plain text: comments, bold, quotes and embeds off, [[links]] as their text. */
function cleanNote (md) {
  return String(md).replace(/<!--[\s\S]*?-->/g, '').replace(/\*\*|__|^>\s?/gm, '').replace(/!\[\[[^\]]*\]\]/g, '')
    .replace(/\[\[([^\]|#]*)(?:#[^\]|]*)?(?:\|([^\]]*))?\]\]/g, (_, t, l) => l || t).replace(/\n{3,}/g, '\n\n').trim();
}

/** The meetings service's summary as text: description, key points, decisions, action items (with who owns them). */
function summaryText (s) {
  const list = (v) => {
    const x = typeof v === 'string' ? json(v, v) : v;
    return (Array.isArray(x) ? x : x ? [x] : []).map((i) => {
      if (typeof i === 'string') return i;
      const t = i?.task || i?.text || i?.title || '';
      return t ? (i.owner ? `${t} (${i.owner})` : t) : JSON.stringify(i);
    });
  };
  return [s.description, ...list(s.key_points), ...list(s.key_topics), ...list(s.decisions), ...list(s.action_items)]
    .map((x) => String(x ?? '').trim()).filter(Boolean).join('\n');
}

/** Names from a list of strings or { name, email } objects. */
function nameList (v) {
  return (Array.isArray(v) ? v : []).map((a) => String((typeof a === 'string' ? a : a?.name || a?.displayName || a?.email) ?? '').trim()).filter(Boolean);
}

function groupExpr (g) { return '(' + g.forms.map((f) => quote(f.w) + (f.prefix ? '*' : '')).join(' OR ') + ')'; }
function matchExpr (groups) { return groups.map(groupExpr).join(' AND '); }
function nameExpr (p) { return matchExpr(p.groups); }

/** Which query form a document word matches, and the spans of matching words in a text (memoised per query). */
function matcher (groups) {
  const formHit = (f, w) => {
    if (w === f.w) return f.why;
    if (f.prefix && w.startsWith(f.w)) return f.why === 'exact' ? 'prefix' : f.why;
    return null;
  };
  const one = (g, w) => {
    let best = null;
    for (const f of g.forms) {
      const h = formHit(f, w);
      if (h === 'exact') return h;
      if (h && !best) best = h;
    }
    if (!best && g.term.length >= 3 && w.includes(g.term)) best = 'partial';
    return best;
  };
  const memo = new Map();
  const any = (w) => {
    let h = memo.get(w);
    if (h !== undefined) return h;
    h = null;
    for (const g of groups) { h = one(g, w); if (h) break; }
    memo.set(w, h);
    return h;
  };
  const rawMemo = new Map();
  const anyRaw = (raw) => { let h = rawMemo.get(raw); if (h === undefined) { h = any(fold(raw)); rawMemo.set(raw, h); } return h; };
  const spans = (text, why) => {
    const out = [];
    if (!groups.length || !text) return out;
    for (const m of String(text).matchAll(WORD)) {
      const h = anyRaw(m[0]);
      if (h) { out.push([m.index, m.index + m[0].length]); why?.add(h); }
    }
    return out;
  };
  const firstIn = (text) => { for (const m of String(text).matchAll(WORD)) if (anyRaw(m[0])) return m.index; return -1; };
  return { one, any, spans, firstIn };
}

/** ~200 characters of the body around the first match, whitespace collapsed, with the matching words' spans. */
function snippetOf (body, match, why) {
  const text = String(body || '');
  if (!text) return { snippet: '', highlights: [], first: -1 };
  const first = match.firstIn(text);
  let start = first > 60 ? first - 60 : 0;
  if (start > 0) { const sp = text.lastIndexOf(' ', start); start = sp > first - 90 && sp >= 0 ? sp + 1 : start; }
  const raw = text.slice(start, start + 220);
  const snippet = (start > 0 ? '…' : '') + raw.replace(/\s+/g, ' ').trim() + (start + 220 < text.length ? '…' : '');
  return { snippet, highlights: match.spans(snippet, why), first };
}
