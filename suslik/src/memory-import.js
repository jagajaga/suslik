// SPDX-License-Identifier: AGPL-3.0-only

// GET /api/v1/memory-import: how far the server got reading the owner's history (Telegram, WhatsApp, mail) into the
// memory graph, what is left, how long and how much more it takes at the owner's cap, and whether that cap pauses it
// now. The host writes the answer (scripts/memory_import.py, every 15 minutes and after each feeder pass) to
// status.json in SUSLIK_MEMORY_IMPORT_DIR; this only serves it, fixing up a pause that has run out since.
import fs from 'node:fs';
import path from 'node:path';

const STATES = new Set(['waiting', 'importing', 'paused', 'done', 'off']);

/** What the apps get before anything was counted, or on a server that does not import: nothing to show. */
export const NOTHING = Object.freeze({
  state: 'waiting', ai: null, cap: null, sources: [], episodes: { total: 0, done: 0, left: 0 },
  estimate: { seconds: null, usd: null }, spent: null, paused_until: null, paused_reason: null, updated: null,
});

const num = (v) => (typeof v === 'number' && Number.isFinite(v) ? v : null);
const count = (v) => (Number.isInteger(v) && v >= 0 ? v : 0);

/** The status file's JSON, checked field by field (anything odd is dropped), as of `nowS` (unix seconds). */
export function memoryImportView (raw, nowS) {
  if (!raw || typeof raw !== 'object' || !STATES.has(raw.state)) return { ...NOTHING };
  const sources = Array.isArray(raw.sources)
    ? raw.sources.filter((s) => s && typeof s.id === 'string' && /^[a-z]{1,20}$/.test(s.id))
      .map((s) => ({ id: s.id, total: count(s.total), done: Math.min(count(s.done), count(s.total)) }))
    : [];
  const e = raw.episodes || {};
  const cap = raw.cap && typeof raw.cap === 'object'
    ? (num(raw.cap.share) !== null ? { share: raw.cap.share }
      : num(raw.cap.usd) !== null && (raw.cap.period === 'day' || raw.cap.period === 'month') ? { usd: raw.cap.usd, period: raw.cap.period } : null)
    : null;
  const spent = raw.spent && typeof raw.spent === 'object'
    ? (num(raw.spent.share) !== null ? { share: raw.spent.share }
      : num(raw.spent.usd) !== null ? { usd: raw.spent.usd, period: raw.spent.period === 'month' ? 'month' : 'day' } : null)
    : null;
  const out = {
    state: raw.state,
    ai: raw.ai === 'api-key' || raw.ai === 'subscription' ? raw.ai : null,
    cap,
    sources,
    episodes: { total: count(e.total), done: count(e.done), left: count(e.left) },
    estimate: { seconds: num(raw.estimate?.seconds), usd: num(raw.estimate?.usd) },
    spent,
    paused_until: num(raw.paused_until),
    paused_reason: ['cap', 'monthly-limit', 'subscription'].includes(raw.paused_reason) ? raw.paused_reason : null,
    updated: num(raw.updated),
  };
  // A pause whose time has come is over: the feeders go on at that run, before the host writes the file again.
  if (out.state === 'paused' && (out.paused_until === null || out.paused_until <= nowS)) out.state = 'importing';
  if (out.state !== 'paused') { out.paused_until = null; out.paused_reason = null; }
  return out;
}

export class MemoryImport {
  constructor ({ dir, clock = Date.now }) {
    this.file = dir ? path.join(dir, 'status.json') : null;
    this.clock = clock;
  }

  view () {
    let raw = null;
    if (this.file) {
      try { raw = JSON.parse(fs.readFileSync(this.file, 'utf8')); } catch { raw = null; }
    }
    return memoryImportView(raw, Math.floor(this.clock() / 1000));
  }
}

/** Inside the signed-in scope; the owner's only (it is about his data and his money). */
export function registerMemoryImport (api, memoryImport) {
  api.get('/api/v1/memory-import', async (req, reply) => {
    reply.header('cache-control', 'no-store');
    if (req.device.user_id !== 1) return reply.code(403).send({ error: 'The memory import is only shown to the owner' });
    return memoryImport.view();
  });
}
