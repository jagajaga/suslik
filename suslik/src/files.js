// SPDX-License-Identifier: AGPL-3.0-only

// Files: resumable uploads of any size from the app (streamed to disk, never buffered),
// downloads with Range, and the bot's own media (media://inbound/..., media://outbound/...)
// exposed under the same /api/v1/files/:id URLs. Files the bot attaches to a reply that OpenClaw keeps as
// managed media (/api/chat/media/outgoing/...) are fetched once over OpenClaw's HTTP and kept here.
//
// Uploads are written straight into a directory OpenClaw can read (deployed: its
// media/inbound/suslik), so the agent gets every file as a real path, whatever the size.
//
// A file the bot attaches from its own workspace (MEDIA:/home/node/.openclaw/workspace/x.js) is copied into
// Suslik's storage the first time a reply names it (origin 'copied'): later edits or deletes in the workspace
// never change a file already sent. Only paths inside the configured roots (botFileRoots) are read.
import crypto from 'node:crypto';
import fs from 'node:fs';
import path from 'node:path';
import { pipeline } from 'node:stream/promises';
import { Transform } from 'node:stream';
import { nowSec } from './db.js';

/** OpenClaw's media directory as the agent sees it (bot files are read there). */
const AGENT_MEDIA_DIR = '/home/node/.openclaw/media';

export class FileError extends Error {
  constructor (status, message, extra = {}) {
    super(message);
    this.status = status;
    Object.assign(this, extra);
  }
}

export const FILES_SCHEMA = `
CREATE TABLE IF NOT EXISTS files (
  id TEXT PRIMARY KEY,
  user_id INTEGER NOT NULL,
  origin TEXT NOT NULL DEFAULT 'upload',   -- upload | openclaw | managed | copied | avatar
  name TEXT NOT NULL,
  mime TEXT NOT NULL,
  size INTEGER NOT NULL,
  received INTEGER NOT NULL DEFAULT 0,
  rel_path TEXT NOT NULL,                  -- under uploadsDir (upload) or mediaDir (openclaw); managed: OpenClaw URL path; copied: the agent's path
  width INTEGER NOT NULL DEFAULT 0,
  height INTEGER NOT NULL DEFAULT 0,
  duration INTEGER NOT NULL DEFAULT 0,
  created_at INTEGER NOT NULL
);
`;

