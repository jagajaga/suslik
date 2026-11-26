// SPDX-License-Identifier: AGPL-3.0-only

// Safe retries of the apps' writes (docs/API.md, "Retrying writes: Idempotency-Key").
// A signed-in POST, PUT, PATCH or DELETE under /api/v1 may carry `Idempotency-Key: <uuid v4>`. The first request with
// a key runs and its answer (status, headers that matter, body) is kept for (user, key) for 24 hours; a retry with the
// same key, method and path gets that answer again with `Idempotent-Replayed: true` and runs nothing. The same key on
// another method or path is 422 `idempotency_key_reused`; a retry while the first is still running is 409
// `idempotency_in_progress` with `Retry-After: 1`. A 5xx or 429 answer is not kept (nothing is known to have happened,
// or it was refused for now): the key is free again and a retry runs. Messages keep their own `clientId` path.
export const TTL_MS = 24 * 3600 * 1000;
/** A key still "running" after this long belongs to a request that never finished (the backstop; a restart frees all). */
export const STALE_RUNNING_MS = 10 * 60 * 1000;
export const SWEEP_EVERY_MS = 3600 * 1000;
export const HEADER = 'idempotency-key';
const METHODS = new Set(['POST', 'PUT', 'PATCH', 'DELETE']);
const KEY = /^[\x21-\x7e]{1,255}$/; // visible ASCII; the apps send a UUID v4

const pathOf = (url) => String(url || '').split('?')[0];

export class Idempotency {
  constructor ({ db, clock = () => Date.now() }) {
    this.db = db;
    this.clock = clock;
    // A key left running by a process that stopped mid-request is no one's now.
    db.prepare("DELETE FROM idempotency_keys WHERE state = 'running'").run();
    this.sweep();
  }

  /**
   * Claims (userId, key) for method + path. → { kind: 'run' } (go ahead; finish or release it after),
   * { kind: 'replay', status, headers, body }, { kind: 'reused' } (another method or path) or { kind: 'running' }.
   */
  begin (userId, key, method, path) {
    const now = this.clock();
    const row = this.db.prepare('SELECT * FROM idempotency_keys WHERE user_id = ? AND key = ?').get(userId, key);
    const gone = !row || row.created_at <= now - TTL_MS || (row.state === 'running' && row.created_at <= now - STALE_RUNNING_MS);
    if (!gone) {
      if (row.method !== method || row.path !== path) return { kind: 'reused' };
      if (row.state === 'running') return { kind: 'running' };
      return { kind: 'replay', status: row.status, headers: JSON.parse(row.headers), body: row.body == null ? null : Buffer.from(row.body) };
    }
    this.db.prepare(`INSERT OR REPLACE INTO idempotency_keys (user_id, key, method, path, state, status, headers, body, created_at)
      VALUES (?, ?, ?, ?, 'running', 0, '{}', NULL, ?)`).run(userId, key, method, path, now);
    return { kind: 'run' };
  }

  /** The first request's answer, kept for its retries. */
  finish (userId, key, status, headers, body) {
    this.db.prepare("UPDATE idempotency_keys SET state = 'done', status = ?, headers = ?, body = ? WHERE user_id = ? AND key = ?")
      .run(status, JSON.stringify(headers), body == null ? null : body, userId, key);
  }

  /** Frees a key whose request did not get a lasting answer: its retry runs. */
  release (userId, key) {
    this.db.prepare("DELETE FROM idempotency_keys WHERE user_id = ? AND key = ? AND state = 'running'").run(userId, key);
  }

  /** Drops answers older than 24 hours (and keys left running long ago). → rows removed. */
  sweep () {
    const now = this.clock();
    const r = this.db.prepare("DELETE FROM idempotency_keys WHERE created_at <= ? OR (state = 'running' AND created_at <= ?)").run(now - TTL_MS, now - STALE_RUNNING_MS);
    return Number(r.changes);
  }
}

async function readAll (stream) {
  const chunks = [];
  for await (const c of stream) chunks.push(Buffer.isBuffer(c) ? c : Buffer.from(c));
  return Buffer.concat(chunks);
}

/** The answer's headers as the route set them. Kept before compression, so a Content-Encoding (or Content-Length)
 *  here is the route's own, true of the kept bytes; the replay's own encoding is made again after. */
function keptHeaders (reply) {
  const out = {};
  for (const [k, v] of Object.entries(reply.getHeaders())) if (v != null) out[k.toLowerCase()] = v;
  return out;
}

/**
 * Adds the hooks that keep a keyed write's answer (call it before registerCompression, so the body is kept as the
 * route made it, and before any route) and returns the preHandler that claims the key: add it to every signed-in
 * scope right after the device check (it needs req.device).
 */
export function registerIdempotency (app, idem, { sweepEveryMs = SWEEP_EVERY_MS } = {}) {
  const sweeper = sweepEveryMs > 0 && setInterval(() => { try { idem.sweep(); } catch { /* next time */ } }, sweepEveryMs);
  if (sweeper) sweeper.unref();
  app.addHook('onClose', async () => { if (sweeper) clearInterval(sweeper); });

  app.addHook('onSend', async (req, reply, payload) => {
    const job = req.idempotency;
    if (!job || job.settled) return payload;
    job.settled = true;
    const status = reply.statusCode;
    if (status >= 500 || status === 429) {
      idem.release(job.userId, job.key);
      return payload;
    }
    let body = payload;
    if (body != null && typeof body.pipe === 'function') body = await readAll(body);
    else if (typeof body === 'string') body = Buffer.from(body);
    idem.finish(job.userId, job.key, status, keptHeaders(reply), Buffer.isBuffer(body) ? body : null);
    return body;
  });
  // A request that ended without an answer passing onSend (a hijacked reply): free its key.
  app.addHook('onResponse', async (req) => {
    const job = req.idempotency;
    if (job && !job.settled) {
      job.settled = true;
      idem.release(job.userId, job.key);
    }
  });

  return async function claimIdempotencyKey (req, reply) {
    if (!METHODS.has(req.method)) return;
    const raw = req.headers[HEADER];
    if (raw == null) return;
    const key = String(raw).trim();
    if (!KEY.test(key)) return reply.code(400).send({ error: 'bad_idempotency_key' });
    const userId = req.device.user_id;
    const path = pathOf(req.url);
    const got = idem.begin(userId, key, req.method, path);
    if (got.kind === 'reused') return reply.code(422).send({ error: 'idempotency_key_reused' });
    if (got.kind === 'running') return reply.code(409).header('retry-after', '1').send({ error: 'idempotency_in_progress' });
    if (got.kind === 'replay') {
      reply.code(got.status);
      for (const [k, v] of Object.entries(got.headers)) reply.header(k, v);
      reply.header('idempotent-replayed', 'true');
      return reply.send(got.body == null ? undefined : got.body);
    }
    req.idempotency = { userId, key, settled: false };
  };
}
