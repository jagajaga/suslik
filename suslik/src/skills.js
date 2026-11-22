// SPDX-License-Identifier: AGPL-3.0-only

// The assistant's learned skills (OpenClaw's skill workshop), read-only: the owner taps a skill named in a
// "💾 Learned: updated `name`" notice and sees that skill and what the change did to it.
//
// On disk (the bot's agent folder, mounted at /oc-agent):
//   workshop-skills/<name>/SKILL.md                       the skill now (absent once archived)
//   workshop-skills/.archive/<name>/<UTC stamp>-<op>/SKILL.md   the skill just before each change
// One review run edits a skill in a burst of patches a few milliseconds apart; a notice announces the
// whole burst. So the change a notice means = the snapshot before the burst → the next snapshot after it
// (or the skill now).

import fs from 'node:fs';
import path from 'node:path';
import { parseFrontmatter } from './notes.js';

export class SkillError extends Error {
  constructor (status, message) { super(message); this.status = status; }
}

const NAME = /^[a-z0-9][a-z0-9._-]{0,99}$/;
const STAMP = /^(\d{4})(\d{2})(\d{2})T(\d{2})(\d{2})(\d{2})(\d{3})Z(?:-([a-z_]+))?$/;
const BURST_MS = 2 * 60 * 1000; // snapshots closer than this belong to one review run
const MAX_BYTES = 512 * 1024;
const MAX_DIFF_CELLS = 4_000_000; // lines(before) x lines(after); larger → whole-text diff is skipped

/** The UTC time in an archive folder name ("20261115T005920495Z-patch"), ms; null when it isn't one. */
export function stampMs (dir) {
  const m = STAMP.exec(dir);
  if (!m) return null;
  return Date.UTC(+m[1], +m[2] - 1, +m[3], +m[4], +m[5], +m[6], +m[7]);
}

/** Line diff (LCS): [{op: ' ' | '+' | '-', text}]. */
export function lineDiff (before, after) {
  const a = before === '' ? [] : before.split('\n');
  const b = after === '' ? [] : after.split('\n');
  if (a.length * b.length > MAX_DIFF_CELLS) return null;
  const n = a.length; const m = b.length;
  const L = Array.from({ length: n + 1 }, () => new Uint32Array(m + 1));
  for (let i = n - 1; i >= 0; i--) for (let j = m - 1; j >= 0; j--) L[i][j] = a[i] === b[j] ? L[i + 1][j + 1] + 1 : Math.max(L[i + 1][j], L[i][j + 1]);
  const out = [];
  let i = 0; let j = 0;
  while (i < n && j < m) {
    if (a[i] === b[j]) { out.push({ op: ' ', text: a[i] }); i++; j++; } else if (L[i + 1][j] >= L[i][j + 1]) out.push({ op: '-', text: a[i++] });
    else out.push({ op: '+', text: b[j++] });
  }
  while (i < n) out.push({ op: '-', text: a[i++] });
  while (j < m) out.push({ op: '+', text: b[j++] });
  return out;
}

export class Skills {
  /** @param {{root: string}} opts root = the workshop-skills folder */
  constructor ({ root }) { this.root = path.resolve(root); }

  read (file) {
    try {
      const st = fs.statSync(file);
      if (!st.isFile() || st.size > MAX_BYTES) return null;
      return { text: fs.readFileSync(file, 'utf8'), mtime: st.mtimeMs };
    } catch { return null; }
  }

  /** [{at, op, text}] oldest first: the skill before each change. */
  snapshots (name) {
    const dir = path.join(this.root, '.archive', name);
    let entries = [];
    try { entries = fs.readdirSync(dir, { withFileTypes: true }); } catch { return []; }
    const out = [];
    for (const e of entries) {
      const at = e.isDirectory() ? stampMs(e.name) : null;
      if (at == null) continue;
      const f = this.read(path.join(dir, e.name, 'SKILL.md'));
      if (f) out.push({ at, op: STAMP.exec(e.name)[8] || '', text: f.text });
    }
    return out.sort((x, y) => x.at - y.at);
  }

  /** The skill and the change a notice posted at `atMs` announced (the latest change when absent). */
  get (name, { atMs = null } = {}) {
    name = String(name || '');
    if (!NAME.test(name)) throw new SkillError(400, 'not a skill name');
    const now = this.read(path.join(this.root, name, 'SKILL.md'));
    const snaps = this.snapshots(name);
    if (!now && !snaps.length) throw new SkillError(404, `No skill called ${name}`);

    // Bursts of snapshots: [{start, end, first index}].
    const bursts = [];
    snaps.forEach((s, i) => {
      const last = bursts[bursts.length - 1];
      if (last && s.at - last.end <= BURST_MS) last.end = s.at; else bursts.push({ start: s.at, end: s.at, i });
    });
    let burst = bursts[bursts.length - 1] || null;
    if (atMs != null && Number.isFinite(atMs)) {
      const before = bursts.filter((b) => b.start <= atMs);
      burst = before.length ? before[before.length - 1] : null;
    }

    let change = null;
    if (burst) {
      const from = snaps[burst.i];
      const next = snaps.find((s) => s.at > burst.end);
      const to = next ? next.text : (now ? now.text : '');
      const archived = !next && !now;
      change = { at: burst.end, before: from.text, after: to, archived, diff: archived ? null : lineDiff(from.text, to) };
    } else if (now && atMs != null && !snaps.length) {
      // A skill created and never edited: the whole thing is new.
      change = { at: now.mtime, before: '', after: now.text, archived: false, created: true, diff: lineDiff('', now.text) };
    }

    const current = now ? now.text : snaps[snaps.length - 1].text;
    const { fm, body } = parseFrontmatter(current);
    const res = {
      name,
      title: typeof fm.name === 'string' && fm.name ? fm.name : name,
      description: typeof fm.description === 'string' ? fm.description : '',
      markdown: body,
      archived: !now,
      updatedAt: Math.round(now ? now.mtime : snaps[snaps.length - 1].at),
      versions: snaps.length + (now ? 1 : 0),
      change: null,
    };
    if (change) {
      const diff = change.diff ? trimContext(change.diff, 3) : null;
      res.change = {
        at: Math.round(change.at),
        created: !!change.created,
        archived: change.archived,
        added: change.diff ? change.diff.filter((d) => d.op === '+').length : 0,
        removed: change.diff ? change.diff.filter((d) => d.op === '-').length : 0,
        diff,
      };
    }
    return res;
  }
}

/** Keeps `ctx` unchanged lines around each change; a run of more becomes {op: '…', skipped: n}. */
export function trimContext (diff, ctx) {
  const keep = diff.map(() => false);
  diff.forEach((d, i) => {
    if (d.op === ' ') return;
    for (let k = Math.max(0, i - ctx); k <= Math.min(diff.length - 1, i + ctx); k++) keep[k] = true;
  });
  const out = [];
  let skipped = 0;
  diff.forEach((d, i) => {
    if (keep[i]) {
      if (skipped) { out.push({ op: '…', skipped }); skipped = 0; }
      out.push(d);
    } else skipped++;
  });
  if (skipped) out.push({ op: '…', skipped });
  return out;
}
