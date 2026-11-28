// SPDX-License-Identifier: AGPL-3.0-only

// Conditional GET for the apps' cached reads (docs/API.md, "Caching and conditional GET").
// Every GET /api/v1/* answer that is a whole JSON 200 body gets a weak ETag of that body and
// `Cache-Control: private, no-cache` (a client may keep it but asks again before using it); a request whose
// If-None-Match names the ETag gets 304 with no body. Answers of the secret-bearing routes get `no-store` and no
// validator. Streams (file and audio downloads, proxied media), partial answers, HEAD, errors and WebSocket upgrades go
// out as they are. Registered before the compression hook, so the ETag is of the JSON itself whatever the encoding.
import crypto from 'node:crypto';

const JSON_TYPE = /^application\/json\s*(;|$)/i;

/** Routes whose answers carry secrets, one-time links or keys: never kept by a client, never validated. */
export const SECRET_ROUTES = [
  /^\/api\/v1\/secrets(\/|$)/,
  /^\/api\/v1\/secure(\/|$)/,
  /^\/api\/v1\/connect\/[^/]+\/login(\/|$)/,
  /^\/api\/v1\/connect\/ext\/[^/]+\/signin(\/|$)/, // a running sign-in: its address to open, what it waits for
  /^\/api\/v1\/connect\/google\/setup(\/|$)/, // carries the running sign-in's consent link (its state); the apps keep their own copy without it
  /^\/api\/v1\/meetings\/v1\/speedtest(\/|$)/, // the upload speed test's link carries its key
];

/** The path of a request URL, percent-decoded (so /api/v1/%73ecrets is /api/v1/secrets), without the query. */
function pathOf (url) {
  const p = String(url || '').split('?')[0];
  try { return decodeURIComponent(p); } catch { return p; }
}

/** True for a secret-bearing route, by the path asked for or the route that answered it. */
export function isSecretRoute (path, routeUrl = '') {
  return SECRET_ROUTES.some((r) => r.test(path) || (routeUrl && r.test(routeUrl)));
}

/** A weak validator of the body's bytes: W/"<first 128 bits of its SHA-256, base64url>". */
export function etagOf (body) {
  return `W/"${crypto.createHash('sha256').update(body).digest('base64url').slice(0, 22)}"`;
}

/** Whether an If-None-Match header names `etag` (weak comparison, RFC 9110 §13.1.2; `*` matches any). */
export function ifNoneMatch (header, etag) {
  if (!header || !etag) return false;
  const want = String(etag).replace(/^W\//, '');
  return String(header).split(',').some((t) => {
    const tag = t.trim();
    return tag === '*' || tag.replace(/^W\//, '') === want;
  });
}

/** Adds the onSend hook to `app`; call it before registerCompression and before any routes or plugins. */
export function registerConditionalGet (app) {
  app.addHook('onSend', async (req, reply, payload) => {
    if (req.method !== 'GET' || reply.statusCode !== 200) return payload;
    const path = pathOf(req.url);
    if (!path.startsWith('/api/v1/')) return payload;
    if (typeof payload !== 'string' && !Buffer.isBuffer(payload)) return payload; // streams: files, audio, media
    if (!JSON_TYPE.test(String(reply.getHeader('content-type') || ''))) return payload;
    if (reply.getHeader('content-encoding') || reply.getHeader('content-range')) return payload;
    if (isSecretRoute(path, req.routeOptions?.url)) {
      reply.header('cache-control', 'no-store');
      reply.removeHeader('etag');
      return payload;
    }
    // A validator of the route's own (none today) is kept; otherwise the body's hash.
    const etag = reply.getHeader('etag') || etagOf(payload);
    reply.header('etag', etag);
    reply.header('cache-control', 'private, no-cache');
    if (!ifNoneMatch(req.headers['if-none-match'], etag)) return payload;
    reply.code(304);
    reply.removeHeader('content-length');
    reply.removeHeader('content-type');
    return null;
  });
}
