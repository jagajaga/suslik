// SPDX-License-Identifier: AGPL-3.0-only

// The owner's Obsidian vault, read-only: browse, full-text search, single notes with their wiki-links
// resolved, backlinks, and the notes tied to a person (person_id) or a recording (meeting_id).
// The index lives in its own SQLite file; the vault itself is never written.

import fs from 'node:fs';
import path from 'node:path';
import { DatabaseSync } from 'node:sqlite';

export class NotesError extends Error {
  /** code: a stable reason for the apps ('bad_path', 'file_gone'), sent next to the message. */
  constructor (status, message, code = '') { super(message); this.status = status; if (code) this.code = code; }
}

const MAX_NOTE_BYTES = 1024 * 1024; // larger .md files (chat exports) are indexed by their first MiB
const SKIP_DIRS = new Set(['.obsidian', '.trash', '.git', 'node_modules']);

/** Frontmatter: scalar keys, simple lists ("aliases:\n  - X" or "[a, b]") and YAML block scalars ("description: >"
 *  folded into one paragraph, "|" kept line by line). Enough for our keys. */
export function parseFrontmatter (text) {
  if (!text.startsWith('---\n') && !text.startsWith('---\r\n')) return { fm: {}, body: text };
  const end = text.indexOf('\n---', 4);
  if (end < 0) return { fm: {}, body: text };
  const fm = {};
  let list = null;
  const rows = text.slice(4, end).split(/\r?\n/);
  for (let i = 0; i < rows.length; i++) {
    const raw = rows[i];
    const item = raw.match(/^\s+-\s+(.*)$/);
    if (item && list) { list.push(unquote(item[1])); continue; }
    const kv = raw.match(/^([A-Za-z0-9_-]+):\s*(.*)$/);
    if (!kv) continue;
    const [, k, v] = kv;
    if (v === '') { fm[k] = list = []; continue; }
    list = null;
    const block = v.match(/^([>|])([+-]?)\d?\s*(?:#.*)?$/);
    if (block) {
      const lines = [];
      while (i + 1 < rows.length && (/^\s/.test(rows[i + 1]) || rows[i + 1] === '')) lines.push(rows[++i]);
      fm[k] = blockScalar(lines, block[1], block[2]);
      continue;
    }
    fm[k] = v.startsWith('[') && v.endsWith(']') ? v.slice(1, -1).split(',').map((x) => unquote(x.trim())).filter(Boolean) : unquote(v);
  }
  const after = text.indexOf('\n', end + 4);
  return { fm, body: after < 0 ? '' : text.slice(after + 1) };
}

/** A block scalar's text: its lines without their common indent; `>` folds lines into spaces (a blank line stays a
 *  paragraph break), `|` keeps them. Trailing blank lines go unless kept (`+`). */
function blockScalar (lines, style, chomp) {
  const indent = Math.min(...lines.filter((l) => l.trim()).map((l) => l.match(/^\s*/)[0].length), Infinity);
  const body = lines.map((l) => (l.trim() ? l.slice(indent === Infinity ? 0 : indent) : ''));
  let out = style === '|' ? body.join('\n')
    : body.reduce((acc, l) => (l === '' ? `${acc}\n` : acc === '' || acc.endsWith('\n') ? acc + l : `${acc} ${l}`), '');
  if (chomp !== '+') out = out.replace(/\n+$/, '');
  return out;
}

function unquote (s) {
  s = s.trim();
  return (s.startsWith('"') && s.endsWith('"')) || (s.startsWith("'") && s.endsWith("'")) ? s.slice(1, -1) : s;
}

/**
 * [[target]], [[target|label]], [[target#heading]]; embeds (![[...]]) too, flagged. Inside a table Obsidian writes
 * [[target\|label]] (the pipe escaped from the table): that backslash is not part of the target.
 */
export function wikiLinks (body) {
  const out = [];
  for (const m of body.matchAll(/(!?)\[\[([^\]\n|#]+)(#[^\]\n|]*)?(\|[^\]\n]*)?\]\]/g)) {
    out.push({ target: m[2].trim().replace(/\\$/, '').trim(), embed: m[1] === '!' });
  }
  return out;
}

const INDEX_VERSION = 2;
const FTS_SCHEMA = "notes_fts USING fts5(path UNINDEXED, title, body, tokenize = 'unicode61 remove_diacritics 2')";

const escapeRe = (s) => s.replace(/[.*+?^${}()|[\]\\/]/g, '\\$&');

/**
 * A line of `body` around the first word that starts with one of `terms` (case-insensitive), the matching words
 * marked «so», about `words` words long, with … where it was cut; the note's start when no word matches as written
 * (the index also folds diacritics). The same shape FTS5's snippet() gave, made for one page of results only.
 */
export function snippetOf (body, terms, { words = 12 } = {}) {
  const text = String(body || '');
  const re = terms.length ? new RegExp(`(?<![\\p{L}\\p{N}])(?:${terms.map(escapeRe).join('|')})[\\p{L}\\p{N}]*`, 'iu') : null;
  const hit = re ? re.exec(text) : null;
  const at = hit ? hit.index : 0;
  const before = hit ? text.slice(Math.max(0, at - 200), at).split(/\s+/).filter(Boolean).slice(-Math.floor(words / 3)) : [];
  const head = text.slice(Math.max(0, at - 200), at);
  const after = text.slice(at, at + 40 * words).split(/\s+/).filter(Boolean).slice(0, words - before.length);
  if (!before.length && !after.length) return '';
  const shown = [...before, ...after].join(' ');
  const cutBefore = at > 0 && (at > 200 || head.trim().split(/\s+/).filter(Boolean).length > before.length);
  const cutAfter = text.slice(at).trim().split(/\s+/, words + 1).length > after.length;
  const marked = re ? shown.replace(new RegExp(re.source, 'giu'), '«$&»') : shown;
  return `${cutBefore ? '…' : ''}${marked}${cutAfter ? '…' : ''}`;
}

export class Vault {
  constructor ({ root, indexFile = ':memory:', log = () => {} }) {
    this.root = path.resolve(root);
    this.log = log;
    // Index version 2: a note's search row has the note's rowid, so changing or dropping it is a lookup. Before, it was
    // found by path, which FTS5 cannot index: every changed note scanned the whole search table (tens of thousands of notes and
    // 580 MB: 1-23 s per note, the gateway's one thread blocked meanwhile). The index is only a cache of the vault, so an
    // older one is thrown away (dropping its tables took a minute) and the next reindex reads every note again.
    this.db = new DatabaseSync(indexFile);
    const v = this.db.prepare('PRAGMA user_version').get().user_version;
    const old = v < INDEX_VERSION && this.db.prepare("SELECT COUNT(*) AS n FROM sqlite_master WHERE name = 'notes'").get().n > 0;
    if (old && indexFile !== ':memory:') {
      this.db.close();
      for (const f of [indexFile, `${indexFile}-wal`, `${indexFile}-shm`]) fs.rmSync(f, { force: true });
      this.db = new DatabaseSync(indexFile);
      this.log('notes: an index from before note ids was thrown away; the next reindex reads every note again');
    }
    this.db.exec(`PRAGMA journal_mode = WAL; PRAGMA synchronous = NORMAL;
      CREATE TABLE IF NOT EXISTS notes (
        path TEXT PRIMARY KEY, name TEXT NOT NULL, dir TEXT NOT NULL, title TEXT NOT NULL,
        mtime INTEGER NOT NULL, size INTEGER NOT NULL, person_id TEXT, meeting_id TEXT, date TEXT, links TEXT NOT NULL DEFAULT '[]'
      );
      CREATE INDEX IF NOT EXISTS notes_dir ON notes(dir);
      CREATE INDEX IF NOT EXISTS notes_name ON notes(name COLLATE NOCASE);
      CREATE INDEX IF NOT EXISTS notes_person ON notes(person_id);
      CREATE INDEX IF NOT EXISTS notes_meeting ON notes(meeting_id);
      CREATE TABLE IF NOT EXISTS links (src TEXT NOT NULL, dst_name TEXT NOT NULL COLLATE NOCASE);
      CREATE INDEX IF NOT EXISTS links_dst ON links(dst_name);
      CREATE INDEX IF NOT EXISTS links_src ON links(src);
      CREATE VIRTUAL TABLE IF NOT EXISTS ${FTS_SCHEMA};
      PRAGMA user_version = ${INDEX_VERSION};`);
    this.indexing = null;
  }

  /** Vault-relative path of a note from user input; refuses anything outside the vault or not a .md. */
  safe (rel) {
    const p = String(rel ?? '').replace(/\\/g, '/').replace(/^\/+/, '');
    if (!p || !p.toLowerCase().endsWith('.md') || p.split('/').some((s) => s === '..' || s === '' || s.startsWith('.'))) {
      throw new NotesError(400, 'bad note path', 'bad_path');
    }
    const abs = path.resolve(this.root, p);
    if (!abs.startsWith(this.root + path.sep)) throw new NotesError(400, 'bad note path', 'bad_path');
    return { rel: p, abs };
  }

  /** Walks the vault and (re)indexes changed notes, dropping deleted ones. Yields to the event loop. */
  async reindex () {
    if (this.indexing) return this.indexing;
    this.indexing = (async () => {
      const started = Date.now();
      const known = new Map(this.db.prepare('SELECT path, mtime, size FROM notes').all().map((r) => [r.path, r]));
      const seen = new Set();
      let changed = 0, n = 0;
      const upsert = this.db.prepare(`INSERT INTO notes (path, name, dir, title, mtime, size, person_id, meeting_id, date, links)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?) ON CONFLICT(path) DO UPDATE SET name = excluded.name, dir = excluded.dir, title = excluded.title,
        mtime = excluded.mtime, size = excluded.size, person_id = excluded.person_id, meeting_id = excluded.meeting_id, date = excluded.date, links = excluded.links`);
      const idOf = this.db.prepare('SELECT rowid AS id FROM notes WHERE path = ?');
      const ftsDel = this.db.prepare('DELETE FROM notes_fts WHERE rowid = ?');
      const ftsAdd = this.db.prepare('INSERT INTO notes_fts (rowid, path, title, body) VALUES (?, ?, ?, ?)');
      const linkDel = this.db.prepare('DELETE FROM links WHERE src = ?');
      const linkAdd = this.db.prepare('INSERT INTO links (src, dst_name) VALUES (?, ?)');
      const walk = async (dir) => {
        let entries;
        try { entries = await fs.promises.readdir(path.join(this.root, dir), { withFileTypes: true }); } catch { return; }
        for (const e of entries) {
          if (e.name.startsWith('.') || SKIP_DIRS.has(e.name)) continue;
          const rel = dir ? `${dir}/${e.name}` : e.name;
          if (e.isDirectory()) { await walk(rel); continue; }
          if (!e.isFile() || !e.name.toLowerCase().endsWith('.md')) continue;
          seen.add(rel);
          if (++n % 200 === 0) await new Promise((r) => setImmediate(r));
          let st;
          try { st = await fs.promises.stat(path.join(this.root, rel)); } catch { continue; }
          const k = known.get(rel);
          const mtime = Math.floor(st.mtimeMs);
          if (k && k.mtime === mtime && k.size === st.size) continue;
          let text;
          try {
            const fh = await fs.promises.open(path.join(this.root, rel));
            try {
              const buf = Buffer.alloc(Math.min(st.size, MAX_NOTE_BYTES));
              await fh.read(buf, 0, buf.length, 0);
              text = buf.toString('utf8');
            } finally { await fh.close(); }
          } catch { continue; }
          const { fm, body } = parseFrontmatter(text);
          const name = e.name.slice(0, -3);
          const h1 = body.match(/^#\s+(.+)$/m);
          const title = (h1 ? h1[1].trim() : name).slice(0, 300);
          const targets = [...new Set(wikiLinks(body).filter((l) => !l.embed).map((l) => l.target.split('/').pop().replace(/\.md$/i, '')))];
          this.db.exec('BEGIN');
          try {
            upsert.run(rel, name, dir, title, mtime, st.size, str(fm.person_id), str(fm.meeting_id), str(fm.date) || dateFromName(name), JSON.stringify(targets.slice(0, 500)));
            const { id } = idOf.get(rel);
            ftsDel.run(id);
            ftsAdd.run(id, rel, title, body);
            linkDel.run(rel);
            for (const t of targets.slice(0, 500)) linkAdd.run(rel, t);
            this.db.exec('COMMIT');
          } catch (err) {
            this.db.exec('ROLLBACK');
            this.log(`notes: ${rel}: ${err.message}`);
          }
          changed++;
        }
      };
      await walk('');
      let removed = 0;
      for (const p of known.keys()) {
        if (seen.has(p)) continue;
        const id = idOf.get(p)?.id;
        this.db.prepare('DELETE FROM notes WHERE path = ?').run(p);
        if (id != null) ftsDel.run(id);
        linkDel.run(p);
        removed++;
      }
      if (changed || removed) this.log(`notes: indexed ${seen.size} notes (${changed} changed, ${removed} removed) in ${Date.now() - started} ms`);
      return { notes: seen.size, changed, removed };
    })().finally(() => { this.indexing = null; });
    return this.indexing;
  }

  row (r) {
    return { path: r.path, title: r.title, dir: r.dir, mtime: Math.floor(r.mtime / 1000), personId: r.person_id || null, meetingId: r.meeting_id || null, date: r.date || null };
  }

  /** A folder: its subfolders (with note counts) and its notes, newest first. */
  browse (dir = '') {
    const d = String(dir ?? '').replace(/^\/+|\/+$/g, '');
    if (d.split('/').some((s) => s === '..' || s.startsWith('.'))) throw new NotesError(400, 'bad folder');
    const prefix = d ? d + '/' : '';
    const sub = new Map();
    const rows = d
      ? this.db.prepare("SELECT dir, COUNT(*) AS n FROM notes WHERE dir LIKE ? ESCAPE '\\' GROUP BY dir").all(likePrefix(prefix) + '%')
      : this.db.prepare("SELECT dir, COUNT(*) AS n FROM notes WHERE dir != '' GROUP BY dir").all();
    for (const r of rows) {
      const name = r.dir.slice(prefix.length).split('/')[0];
      sub.set(name, (sub.get(name) || 0) + r.n);
    }
    const notes = this.db.prepare('SELECT * FROM notes WHERE dir = ? ORDER BY mtime DESC LIMIT 500').all(d).map((r) => this.row(r));
    return {
      dir: d,
      folders: [...sub.entries()].map(([name, count]) => ({ name, path: prefix + name, count })).sort((a, b) => a.name.localeCompare(b.name)),
      notes,
    };
  }

  /**
   * Notes matching every word (as a word prefix), best first: title hits weigh 5, body hits 1 (bm25). One page of
   * `limit` (1-100) from `offset`; `hasMore` when more follow. Only the page is ranked into rows and given excerpts:
   * FTS5's snippet() in the ranked query was made for every match before LIMIT (live, a common word:
   * thousands of matches, seconds with the gateway's thread held), while ranking alone takes a few ms.
   */
  search (q, { limit = 30, offset = 0 } = {}) {
    const terms = String(q ?? '').trim().split(/\s+/).filter(Boolean).slice(0, 8)
      .map((t) => t.replace(/["*^():]/g, '')).filter(Boolean);
    if (!terms.length) return { notes: [], hasMore: false };
    const match = terms.map((t) => `"${t}"*`).join(' ');
    const n = Math.max(1, Math.min(Math.floor(Number(limit)) || 30, 100));
    const from = Math.min(Math.floor(Number(offset)) || 0, 10_000); // a negative OFFSET is 0 to SQLite
    const page = this.db.prepare('SELECT rowid AS id FROM notes_fts WHERE notes_fts MATCH ? ORDER BY bm25(notes_fts, 0, 5, 1) LIMIT ? OFFSET ?')
      .all(match, n + 1, from);
    const note = this.db.prepare('SELECT * FROM notes WHERE rowid = ?');
    const body = this.db.prepare('SELECT body FROM notes_fts WHERE rowid = ?');
    const notes = [];
    for (const { id } of page.slice(0, n)) {
      const r = note.get(id);
      if (r) notes.push({ ...this.row(r), snippet: snippetOf(body.get(id)?.body || '', terms) });
    }
    return { notes, hasMore: page.length > n };
  }

  /** One note: markdown without frontmatter, frontmatter keys, wiki-links resolved to paths, backlinks. */
  note (rel) {
    const { rel: p, abs } = this.safe(rel);
    let text;
    let mtime = 0;
    let real;
    try { real = fs.realpathSync(abs); } catch { throw new NotesError(404, 'no such note'); }
    // A symlink in the vault may point anywhere: only a note whose real path is in the vault is read.
    if (!real.startsWith(fs.realpathSync(this.root) + path.sep)) throw new NotesError(400, 'bad note path', 'bad_path');
    try {
      const st = fs.statSync(real);
      mtime = Math.floor(st.mtimeMs / 1000);
      if (!st.isFile()) throw new Error();
      text = fs.readFileSync(real, 'utf8');
      if (text.length > 2 * MAX_NOTE_BYTES) text = text.slice(0, 2 * MAX_NOTE_BYTES) + '\n\n…';
    } catch { throw new NotesError(404, 'no such note'); }
    const { fm, body } = parseFrontmatter(text);
    const links = {};
    for (const l of wikiLinks(body)) {
      if (l.embed || links[l.target] !== undefined) continue;
      links[l.target] = this.resolve(l.target, p);
    }
    const name = path.posix.basename(p, '.md');
    const backlinks = this.db.prepare('SELECT DISTINCT n.* FROM links l JOIN notes n ON n.path = l.src WHERE l.dst_name = ? AND n.path != ? ORDER BY n.mtime DESC LIMIT 50')
      .all(name, p).map((r) => this.row(r));
    const h1 = body.match(/^#\s+(.+)$/m);
    return {
      source: 'vault', path: p, title: h1 ? h1[1].trim() : name, mtime, markdown: body, links, backlinks,
      personId: str(fm.person_id) || null, meetingId: str(fm.meeting_id) || null, date: str(fm.date) || null,
      aliases: Array.isArray(fm.aliases) ? fm.aliases : [],
    };
  }

  /** Obsidian's resolution, simplified: an exact vault path, else the note with that name (closest folder first). */
  resolve (target, from = '') {
    const t = target.replace(/\.md$/i, '');
    if (t.includes('/')) {
      const exact = this.db.prepare('SELECT path FROM notes WHERE path = ? COLLATE NOCASE').get(t + '.md');
      if (exact) return exact.path;
    }
    const rows = this.db.prepare('SELECT path, dir FROM notes WHERE name = ? COLLATE NOCASE').all(t.split('/').pop());
    if (!rows.length) return null;
    const fromDir = path.posix.dirname(from);
    rows.sort((a, b) => (b.dir === fromDir) - (a.dir === fromDir) || a.path.length - b.path.length);
    return rows[0].path;
  }

  /** The person's own note (person_id, else People/<name>.md), and notes linking to it. */
  person (personId, name = '') {
    const own = this.db.prepare('SELECT * FROM notes WHERE person_id = ? ORDER BY mtime DESC LIMIT 1').get(String(personId))
      // A voice without a registry id: the People note named after them.
      ?? (name ? this.db.prepare("SELECT * FROM notes WHERE name = ? COLLATE NOCASE AND dir = 'People' LIMIT 1").get(String(name)) : undefined);
    const linking = own
      ? this.db.prepare('SELECT DISTINCT n.* FROM links l JOIN notes n ON n.path = l.src WHERE l.dst_name = ? AND n.path != ? ORDER BY n.mtime DESC LIMIT 30').all(own.name, own.path)
      : [];
    return { note: own ? this.row(own) : null, mentions: linking.map((r) => this.row(r)) };
  }

  meeting (meetingId) {
    return { notes: this.db.prepare('SELECT * FROM notes WHERE meeting_id = ? ORDER BY mtime DESC LIMIT 5').all(String(meetingId)).map((r) => this.row(r)) };
  }

  /** The daily note for a date (YYYY-MM-DD): Daily/<date>.md, else any note named after the date. */
  daily (date) {
    const d = String(date ?? '');
    if (!/^\d{4}-\d{2}-\d{2}$/.test(d)) throw new NotesError(400, 'date must be YYYY-MM-DD');
    const r = this.db.prepare("SELECT * FROM notes WHERE name = ? ORDER BY (dir = 'Daily') DESC, length(path) LIMIT 1").get(d);
    return { note: r ? this.row(r) : null };
  }
}

function str (v) { return typeof v === 'string' && v ? v : null; }
function dateFromName (name) { const m = name.match(/^(\d{4}-\d{2}-\d{2})/); return m ? m[1] : null; }
function likePrefix (s) { return s.replace(/[\\%_]/g, (c) => '\\' + c); }