/** File name safe on every filesystem, keeping the extension and non-Latin letters. */
export function safeName (name) {
  const base = path.basename(String(name || 'file')).normalize('NFC');
  const cleaned = base.replace(/[\u0000-\u001f<>:"/\\|?*]+/g, '_').replace(/^\.+/, '').slice(-120);
  return cleaned || 'file';
}

export function kindOf (mime) {
  if (mime.startsWith('image/')) return 'photo';
  if (mime.startsWith('video/')) return 'video';
  if (mime === 'audio/ogg' || mime === 'audio/opus') return 'voice';
  if (mime.startsWith('audio/')) return 'audio';
  return 'document';
}

const MIME_BY_EXT = {
  '.pdf': 'application/pdf', '.png': 'image/png', '.jpg': 'image/jpeg', '.jpeg': 'image/jpeg', '.webp': 'image/webp',
  '.gif': 'image/gif', '.heic': 'image/heic', '.mp4': 'video/mp4', '.mov': 'video/quicktime', '.webm': 'video/webm',
  '.ogg': 'audio/ogg', '.oga': 'audio/ogg', '.opus': 'audio/ogg', '.mp3': 'audio/mpeg', '.m4a': 'audio/mp4', '.wav': 'audio/wav',
  '.txt': 'text/plain', '.md': 'text/markdown', '.csv': 'text/csv', '.json': 'application/json', '.zip': 'application/zip',
  '.docx': 'application/vnd.openxmlformats-officedocument.wordprocessingml.document',
  '.xlsx': 'application/vnd.openxmlformats-officedocument.spreadsheetml.sheet',
};

export function guessMime (name, given) {
  const g = String(given || '').toLowerCase();
  if (g && g.includes('/') && g !== 'application/octet-stream') return g;
  return MIME_BY_EXT[path.extname(String(name)).toLowerCase()] || 'application/octet-stream';
}

export function fileJson (row) {
  return {
    fileId: row.id, name: row.name, mimeType: row.mime, size: row.size, kind: kindOf(row.mime),
    width: row.width, height: row.height, duration: row.duration,
    // A bot file that is no longer on disk: the app shows a "no longer available" card.
    missing: (row.origin === 'openclaw' || row.origin === 'managed' || row.origin === 'copied') && row.size === 0,
  };
}

/**
 * OpenClaw media reference -> path relative to its media directory, or null.
 * Accepts media://inbound/x, /home/node/.openclaw/media/inbound/x, .../openclaw/media/inbound/x.
 */
export function mediaRel (url) {
  const u = String(url || '').trim();
  let rel = null;
  const m = /^media:\/\/(.+)$/.exec(u);
  if (m) rel = m[1];
  else {
    const p = /(?:^|\/)(?:\.openclaw|openclaw)\/media\/((?:inbound|outbound|outgoing|tool-image-generation|browser)\/.+)$/.exec(u);
    if (p) rel = p[1];
  }
  if (!rel) return null;
  rel = path.posix.normalize(rel);
  if (rel.startsWith('..') || path.isAbsolute(rel)) return null;
  return rel;
}

/**
 * `SUSLIK_BOT_FILE_ROOTS`: "agentDir=localDir,..." -> [{agent, local}]. agentDir is a directory as the agent sees
 * it (its MEDIA: paths), localDir the same directory mounted read-only here.
 */
export function parseBotFileRoots (spec) {
  const roots = [];
  for (const part of String(spec || '').split(',')) {
    const [agent, local] = part.split('=').map((x) => (x || '').trim());
    if (!agent || !local || !agent.startsWith('/') || !path.isAbsolute(local)) continue;
    roots.push({ agent: path.posix.normalize(agent).replace(/\/+$/, ''), local: path.resolve(local) });
  }
  return roots;
}

/** A path the bot names (MEDIA:/..., file:///...) -> normalized absolute agent path, or null. */
export function agentPathOf (url) {
  let u = String(url || '').trim();
  if (/^file:\/\//i.test(u)) {
    try { u = decodeURIComponent(u.slice(7)); } catch { return null; }
  }
  if (!u.startsWith('/') || u.includes('\0')) return null;
  return path.posix.normalize(u);
}

const COPY_CHUNK = 1 << 20;

const UUID = '[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}';
/** OpenClaw's route for a managed outgoing file (a reply's attachment): /api/chat/media/outgoing/<session>/<id>/full. */
const MANAGED_URL = new RegExp(`^/api/chat/media/outgoing/([^/?#]+)/(${UUID})/full$`, 'i');
const MANAGED_ARTIFACT = new RegExp(`^artifact_managed_(?:media|image)_(${UUID})$`, 'i');

/**
 * A reply attachment OpenClaw keeps as managed media -> {path, attachmentId}, or null.
 * `url` is OpenClaw's own route (query dropped); the artifact id must name the same attachment when given.
 */
export function managedRef (url, artifactId) {
  const m = MANAGED_URL.exec(String(url || '').split('?')[0]);
  if (!m) return null;
  let session;
  try { session = decodeURIComponent(m[1]); } catch { return null; }
  if (!session || /[/\\\0]/.test(session)) return null;
  const a = artifactId ? MANAGED_ARTIFACT.exec(String(artifactId)) : null;
  if (artifactId && (!a || a[1].toLowerCase() !== m[2].toLowerCase())) return null;
  return { path: `/api/chat/media/outgoing/${encodeURIComponent(session)}/${m[2].toLowerCase()}/full`, attachmentId: m[2].toLowerCase() };
}

/** Parses a single "bytes=a-b" range. Returns null for none/invalid, or {start, end} inclusive. */
export function parseRange (header, size) {
  const m = /^bytes=(\d*)-(\d*)$/.exec(String(header || '').trim());
  if (!m || (m[1] === '' && m[2] === '')) return null;
  let start, end;
  if (m[1] === '') { // suffix: last N bytes
    const n = Number(m[2]);
    if (n === 0) return 'unsatisfiable';
    start = Math.max(0, size - n);
    end = size - 1;
  } else {
    start = Number(m[1]);
    end = m[2] === '' ? size - 1 : Math.min(Number(m[2]), size - 1);
  }
  if (start >= size || start > end) return 'unsatisfiable';
  return { start, end };
}

export class Files {
  /**
   * @param uploadsDir where uploads are written (readable by OpenClaw)
   * @param agentUploadsDir the same directory as the agent sees it
   * @param mediaDir OpenClaw's media directory (read-only), for media:// URLs
   */
  constructor ({
    db, uploadsDir, agentUploadsDir, mediaDir, maxUploadBytes, avatarsDir = '', botMediaDir = '', fetchManaged = null, log = () => {},
    botFileRoots = [], botFileMaxBytes = 64 * 2 ** 20, ownerId = 1, rawMessage = null,
  }) {
    /** A transcript row as OpenClaw stored it, by event id (transcript-raw.js), for paths its display form drops. */
    this.rawMessage = rawMessage;
    this.avatarsDir = avatarsDir;
    /** Directories the bot may attach files from (copied here on first sight); only the owner's chats get them. */
    this.botFileRoots = botFileRoots;
    this.botFileMaxBytes = botFileMaxBytes;
    this.ownerId = ownerId;
    this.warned = new Set();
    /** Local copies of managed bot files; fetchManaged(path) = OpenClaw's HTTP response for its media route. */
    this.botMediaDir = botMediaDir;
    this.fetchManaged = fetchManaged;
    this.log = log;
    this.fetching = new Map();
    this.db = db;
    this.uploadsDir = uploadsDir;
    this.agentUploadsDir = agentUploadsDir || uploadsDir;
    this.mediaDir = mediaDir;
    this.maxUploadBytes = maxUploadBytes;
    db.exec(FILES_SCHEMA);
    fs.mkdirSync(uploadsDir, { recursive: true });
  }

  row (id) {
    return this.db.prepare('SELECT * FROM files WHERE id = ?').get(String(id));
  }

  owned (id, userId) {
    const r = this.row(id);
    // Bot media belongs to the owner's (Telegram) chats; test accounts never see it.
    if (!r || (r.user_id !== userId)) throw new FileError(404, 'File not found');
    return r;
  }

  absPath (row) {
    if (row.origin === 'openclaw') return path.join(this.mediaDir, row.rel_path);
    if (row.origin === 'avatar') return path.join(this.avatarsDir, row.rel_path);
    if (row.origin === 'managed' || row.origin === 'copied') return path.join(this.botMediaDir, row.id);
    return path.join(this.uploadsDir, row.rel_path);
  }

  /** Path of an uploaded file as the agent sees it. */
  agentPath (row) {
    if (row.origin === 'openclaw') return path.posix.join(AGENT_MEDIA_DIR, row.rel_path);
    if (row.origin === 'copied') return row.rel_path; // where the bot wrote it (may have changed since)
    return path.posix.join(this.agentUploadsDir, row.rel_path);
  }

  createUpload (userId, { name, mimeType, size, width = 0, height = 0, duration = 0 }) {
    const n = Number(size);
    if (!Number.isSafeInteger(n) || n <= 0) throw new FileError(400, 'size is required');
    if (n > this.maxUploadBytes) throw new FileError(413, `File is larger than ${Math.floor(this.maxUploadBytes / 2 ** 20)} MB`);
    const id = crypto.randomBytes(12).toString('base64url');
    const clean = safeName(name);
    const rel = `${new Date().toISOString().slice(0, 10)}/${id}-${clean}`;
    fs.mkdirSync(path.dirname(path.join(this.uploadsDir, rel)), { recursive: true });
    fs.writeFileSync(path.join(this.uploadsDir, rel + '.part'), '', { mode: 0o644 });
    this.db.prepare(`INSERT INTO files (id, user_id, origin, name, mime, size, received, rel_path, width, height, duration, created_at)
                     VALUES (?, ?, 'upload', ?, ?, ?, 0, ?, ?, ?, ?, ?)`)
      .run(id, userId, clean, guessMime(clean, mimeType), n, rel, int(width), int(height), int(duration), nowSec());
    return this.status(this.row(id));
  }

  status (row) {
    return { ...fileJson(row), offset: row.received, complete: row.received === row.size };
  }

  /** Appends one chunk at `offset` (must equal what we have). Streams to disk. */
  async appendChunk (id, userId, offset, stream) {
    const row = this.owned(id, userId);
    if (row.origin !== 'upload') throw new FileError(400, 'Not an upload');
    if (row.received === row.size) throw new FileError(409, 'Upload is already complete', { offset: row.received });
    if (Number(offset) !== row.received) throw new FileError(409, 'Offset does not match', { offset: row.received });
    const part = path.join(this.uploadsDir, row.rel_path + '.part');
    let written = 0;
    let overflow = false;
    const limit = row.size - row.received;
    // Excess bytes are read and dropped (not an error mid-stream: that would cut the
    // connection before the client hears why).
    const guard = new Transform({
      transform (chunk, enc, cb) {
        const room = limit - written;
        written += chunk.length;
        if (room <= 0) { overflow = true; cb(); return; }
        if (chunk.length > room) { overflow = true; cb(null, chunk.subarray(0, room)); return; }
        cb(null, chunk);
      },
    });
    try {
      await pipeline(stream, guard, fs.createWriteStream(part, { flags: 'a' }));
    } catch (e) {
      // Keep what reached the disk intact: a resumed upload continues from the real size.
      const real = fs.statSync(part).size;
      const keep = Math.min(real, row.size);
      if (real > keep) fs.truncateSync(part, keep);
      this.db.prepare('UPDATE files SET received = ? WHERE id = ?').run(keep, id);
      if (e instanceof FileError) throw e;
      throw new FileError(400, 'Upload interrupted', { offset: keep });
    }
    const received = fs.statSync(part).size;
    this.db.prepare('UPDATE files SET received = ? WHERE id = ?').run(received, id);
    if (overflow) {
      if (received === row.size) fs.renameSync(part, path.join(this.uploadsDir, row.rel_path));
      throw new FileError(413, 'More bytes than announced', { offset: received });
    }
    if (received === row.size) {
      fs.renameSync(part, path.join(this.uploadsDir, row.rel_path));
    }
    return this.status(this.row(id));
  }

  /** Completed uploads of this account, in the given order. */
  completed (ids, userId) {
    return ids.map((id) => {
      const r = this.owned(id, userId);
      // A file the bot sent can be forwarded to another chat while it is still on disk.
      if (r.origin === 'openclaw') {
        if (!(r.size > 0) || !fs.existsSync(this.absPath(r))) throw new FileError(410, `File ${r.name} is no longer available`);
        return r;
      }
      // A managed bot file lives only in Suslik's copy (the agent has no path to it): forwarded inline only.
      if (r.origin === 'managed' || r.origin === 'copied') {
        if (!(r.received > 0 && r.received === r.size) || !fs.existsSync(this.absPath(r))) throw new FileError(409, `File ${r.name} is not downloaded yet`);
        if (r.size > 15 * 2 ** 20) throw new FileError(413, `File ${r.name} is too large to forward`);
        return r;
      }
      if (r.origin !== 'upload' || r.received !== r.size) throw new FileError(409, `File ${r.name} is not fully uploaded yet`);
      return r;
    });
  }

  /** Registers (once) a media:// URL from a transcript and returns its row, or null. */
  fromMediaUrl (url, userId, contentType) {
    const rel = mediaRel(url);
    if (!rel || !this.mediaDir) return null;
    const id = 'm' + crypto.createHash('sha256').update(rel).digest('base64url').slice(0, 22);
    let row = this.row(id);
    if (row) {
      if (row.size === 0) {
        // Registered before the file was visible (or it came back): refresh.
        try {
          const size = fs.statSync(path.join(this.mediaDir, rel)).size;
          if (size > 0) this.db.prepare('UPDATE files SET size = ?, received = ? WHERE id = ?').run(size, size, id);
          row = this.row(id);
        } catch { /* still gone */ }
      }
      return row;
    }
    let size = 0;
    try { size = fs.statSync(path.join(this.mediaDir, rel)).size; } catch { /* not visible here */ }
    const name = path.posix.basename(rel).replace(/---[0-9a-f-]{36}(?=\.[^.]+$|$)/, '');
    const mime = guessMime(name, contentType && contentType.includes('/') ? contentType : '');
    this.db.prepare(`INSERT OR IGNORE INTO files (id, user_id, origin, name, mime, size, received, rel_path, created_at)
                     VALUES (?, ?, 'openclaw', ?, ?, ?, ?, ?, ?)`).run(id, userId, name, mime, size, size, rel, nowSec());
    return this.row(id);
  }

  /**
   * A file the bot named in a reply (MEDIA: directive, delivery facts) -> {row} or {why} (a short reason, no path).
   * OpenClaw's media directory is referenced in place; a file in another root is copied here once (fromBotPath).
   * `rowKey` names the transcript row: the same row read again gets the same copy, never a re-read of the path.
   */
  botFile (url, userId, { contentType = '', rowKey = '' } = {}) {
    const media = this.fromMediaUrl(url, userId, contentType);
    if (media) return media.size > 0 ? { row: media } : { row: media, why: 'not in the media directory' };
    const agentPath = agentPathOf(url);
    if (!agentPath) return { why: /^[a-z]+:\/\//i.test(String(url)) ? 'not a local file' : 'not an absolute path' };
    return this.fromBotPath(agentPath, userId, { contentType, rowKey });
  }

  /** Copies (once per row and path) a file from a bot file root into Suslik's storage. {row} or {why}. */
  fromBotPath (agentPath, userId, { contentType = '', rowKey = '' } = {}) {
    if (userId !== this.ownerId) return { why: 'not the owner' };
    if (!this.botMediaDir) return { why: 'no bot file storage' };
    const root = this.botFileRoots.find((r) => agentPath.startsWith(r.agent + '/'));
    if (!root) return { why: 'outside the allowed directories' };
    const rel = agentPath.slice(root.agent.length + 1);
    // Hidden files and directories (.env, .git, .ssh) are never sent, whatever the bot says.
    if (!rel || rel.split('/').some((seg) => !seg || seg.startsWith('.'))) return { why: 'hidden or invalid path' };
    const id = 'w' + crypto.createHash('sha256').update(`${rowKey}|${agentPath}`).digest('base64url').slice(0, 22);
    const existing = rowKey ? this.row(id) : null;
    if (existing) return { row: existing };
    let realRoot;
    let real;
    try {
      realRoot = fs.realpathSync(root.local);
      real = fs.realpathSync(path.join(root.local, ...rel.split('/')));
    } catch (e) {
      return { why: e.code === 'ENOENT' ? 'file not found' : 'not readable' };
    }
    // A symlink may point anywhere: the file itself must be inside the root.
    if (!real.startsWith(realRoot + path.sep)) return { why: 'outside the allowed directories' };
    let fd;
    try {
      fd = fs.openSync(real, fs.constants.O_RDONLY | (fs.constants.O_NOFOLLOW || 0));
    } catch {
      return { why: 'not readable' };
    }
    const tmp = path.join(this.botMediaDir, `${id}.${process.pid}.part`);
    try {
      const st = fs.fstatSync(fd);
      if (!st.isFile()) return { why: 'not a regular file' };
      if (st.size === 0) return { why: 'empty file' };
      if (st.size > this.botFileMaxBytes) return { why: `larger than ${Math.floor(this.botFileMaxBytes / 2 ** 20)} MB` };
      // What was opened is what was checked (a path swapped for a symlink after realpath is refused here).
      try {
        const opened = fs.readlinkSync(`/proc/self/fd/${fd}`);
        if (!opened.startsWith(realRoot + path.sep)) return { why: 'outside the allowed directories' };
      } catch { /* no /proc: realpath + O_NOFOLLOW stand */ }
      const keyed = rowKey ? id : 'w' + crypto.createHash('sha256').update(`${agentPath}|${st.size}|${st.mtimeMs}`).digest('base64url').slice(0, 22);
      const again = this.row(keyed);
      if (again) return { row: again };
      fs.mkdirSync(this.botMediaDir, { recursive: true });
      const out = fs.openSync(tmp, 'w', 0o600);
      let got = 0;
      try {
        const buf = Buffer.allocUnsafe(COPY_CHUNK);
        for (;;) {
          const n = fs.readSync(fd, buf, 0, COPY_CHUNK, null);
          if (n <= 0) break;
          got += n;
          if (got > this.botFileMaxBytes) throw new Error('grew past the size cap');
          fs.writeSync(out, buf, 0, n);
        }
      } finally {
        fs.closeSync(out);
      }
      if (!got) throw new Error('empty');
      fs.renameSync(tmp, path.join(this.botMediaDir, keyed));
      const name = safeName(path.posix.basename(agentPath));
      const mime = guessMime(name, contentType && contentType.includes('/') ? contentType : '');
      this.db.prepare(`INSERT OR IGNORE INTO files (id, user_id, origin, name, mime, size, received, rel_path, created_at)
                       VALUES (?, ?, 'copied', ?, ?, ?, ?, ?, ?)`).run(keyed, userId, name, mime, got, got, agentPath, nowSec());
      return { row: this.row(keyed) };
    } catch (e) {
      fs.rmSync(tmp, { force: true });
      return { why: `copy failed (${e.code || e.message})` };
    } finally {
      fs.closeSync(fd);
    }
  }

  /**
   * Logs (once per key) a file the bot named that could not be attached, so drops are visible in the logs.
   * Only the file's name, and only for the owner: no paths, nothing of other accounts.
   */
  warnUnresolved (key, userId, url, why, where = '') {
    if (this.warned.has(key)) return;
    if (this.warned.size > 5000) this.warned.clear();
    this.warned.add(key);
    const name = userId === this.ownerId ? ` "${safeName(path.posix.basename(String(url || '').split(/[?#]/)[0]))}"` : '';
    this.log(`files: WARN bot file${name} not attached${where ? ` (${where})` : ''}: ${why}`);
  }

  /**
   * Registers (once) a file the bot attached to a reply as OpenClaw managed media, or null.
   * The bytes are fetched later (ensureLocal); the transcript's size and type are trusted until then.
   */
  fromManaged ({ url, artifactId, name, mimeType, size }, userId) {
    const ref = managedRef(url, artifactId);
    if (!ref || !this.botMediaDir || !this.fetchManaged) return null;
    const id = 'a' + crypto.createHash('sha256').update(ref.attachmentId).digest('base64url').slice(0, 22);
    const existing = this.row(id);
    if (existing) return existing;
    const n = safeName(String(name || '').trim() || 'file');
    const mime = guessMime(n, mimeType && String(mimeType).includes('/') ? String(mimeType) : '');
    const bytes = Number.isSafeInteger(Number(size)) && Number(size) > 0 ? Number(size) : 0;
    // Size unknown: 1 until fetched, so the app shows a file to download rather than "no longer available".
    this.db.prepare(`INSERT OR IGNORE INTO files (id, user_id, origin, name, mime, size, received, rel_path, created_at)
                     VALUES (?, ?, 'managed', ?, ?, ?, 0, ?, ?)`).run(id, userId, n, mime, bytes || 1, ref.path, nowSec());
    return this.row(id);
  }

  /**
   * Makes sure a managed bot file is on disk here (fetched once from OpenClaw, concurrent callers share the
   * fetch). True when the local copy is complete. Gone at OpenClaw (404/410): marked missing.
   */
  async ensureLocal (row) {
    if (!row || row.origin !== 'managed') return true;
    const abs = this.absPath(row);
    const fresh = this.row(row.id) || row;
    if (fresh.received > 0 && fresh.received === fresh.size && fs.existsSync(abs)) return true;
    if (fresh.size === 0) return false;
    if (!this.fetching.has(row.id)) {
      const job = this.fetchCopy(fresh, abs).finally(() => this.fetching.delete(row.id));
      this.fetching.set(row.id, job);
    }
    return this.fetching.get(row.id);
  }

  async fetchCopy (row, abs) {
    const r = await this.fetchManaged(row.rel_path);
    if (r.status === 404 || r.status === 410) {
      this.db.prepare('UPDATE files SET size = 0, received = 0 WHERE id = ?').run(row.id);
      this.log(`files: bot file ${row.id} is gone at OpenClaw (${r.status})`);
      return false;
    }
    if (!r.ok || !r.body) throw new FileError(502, `The bot's file could not be fetched (${r.status})`);
    fs.mkdirSync(this.botMediaDir, { recursive: true });
    const tmp = `${abs}.part`;
    let got = 0;
    const count = new Transform({ transform (chunk, _enc, cb) { got += chunk.length; cb(null, chunk); } });
    try {
      await pipeline(r.body, count, fs.createWriteStream(tmp));
    } catch (e) {
      fs.rmSync(tmp, { force: true });
      this.log?.(`files: the bot's file: ${e.message}`);
      throw new FileError(502, "The bot's file could not be fetched. Try again in a minute.");
    }
    if (!got) {
      fs.rmSync(tmp, { force: true });
      throw new FileError(502, "The bot's file came back empty");
    }
    fs.renameSync(tmp, abs);
    // The bytes are the truth (the transcript's size is OpenClaw's claim); the type stays the transcript's.
    this.db.prepare('UPDATE files SET size = ?, received = ? WHERE id = ?').run(got, got, row.id);
    return true;
  }

  /** Sends a file (or a byte range of it). */
  async send (row, req, reply) {
    if (row.origin === 'managed' && !(await this.ensureLocal(row))) throw new FileError(404, 'File is no longer available');
    const p = this.absPath(row);
    let size;
    try { size = fs.statSync(p).size; } catch { throw new FileError(404, 'File is no longer available'); }
    if (row.origin === 'upload' && row.received !== row.size) throw new FileError(409, 'Upload is not complete');
    reply.header('Accept-Ranges', 'bytes');
    reply.header('Content-Type', row.mime);
    reply.header('Content-Disposition', `inline; filename*=UTF-8''${encodeURIComponent(row.name)}`);
    reply.header('Cache-Control', 'private, max-age=31536000, immutable');
    const range = parseRange(req.headers.range, size);
    if (range === 'unsatisfiable') {
      reply.header('Content-Range', `bytes */${size}`);
      return reply.code(416).send();
    }
    if (range) {
      reply.code(206);
      reply.header('Content-Range', `bytes ${range.start}-${range.end}/${size}`);
      reply.header('Content-Length', range.end - range.start + 1);
      return reply.send(fs.createReadStream(p, { start: range.start, end: range.end }));
    }
    reply.header('Content-Length', size);
    return reply.send(fs.createReadStream(p));
  }

  readBase64 (row) {
    return fs.readFileSync(this.absPath(row)).toString('base64');
  }

  /** Deletes the uploads of an account (test accounts). */
  deleteUserFiles (userId) {
    for (const r of this.db.prepare("SELECT * FROM files WHERE user_id = ? AND origin = 'upload'").all(userId)) {
      fs.rmSync(path.join(this.uploadsDir, r.rel_path), { force: true });
      fs.rmSync(path.join(this.uploadsDir, r.rel_path + '.part'), { force: true });
    }
    for (const r of this.db.prepare("SELECT * FROM files WHERE user_id = ? AND origin IN ('avatar', 'managed', 'copied')").all(userId)) fs.rmSync(this.absPath(r), { force: true });
    this.db.prepare('DELETE FROM files WHERE user_id = ?').run(userId);
  }
}

function int (v) {
  const n = Math.round(Number(v) || 0);
  return n > 0 && n < 2 ** 31 ? n : 0;
}
