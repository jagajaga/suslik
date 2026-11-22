// SPDX-License-Identifier: AGPL-3.0-only

// Shared plumbing for the paid model calls (chat naming, avatar pictures): a persistent
// per-day budget, JSON over fetch with a timeout, and a one-at-a-time work queue.

export const USAGE_SCHEMA = `
CREATE TABLE IF NOT EXISTS ai_usage (
  day TEXT NOT NULL,            -- UTC date, YYYY-MM-DD
  kind TEXT NOT NULL,           -- naming | avatar
  calls INTEGER NOT NULL DEFAULT 0,
  cost_usd REAL NOT NULL DEFAULT 0,
  PRIMARY KEY (day, kind)
);
`;

export class AiError extends Error {
  constructor (message, { status = 0, retryable = false } = {}) {
    super(message);
    this.status = status;
    this.retryable = retryable;
  }
}

/** Calls per UTC day, kept in SQLite so a restart loop cannot spend the budget again. */
export class Budget {
  constructor (db, kind, perDay, now = () => Date.now()) {
    this.db = db;
    this.kind = kind;
    this.perDay = perDay;
    this.now = now;
    db.exec(USAGE_SCHEMA);
  }

  day () { return new Date(this.now()).toISOString().slice(0, 10); }

  used () {
    return this.db.prepare('SELECT calls FROM ai_usage WHERE day = ? AND kind = ?').get(this.day(), this.kind)?.calls ?? 0;
  }

  available () { return this.used() < this.perDay; }

  /** Counts one call (made before the request: a failed paid call still counts). */
  take () {
    if (!this.available()) return false;
    this.db.prepare(`INSERT INTO ai_usage (day, kind, calls) VALUES (?, ?, 1)
                     ON CONFLICT (day, kind) DO UPDATE SET calls = calls + 1`).run(this.day(), this.kind);
    return true;
  }

  addCost (usd) {
    if (!(usd > 0)) return;
    this.db.prepare('UPDATE ai_usage SET cost_usd = cost_usd + ? WHERE day = ? AND kind = ?').run(usd, this.day(), this.kind);
  }
}

/** POST JSON, parse JSON. Errors carry the HTTP status; the body is never logged (may echo input). */
export async function postJson (fetchImpl, url, headers, body, timeoutMs = 60_000) {
  let res;
  try {
    res = await fetchImpl(url, {
      method: 'POST',
      headers: { 'content-type': 'application/json', ...headers },
      body: JSON.stringify(body),
      signal: AbortSignal.timeout(timeoutMs),
    });
  } catch (e) {
    throw new AiError(`network: ${e.name === 'TimeoutError' ? 'timeout' : e.message}`, { retryable: true });
  }
  const text = await res.text();
  let json = null;
  try { json = JSON.parse(text); } catch { /* not JSON */ }
  if (!res.ok) {
    const msg = json?.error?.message || json?.error?.type || `HTTP ${res.status}`;
    throw new AiError(`HTTP ${res.status}: ${String(msg).slice(0, 200)}`, { status: res.status, retryable: res.status === 429 || res.status >= 500 });
  }
  if (!json) throw new AiError('response is not JSON');
  return json;
}

/**
 * An Anthropic Messages call with stream: true, read to the end: { content: [{ type: 'text', text }], usage, stop_reason }.
 * A long answer (adaptive thinking first, then a long JSON) takes minutes; without streaming no header arrives until it
 * is done, and Node's fetch gives up after 5 minutes without headers ("fetch failed"). Streamed, headers come at once.
 */
export async function postAnthropicStream (fetchImpl, url, headers, body, timeoutMs = 600_000) {
  let res;
  try {
    res = await fetchImpl(url, {
      method: 'POST',
      headers: { 'content-type': 'application/json', ...headers },
      body: JSON.stringify({ ...body, stream: true }),
      signal: AbortSignal.timeout(timeoutMs),
    });
  } catch (e) {
    throw new AiError(`network: ${e.name === 'TimeoutError' ? 'timeout' : e.message}`, { retryable: true });
  }
  if (!res.ok) {
    const text = await res.text();
    let json = null;
    try { json = JSON.parse(text); } catch { /* not JSON */ }
    const msg = json?.error?.message || json?.error?.type || `HTTP ${res.status}`;
    throw new AiError(`HTTP ${res.status}: ${String(msg).slice(0, 200)}`, { status: res.status, retryable: res.status === 429 || res.status >= 500 });
  }
  const texts = []; let usage = {}; let stop = null; let done = false;
  const onEvent = (j) => {
    if (j.type === 'message_start') usage = { ...j.message?.usage };
    else if (j.type === 'content_block_start' && j.content_block?.type === 'text') texts[j.index] = j.content_block.text || '';
    else if (j.type === 'content_block_delta' && j.delta?.type === 'text_delta') texts[j.index] = (texts[j.index] || '') + j.delta.text;
    else if (j.type === 'message_delta') { usage = { ...usage, ...j.usage }; stop = j.delta?.stop_reason ?? stop; }
    else if (j.type === 'message_stop') done = true;
    else if (j.type === 'error') throw new AiError(`stream: ${j.error?.message || j.error?.type || 'error'}`, { retryable: j.error?.type === 'overloaded_error' });
  };
  const dec = new TextDecoder(); let buf = '';
  const handle = (ev) => {
    const data = ev.split('\n').filter((l) => l.startsWith('data:')).map((l) => l.slice(5).trimStart()).join('\n');
    if (!data) return;
    let j; try { j = JSON.parse(data); } catch { throw new AiError('stream: bad event'); }
    onEvent(j);
  };
  const flush = (all) => {
    let i;
    while ((i = buf.indexOf('\n\n')) >= 0) { handle(buf.slice(0, i)); buf = buf.slice(i + 2); }
    if (all && buf.trim()) { handle(buf); buf = ''; }
  };
  try {
    for await (const chunk of res.body) { buf = (buf + dec.decode(chunk, { stream: true })).replace(/\r\n/g, '\n'); flush(false); }
  } catch (e) {
    if (e instanceof AiError) throw e;
    throw new AiError(`network: ${e.name === 'TimeoutError' ? 'timeout' : e.message}`, { retryable: true });
  }
  flush(true);
  if (!done) throw new AiError('stream: cut off before the end', { retryable: true });
  return { content: texts.filter((t) => t != null).map((text) => ({ type: 'text', text })), usage, stop_reason: stop };
}

/** Runs jobs for distinct keys one at a time; a key already waiting is not queued twice. */
export class SerialQueue {
  constructor (worker, log = () => {}) {
    this.worker = worker;
    this.log = log;
    this.pending = new Map(); // key -> args
    this.running = null;
    this.idle = Promise.resolve();
  }

  has (key) { return this.pending.has(key) || this.running === key; }

  /** [front]: next in line (what the owner is looking at now goes before what he clicked past). */
  push (key, args = {}, { front = false } = {}) {
    if (this.pending.has(key) && !front) {
      Object.assign(this.pending.get(key), args);
      return;
    }
    const merged = { ...(this.pending.get(key) || {}), ...args };
    if (front) {
      const rest = [...this.pending].filter(([k]) => k !== key);
      this.pending = new Map([[key, merged], ...rest]);
    } else {
      this.pending.set(key, merged);
    }
    if (!this.running) this.idle = this.drain();
  }

  async drain () {
    while (this.pending.size) {
      const [key, args] = this.pending.entries().next().value;
      this.pending.delete(key);
      this.running = key;
      try {
        await this.worker(key, args);
      } catch (e) {
        this.log(`job ${key} failed: ${e.message}`);
      }
      this.running = null;
    }
  }
}
