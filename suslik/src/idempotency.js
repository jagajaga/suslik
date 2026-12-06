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

// The route whose answer is a pairing code (server.js). It signs a new device in as the owner, so it is never kept in
// the database, and only the device that asked for it gets it again.
const PAIR_CODES_ROUTE = '/api/v1/pair/codes';
const NOT_KEPT_HEADERS = { 'content-type': 'application/json; charset=utf-8', 'cache-control': 'no-store' };
const CODE_NOT_KEPT = Buffer.from(JSON.stringify({
  error: 'This was already sent, so nothing ran again, but its pairing code is no longer available here. Make a new code.', code: 'answer_not_kept',
}));
const succeeded = (status) => status >= 200 && status < 300;

/** A saved answer of that route that has a code in it, or should have one and cannot be read. Refusals never have one. */
function holdsCode (status, body) {
  if (!succeeded(status) || body == null) return false;
  try { return JSON.parse(Buffer.from(body).toString('utf8'))?.pair_code !== undefined; } catch { return true; }
}

// Connect routes whose answer can show a sign-in (connect.js, connectors.js, extensions.js). Not the owner's own MCP
// servers: the `url` in their answer is the server's address.
const SIGN_IN_ROUTE = /^\/api\/v1\/connect\/(?!custom(?:\/|$))/;
const LINK_NOT_KEPT = Buffer.from(JSON.stringify({
  error: 'This request was already sent, so nothing ran again. Its answer is no longer kept. To sign in, open Settings ▸ Connections and start a new sign-in.',
  code: 'answer_not_kept',
}));

/** An answer of those routes that shows a sign-in's address, link or code to scan; also one that cannot be read. */
function holdsSignIn (body) {
  if (body == null) return false;
  let v;
  try { v = JSON.parse(Buffer.from(body).toString('utf8')); } catch { return true; }
  return [v, v?.login, v?.signin?.login].some((x) => x && (typeof x.url === 'string' || typeof x.link === 'string' || x.qr));
}

// The signed changes (secrets.js). A backup key export's answer has the key (`key`): it is never kept, not in the database
// and not in memory, for any device. A retry with the same key runs nothing and gets this; a lost answer needs a new export.
const SECRETS_CHANGES_ROUTE = '/api/v1/secrets/changes';
const KEY_NOT_KEPT = Buffer.from(JSON.stringify({
  error: 'This was already sent, so nothing ran again. Its answer is never kept. To see the backup key, confirm a new request.', code: 'answer_not_kept',
}));

/** An answer of that route with a key in it; also one that cannot be read. */
function holdsKey (body) {
  if (body == null) return false;
  try { return JSON.parse(Buffer.from(body).toString('utf8'))?.key !== undefined; } catch { return true; }
}

/** What to give instead of a saved answer that must not be given out, by the server's own route; null: give the saved one. */
function fixedInstead (method, route, status, body) {
  if (method === 'POST' && route === SECRETS_CHANGES_ROUTE) return holdsKey(body) ? KEY_NOT_KEPT : null;
  if (method === 'POST' && route === PAIR_CODES_ROUTE) return holdsCode(status, body) ? CODE_NOT_KEPT : null;
  if (SIGN_IN_ROUTE.test(route || '')) return holdsSignIn(body) ? LINK_NOT_KEPT : null;
  return null;
}

/** Who may get a copy in memory again: only its device (a pairing code), or any device of its account (a sign-in). A
 *  copy that says neither is given to no one. */
function mayGet (copy, deviceId) {
  if (copy.who === 'device') return deviceId != null && copy.deviceId === deviceId;
  return copy.who === 'account';
}

export class Idempotency {
  constructor ({ db, clock = () => Date.now() }) {
    this.db = db;
    this.clock = clock;
    this.memory = new Map();        // `${userId} ${key}` -> an answer that is never in the database, and who may get it
    // A key left running by a process that stopped mid-request is no one's now.
    db.prepare("DELETE FROM idempotency_keys WHERE state = 'running'").run();
    this.sweep();
  }

  /**
   * Claims (userId, key) for method + path. → { kind: 'run' } (go ahead; finish or release it after),
   * { kind: 'replay', status, headers, body }, { kind: 'reused' } (another method or path) or { kind: 'running' }.
   */
  begin (userId, key, method, path, deviceId = null) {
    const now = this.clock();
    const row = this.db.prepare('SELECT * FROM idempotency_keys WHERE user_id = ? AND key = ?').get(userId, key);
    const gone = !row || row.created_at <= now - TTL_MS || (row.state === 'running' && row.created_at <= now - STALE_RUNNING_MS);
    if (!gone) {
      if (row.method !== method || row.path !== path) return { kind: 'reused' };
      if (row.state === 'running') return { kind: 'running' };
      const own = this.memory.get(`${userId} ${key}`);
      if (own && mayGet(own, deviceId)) {
        return { kind: 'replay', own: true, status: own.status, headers: JSON.parse(own.headers), body: Buffer.from(own.body) };
      }
      return { kind: 'replay', status: row.status, headers: JSON.parse(row.headers), body: row.body == null ? null : Buffer.from(row.body) };
    }
    this.memory.delete(`${userId} ${key}`);
    this.db.prepare(`INSERT OR REPLACE INTO idempotency_keys (user_id, key, method, path, state, status, headers, body, created_at)
      VALUES (?, ?, ?, ?, 'running', 0, '{}', NULL, ?)`).run(userId, key, method, path, now);
    return { kind: 'run' };
  }

