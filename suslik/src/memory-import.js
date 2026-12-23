// SPDX-License-Identifier: AGPL-3.0-only

// GET /api/v1/memory-import: how far the server got reading the owner's history (Telegram, WhatsApp, mail) into the
// memory graph, what is left, how long and how much more it takes at the owner's cap, and whether that cap pauses it
// now. The host writes the answer (scripts/memory_import.py, every 15 minutes and after each feeder pass) to
// status.json in SUSLIK_MEMORY_IMPORT_DIR. A cap saved between counts takes effect on the next read.
import fs from 'node:fs';
import path from 'node:path';

const STATES = new Set(['waiting', 'importing', 'paused', 'stalled', 'done', 'off']);

/** What the apps get before anything was counted, or on a server that does not import: nothing to show. */
export const NOTHING = Object.freeze({
  state: 'waiting', ai: null, cap: null, sources: [], episodes: { total: 0, done: 0, left: 0 },
  estimate: { seconds: null, usd: null }, spent: null, paused_until: null, paused_reason: null, stalled_since: null,
  last_episode_at: null, next_run: null, continuous: false, live: null, updated: null, problem: null,
});

/** Why there is nothing to show (`problem`, null when the counts are real): this server does not import
 *  (`not_set_up`), the host has not counted yet (`not_counted_yet`), or its answer cannot be read (`unreadable`). */
export const PROBLEMS = Object.freeze(['not_set_up', 'not_counted_yet', 'unreadable']);

const num = (v) => (typeof v === 'number' && Number.isFinite(v) ? v : null);
const count = (v) => (Number.isInteger(v) && v >= 0 ? v : 0);
const DAY = /^\d{4}-\d{2}-\d{2}$/;

/** What the feeders send right now (memory_import.py live): counts and days only, per source. */
function liveView (raw) {
  if (!raw || typeof raw !== 'object') return null;
  const sending = Array.isArray(raw.sending)
    ? raw.sending.filter((e) => e && typeof e.source === 'string' && /^[a-z]{1,20}$/.test(e.source))
      .map((e) => ({ source: e.source, passes: count(e.passes), episodes: count(e.episodes), day: DAY.test(e.day) ? e.day : null }))
    : [];
  const ph = raw.per_hour || {};
  return {
    sending,
    last_episode_at: num(raw.last_episode_at),
    per_hour: { last_hour: count(ph.last_hour), last_day: num(ph.last_day) ?? 0 },
    updated: num(raw.updated),
  };
}

/** The status file's JSON, checked field by field (anything odd is dropped), as of `nowS` (unix seconds). */
export function memoryImportView (raw, nowS, problem = null) {
  if (!raw || typeof raw !== 'object' || !STATES.has(raw.state)) return { ...NOTHING, problem: problem || 'unreadable' };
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
    // stalled: work is left, nothing pauses it, and nothing went in for a day; the apps say "stalled since", not a time
    stalled_since: raw.state === 'stalled' ? num(raw.stalled_since) : null,
    last_episode_at: num(raw.last_episode_at),
    // continuous: a feeder goes on round after round while it has a backlog (next_run is null then)
    next_run: raw.continuous === true ? null : num(raw.next_run),
    continuous: raw.continuous === true && raw.state !== 'done' && raw.state !== 'off',
    live: liveView(raw.live),
    updated: num(raw.updated),
    problem: null,
  };
  // A pause whose time has come is over: the feeders go on at that run, before the host writes the file again.
  if (out.state === 'paused' && (out.paused_until === null || out.paused_until <= nowS)) out.state = 'importing';
  if (out.state !== 'paused') { out.paused_until = null; out.paused_reason = null; }
  return out;
}

// The cap he can set in the apps (Memory ▸ Your cap): the setup page's shares of a subscription's week, any share
// from 1 to 99 %, or whole dollars a day or a month (memory_import.py CAP_RE).
export const CAP_SHARES = [0.1, 0.2, 0.35, 0.5];
const DEFAULT_CAP = { 'api-key': { usd: 5, period: 'day' }, subscription: { share: 0.2 } };
export const CAP_PERIODS = ['day', 'month'];
const CAP_TEXT = /^(?:([1-9][0-9]{0,5})\/(day|month)|([1-9][0-9]?)%)$/;

export class CapError extends Error {
  constructor (status, message) { super(message); this.status = status; }
}

/** "35%" -> {share: 0.35}; "5/day" -> {usd: 5, period: "day"}; else null. */
export function parseCap (text) {
  const m = CAP_TEXT.exec(String(text ?? '').trim());
  if (!m) return null;
  return m[3] ? { share: Number(m[3]) / 100 } : { usd: Number(m[1]), period: m[2] };
}

export class MemoryImport {
  /**
   * capFile: the owner's cap (owner-cap.json next to the feeders' subscription-cap state), which memory_import.py and
   * graphiti-feeder/subscription_cap.py read at their next check; '' = he cannot set it here (501). ai: the AI the
   * import runs on when the status does not say ('api-key' | 'subscription' | '').
   */
  constructor ({ dir, capFile = '', ai = '', clock = Date.now }) {
    this.file = dir ? path.join(dir, 'status.json') : null;
    this.capFile = capFile;
    this.ai = ai;
    this.clock = clock;
  }

