// SPDX-License-Identifier: AGPL-3.0-only

// The assistant's workspace documents in the note viewer, read-only (owner only, like Notes).
// The bot writes reports into its OpenClaw workspace and links them as suslik://workspace/<path in the workspace>.
// It also wrote vault-note links at them by traversal (suslik://note/../../../home/node/.openclaw/workspace/x.md,
// seen in a real chat): such a path is resolved as the agent sees it, and served only when it lands in the workspace or the
// vault and the file's real path (symlinks followed) is inside that directory. Everything else stays refused.
// Markdown and other text render in the viewer; any other file is offered as a download.

import fs from 'node:fs';
import path from 'node:path';
import { NotesError, parseFrontmatter, wikiLinks } from './notes.js';
import { guessMime } from './files.js';

const MAX_TEXT_BYTES = 1024 * 1024; // larger text is a download, like a binary file
const MARKDOWN_EXT = new Set(['.md', '.markdown']);
const TEXT_EXT = new Set(['.txt', '.text', '.log', '.csv', '.tsv', '.json', '.jsonl', '.ndjson', '.yaml', '.yml', '.toml', '.ini',
  '.cfg', '.conf', '.xml', '.html', '.htm', '.css', '.py', '.js', '.mjs', '.cjs', '.ts', '.tsx', '.jsx', '.sh', '.bash', '.zsh',
  '.sql', '.swift', '.kt', '.kts', '.java', '.go', '.rs', '.rb', '.php', '.c', '.h', '.cc', '.cpp', '.hpp', '.diff', '.patch',
  '.srt', '.vtt', '.ics', '.vcf', '.tex', '.rst', '.org', '.gradle', '.properties', '']);
const LANG = { '.json': 'json', '.jsonl': 'json', '.ndjson': 'json', '.yaml': 'yaml', '.yml': 'yaml', '.toml': 'toml', '.xml': 'xml',
  '.html': 'html', '.htm': 'html', '.css': 'css', '.py': 'python', '.js': 'javascript', '.mjs': 'javascript', '.cjs': 'javascript',
  '.ts': 'typescript', '.tsx': 'tsx', '.jsx': 'jsx', '.sh': 'bash', '.bash': 'bash', '.zsh': 'bash', '.sql': 'sql', '.swift': 'swift',
  '.kt': 'kotlin', '.kts': 'kotlin', '.java': 'java', '.go': 'go', '.rs': 'rust', '.rb': 'ruby', '.php': 'php', '.c': 'c', '.h': 'c',
  '.cc': 'cpp', '.cpp': 'cpp', '.hpp': 'cpp', '.diff': 'diff', '.patch': 'diff', '.csv': 'csv', '.tsv': 'tsv' };

const bad = () => new NotesError(400, 'bad note path', 'bad_path');
const gone = () => new NotesError(404, "This file is no longer in the assistant's workspace.", 'file_gone');

/** "a/b/c" with no empty, ".", ".." or hidden (".env", ".git") segment. */
function cleanRel (p) {
  return !!p && p.split('/').every((s) => s && !s.startsWith('.'));
}

/** Absolute agent path -> {where, rel} when it is inside the workspace or the vault, else null. */
function within (abs, roots) {
  for (const [where, dir] of roots) {
    if (dir && abs.startsWith(dir + '/')) return { where, rel: abs.slice(dir.length + 1) };
  }
  return null;
}

export class Workspace {
  /**
   * root: the workspace mounted here (read-only); agentDir: the same directory as the bot sees it;
   * agentVaultDir: the vault as the bot sees it (its own links are written relative to that).
   */
  constructor ({ root, agentDir = '/home/node/.openclaw/workspace', agentVaultDir = '/vault', vault = null, maxBytes = 64 * 2 ** 20 }) {
    this.root = path.resolve(root);
    this.agentDir = path.posix.normalize(agentDir).replace(/\/+$/, '');
    this.agentVaultDir = agentVaultDir ? path.posix.normalize(agentVaultDir).replace(/\/+$/, '') : '';
    this.vault = vault;
    this.maxBytes = maxBytes;
  }

  /**
   * Where a link's path points: {where: 'workspace' | 'vault', rel}. `from` is what the link claimed to be
   * ('vault' for suslik://note/, 'workspace' for suslik://workspace/): a plain relative path stays there.
   * Paths with "..", absolute agent paths and "../../home/node/.openclaw/workspace/..." (the bot counting
   * the "../" wrong) are resolved as the agent would and kept only when they land in the workspace or vault.
   */
  locate (raw, from = 'workspace') {
    const s = String(raw ?? '').replace(/\\/g, '/').trim();
    if (!s || s.includes('\0')) throw bad();
    const roots = [['workspace', this.agentDir], ['vault', this.agentVaultDir]];
    const base = from === 'vault' ? this.agentVaultDir : this.agentDir;
    let hit = null;
    if (s.startsWith('/')) {
      hit = within(path.posix.normalize(s), roots);
    } else if (!s.split('/').some((x) => x === '..' || x === '.')) {
      // A plain relative path: where the link said, unless it is the agent's own absolute path without the "/".
      hit = within('/' + s, [['workspace', this.agentDir]]) ?? { where: from, rel: s };
    } else {
      hit = (base && within(path.posix.resolve(base, s), roots)) || within(path.posix.resolve('/', s.replace(/^(\.\.?\/)+/, '')), roots);
    }
    if (!hit || !cleanRel(hit.rel)) throw bad();
    return hit;
  }