  /** The first request's answer, kept for its retries. */
  finish (userId, key, status, headers, body) {
    this.db.prepare("UPDATE idempotency_keys SET state = 'done', status = ?, headers = ?, body = ? WHERE user_id = ? AND key = ?")
      .run(status, JSON.stringify(headers), body == null ? null : body, userId, key);
    this.memory.delete(`${userId} ${key}`);       // a slow request's older answer never hides this one
  }

  /** As finish, for an answer only `deviceId` may get again, and only until this process stops. The database has a
   *  fixed answer, so a retry from another device, or after a restart, runs nothing and gets no code. */
  finishForDevice (userId, key, deviceId, status, headers, body) {
    this.finish(userId, key, 409, NOT_KEPT_HEADERS, CODE_NOT_KEPT);     // first: if it fails, nothing is kept here either
    this.memory.set(`${userId} ${key}`, { who: 'device', deviceId, status, headers: JSON.stringify(headers), body: Buffer.from(body ?? '') });
  }

  /** As finish, for an answer with a sign-in's link: kept only in this process, for any device of the account. The
   *  database has a fixed answer, so after a restart a retry runs nothing and gets no link. */
  finishInMemory (userId, key, status, headers, body) {
    this.finish(userId, key, 409, NOT_KEPT_HEADERS, LINK_NOT_KEPT);     // first: if it fails, nothing is kept here either
    this.memory.set(`${userId} ${key}`, { who: 'account', status, headers: JSON.stringify(headers), body: Buffer.from(body) });
  }

  /** Frees a key whose request did not get a lasting answer: its retry runs. */
  release (userId, key) {
    this.db.prepare("DELETE FROM idempotency_keys WHERE user_id = ? AND key = ? AND state = 'running'").run(userId, key);
  }

  /** Drops answers older than 24 hours (and keys left running long ago). → rows removed. */
  sweep () {
    const now = this.clock();
    const r = this.db.prepare("DELETE FROM idempotency_keys WHERE created_at <= ? OR (state = 'running' AND created_at <= ?)").run(now - TTL_MS, now - STALE_RUNNING_MS);
    for (const id of this.memory.keys()) {
      const [user, key] = id.split(' ');          // a key has no spaces (KEY)
      if (!this.db.prepare('SELECT 1 FROM idempotency_keys WHERE user_id = ? AND key = ?').get(Number(user), key)) this.memory.delete(id);
    }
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
    const kept = Buffer.isBuffer(body) ? body : null;
    const route = req.routeOptions?.url || '';
    if (req.method === 'POST' && route === SECRETS_CHANGES_ROUTE && holdsKey(kept)) idem.finish(job.userId, job.key, 409, NOT_KEPT_HEADERS, KEY_NOT_KEPT);
    else if (route === PAIR_CODES_ROUTE && succeeded(status)) idem.finishForDevice(job.userId, job.key, job.deviceId, status, keptHeaders(reply), kept);
    else if (SIGN_IN_ROUTE.test(route) && holdsSignIn(kept)) idem.finishInMemory(job.userId, job.key, status, keptHeaders(reply), kept);
    else idem.finish(job.userId, job.key, status, keptHeaders(reply), kept);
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
    const deviceId = req.device.id;
    const got = idem.begin(userId, key, req.method, path, deviceId);
    if (got.kind === 'reused') return reply.code(422).send({ error: 'idempotency_key_reused' });
    if (got.kind === 'running') return reply.code(409).header('retry-after', '1').send({ error: 'idempotency_in_progress' });
    if (got.kind === 'replay') {
      // a code or link that an older version saved is not given out; its row stays as it was
      const fixed = got.own ? null : fixedInstead(req.method, req.routeOptions?.url, got.status, got.body);
      reply.code(fixed ? 409 : got.status);
      for (const [k, v] of Object.entries(fixed ? NOT_KEPT_HEADERS : got.headers)) reply.header(k, v);
      reply.header('idempotent-replayed', 'true');
      if (fixed) return reply.send(Buffer.from(fixed));
      return reply.send(got.body == null ? undefined : got.body);
    }
    req.idempotency = { userId, key, deviceId, settled: false };
  };
}