  ownerCap () {
    if (!this.capFile) return null;
    try { return parseCap(JSON.parse(fs.readFileSync(this.capFile, 'utf8')).cap); } catch { return null; }
  }

  effectiveCap (v) {
    const owner = this.ownerCap();
    const mode = v.ai || (this.ai === 'subscription' || this.ai === 'api-key' ? this.ai : (owner && 'share' in owner ? 'subscription' : 'api-key'));
    const fits = (c) => c && (mode === 'subscription' ? 'share' in c : 'usd' in c);
    if (fits(owner)) return { mode, cap: owner, source: 'owner' };
    if (fits(v.cap)) return { mode, cap: v.cap, source: 'setup' };
    return { mode, cap: DEFAULT_CAP[mode], source: 'default' };
  }

  capView () {
    if (!this.capFile) throw new CapError(501, 'The cap cannot be changed from the app on this server');
    const v = this.snapshot();
    const { mode, cap, source } = this.effectiveCap(v);
    return {
      mode, cap, source,
      choices: mode === 'subscription' ? { shares: CAP_SHARES, min: 0.01, max: 0.99 } : { periods: CAP_PERIODS, min: 1, max: 999999 },
      // the estimate at the cap the host last counted with: the apps scale it to a new cap as he changes it
      estimate: { ...v.estimate, cap: v.cap },
      episodesLeft: v.episodes.left,
    };
  }

  /** body: {share} (0.01–0.99) on a subscription, {usd, period} (whole dollars, day | month) on an API key. */
  setCap (body, by = '') {
    const now = this.capView();
    const b = body && typeof body === 'object' ? body : {};
    let text;
    if (now.mode === 'subscription') {
      const pct = Math.round(Number(b.share) * 100);
      if (!Number.isFinite(Number(b.share)) || pct < 1 || pct > 99 || Math.abs(Number(b.share) * 100 - pct) > 1e-6) {
        throw new CapError(400, 'A share of the week is 1 to 99 %, in whole percent');
      }
      text = `${pct}%`;
    } else {
      if (!Number.isInteger(b.usd) || b.usd < 1 || b.usd > 999999 || !CAP_PERIODS.includes(b.period)) {
        throw new CapError(400, 'A cap is whole dollars (1 to 999999) a day or a month');
      }
      text = `${b.usd}/${b.period}`;
    }
    const tmp = `${this.capFile}.tmp`;
    fs.writeFileSync(tmp, JSON.stringify({ cap: text, at: Math.floor(this.clock() / 1000), by: String(by).slice(0, 80) }) + '\n', { mode: 0o644 });
    fs.renameSync(tmp, this.capFile);
    return this.capView();
  }

  snapshot () {
    let raw = null;
    let problem = this.file ? null : 'not_set_up';
    if (this.file) {
      try { raw = JSON.parse(fs.readFileSync(this.file, 'utf8')); } catch (e) { problem = e?.code === 'ENOENT' ? 'not_counted_yet' : 'unreadable'; }
    }
    return memoryImportView(raw, Math.floor(this.clock() / 1000), problem);
  }

  view () {
    const v = this.snapshot();
    const { cap, source } = this.effectiveCap(v);
    if (source !== 'owner' || v.problem) return v;
    const old = v.cap;
    if (cap.share === old?.share && cap.usd === old?.usd && cap.period === old?.period) return v;

    // The host will recompute duration and spend at the next count. Keep the
    // old estimate paired with its original cap only on the settings page.
    v.cap = cap;
    if (v.episodes.left) v.estimate.seconds = null;
    if (v.spent?.period !== cap.period) v.spent = null;
    // A provider hold or independent monthly limit can survive a cap change.
    // Wait for the worker to confirm progress before reporting a restart.
    const shareFreed = v.paused_reason === 'subscription' && v.spent?.share >= old?.share && v.spent.share < cap.share;
    const dollarsFreed = v.paused_reason === 'cap' && (old?.period !== cap.period || cap.usd > v.spent?.usd);
    if (shareFreed || dollarsFreed) {
      v.state = 'waiting';
      v.paused_reason = v.paused_until = v.next_run = null;
    }
    return v;
  }
}

/** Inside the signed-in scope; the owner's only (it is about his data and his money). */
export function registerMemoryImport (api, memoryImport) {
  api.get('/api/v1/memory-import', async (req, reply) => {
    reply.header('cache-control', 'no-store');
    if (req.device.user_id !== 1) return reply.code(403).send({ error: 'The memory import is only shown to the owner' });
    return memoryImport.view();
  });
  const cap = (fn) => async (req, reply) => {
    reply.header('cache-control', 'no-store');
    if (req.device.user_id !== 1) return reply.code(403).send({ error: 'Only the owner can see or change the cap' });
    try {
      return await fn(req);
    } catch (e) {
      if (e instanceof CapError) return reply.code(e.status).send({ error: e.message });
      throw e;
    }
  };
  api.get('/api/v1/memory-import/cap', cap(() => memoryImport.capView()));
  api.put('/api/v1/memory-import/cap', { bodyLimit: 1024 }, cap((req) => memoryImport.setCap(req.body, `app:${req.device.name || req.device.id}`)));
}