  /**
   * Opens a workspace file read-only after checking its real path is inside the workspace.
   * -> {fd, name, rel, size, mtimeMs}; the caller closes fd.
   */
  open (rel) {
    if (!cleanRel(rel)) throw bad();
    let realRoot;
    let real;
    try {
      realRoot = fs.realpathSync(this.root);
      real = fs.realpathSync(path.join(this.root, ...rel.split('/')));
    } catch (e) {
      if (e.code === 'ENOENT' || e.code === 'ENOTDIR') throw gone();
      throw new NotesError(404, 'This file cannot be read.', 'unreadable');
    }
    // A symlink may point anywhere: the file itself must be inside the workspace.
    if (!real.startsWith(realRoot + path.sep)) throw bad();
    let fd;
    try {
      fd = fs.openSync(real, fs.constants.O_RDONLY | (fs.constants.O_NOFOLLOW || 0));
    } catch (e) {
      if (e.code === 'ENOENT') throw gone();
      throw new NotesError(404, 'This file cannot be read.', 'unreadable');
    }
    try {
      // What was opened is what was checked (a path swapped for a symlink after realpath is refused here).
      try {
        const opened = fs.readlinkSync(`/proc/self/fd/${fd}`);
        if (!opened.startsWith(realRoot + path.sep)) throw bad();
      } catch (e) { if (e instanceof NotesError) throw e; /* no /proc: realpath + O_NOFOLLOW stand */ }
      const st = fs.fstatSync(fd);
      if (!st.isFile()) throw bad();
      return { fd, name: path.posix.basename(rel), rel, size: st.size, mtimeMs: st.mtimeMs };
    } catch (e) {
      fs.closeSync(fd);
      throw e;
    }
  }

  /** A workspace document in the shape of a vault note (+ source, kind, name, size, contentType). */
  doc (rel) {
    const f = this.open(rel);
    const ext = path.posix.extname(f.name).toLowerCase();
    const isMd = MARKDOWN_EXT.has(ext);
    let text = null;
    try {
      if ((isMd || TEXT_EXT.has(ext)) && f.size <= MAX_TEXT_BYTES) {
        const buf = Buffer.alloc(f.size);
        let got = 0;
        while (got < f.size) {
          const n = fs.readSync(f.fd, buf, got, f.size - got, got);
          if (n <= 0) break;
          got += n;
        }
        const bytes = buf.subarray(0, got);
        if (!bytes.subarray(0, 8192).includes(0)) {
          try { text = new TextDecoder('utf-8', { fatal: true }).decode(bytes); } catch { text = null; }
        }
      }
    } finally { fs.closeSync(f.fd); }
    const kind = text === null ? 'file' : isMd ? 'markdown' : 'text';
    let markdown = '';
    let links = {};
    if (kind === 'markdown') {
      markdown = parseFrontmatter(text.replace(/^﻿/, '')).body;
      for (const l of wikiLinks(markdown)) {
        if (l.embed || links[l.target] !== undefined) continue;
        links[l.target] = this.vault ? this.vault.resolve(l.target) : null;
      }
    } else if (kind === 'text') {
      markdown = fenced(text.replace(/^﻿/, ''), LANG[ext] || '');
    }
    return {
      source: 'workspace',
      path: f.rel,
      name: f.name,
      title: isMd ? f.name.slice(0, -ext.length) : f.name,
      kind,
      markdown,
      mtime: Math.floor(f.mtimeMs / 1000),
      size: f.size,
      contentType: kind === 'markdown' ? 'text/markdown; charset=utf-8' : kind === 'text' ? 'text/plain; charset=utf-8' : guessMime(f.name),
      links,
      backlinks: [], personId: null, meetingId: null, date: null, aliases: [],
    };
  }

  /** Sends a workspace file as a download (never rendered by a browser on this origin). */
  send (rel, reply) {
    const f = this.open(rel);
    if (f.size > this.maxBytes) {
      fs.closeSync(f.fd);
      throw new NotesError(413, `This file is larger than ${Math.floor(this.maxBytes / 2 ** 20)} MB.`, 'too_large');
    }
    const mime = guessMime(f.name);
    reply.header('Content-Type', mime.startsWith('text/') ? `${mime}; charset=utf-8` : mime);
    reply.header('Content-Disposition', `attachment; filename*=UTF-8''${encodeURIComponent(f.name)}`);
    reply.header('Content-Length', f.size);
    reply.header('X-Content-Type-Options', 'nosniff');
    reply.header('Content-Security-Policy', "default-src 'none'; sandbox");
    reply.header('Cache-Control', 'private, no-store');
    return reply.send(fs.createReadStream(null, { fd: f.fd, autoClose: true }));
  }
}

/** Text in one fenced code block whose fence is longer than any backtick run inside it. */
export function fenced (text, lang = '') {
  const longest = Math.max(0, ...[...text.matchAll(/`+/g)].map((m) => m[0].length));
  const fence = '`'.repeat(Math.max(3, longest + 1));
  return `${fence}${lang}\n${text}${text.endsWith('\n') ? '' : '\n'}${fence}\n`;
}
